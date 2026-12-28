//! What the main window and the watch window share (design doc 6.3: one process, so the candidates and the
//! undo are shared): the settings, the database, the files to sort in memory, the last move, and the worker
//! that is running.
//!
//! Workers wait in a queue, one per slot (design doc 5.4); a move or an undo holds the file slot, so it never
//! runs during a scan and a scan waits for it (5.3).
//!
//! Moves, undos and reads of the index run on the background executor; the screens observe the session and
//! draw what it holds. `meta.data_version` is looked at every 2 seconds (design doc 6.4), and the index is read
//! again when it moved (a move, an undo, or the worker changed the database).

use std::collections::{HashMap, HashSet};
use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

use gpui::{Context, Task};
use rusqlite::Connection;

use crate::nightly::{self, Nightly};
use pmm_core::config::Settings;
use pmm_domain::left::Left;
use pmm_domain::people::{self, TakeOut};
use pmm_domain::sorting::{SortIndex, View};
use pmm_fs::{Plan, Report, plan_moves};
use pmm_worker_client::{
    FileLock, Hold, JobId, Outcome, Queue, ServeError, Server, Slot, Spec, State, Status,
};

/// How often `meta.data_version` is looked at.
pub const DATA_POLL: Duration = Duration::from_secs(2);
/// How often a running worker's state is taken in.
const JOB_POLL: Duration = Duration::from_millis(100);
/// How long 「元に戻す」 stays under a move.
pub const UNDO_SHOWN: Duration = Duration::from_secs(8);
/// What the chain is called that makes up for a night the app was open.
pub const NIGHT: &str = "毎晩の取り込み（アプリから）";
/// The most ids one `thumbs` or `crops` job is given (the rest wait for the next; the command line stays short).
pub const ASK_BATCH: usize = 400;

/// How to start pmm-worker: the program and the arguments before the command's own.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorkerCommand {
    pub program: PathBuf,
    pub args: Vec<OsString>,
}

/// Everything a session starts from, made before any window opens ([`open`]) or by a test.
pub struct Parts {
    pub data_dir: PathBuf,
    pub settings: Settings,
    /// writes (moves, undo); the start-up cleanup has already run on it
    pub db: Connection,
    /// the screens' reads
    pub ro: Connection,
    /// the reads that take long (the whole index, everyone): a screen never waits for one of them
    pub ro_long: Connection,
    pub dry_moves: bool,
    /// steps of `move_log` the disk could not settle
    pub unsure: usize,
    pub worker: Option<WorkerCommand>,
    /// why today's backup of the database could not be made (the app opens anyway, and says so)
    pub backup_error: Option<String>,
}

/// The data_dir's pmm.toml, checked. Err: the message to show.
pub fn read_settings(data_dir: &Path) -> Result<Settings, String> {
    let path = data_dir.join("pmm.toml");
    let text = std::fs::read_to_string(&path)
        .map_err(|e| format!("設定ファイルを読めません: {}: {e}", path.display()))?;
    Settings::from_toml(&text).map_err(|e| e.to_string())
}

/// From how many files put off, with none analysed, an analysis that ended well did not.
const NONE_ANALYSED: u64 = 20;

/// Why an analysis that ended well is not good enough to go on from: it put every file off (the NAS went away, say).
pub fn none_analysed(kind: JobKind, state: &State) -> Option<String> {
    let result = state.result.as_ref().filter(|_| kind == JobKind::Analyze)?;
    let n = |key: &str| result.get(key).and_then(|v| v.as_u64()).unwrap_or(0);
    let nothing = n("done") == 0 && n("retried") >= NONE_ANALYSED;
    nothing.then(|| format!("{} 件とも解析できず、次に持ち越しました", n("retried")))
}

/// Why a scan that ended well is not good enough to go on from: roots it could not reach (it says so in its result,
/// and leaves their files as they were).
pub fn unreached(kind: JobKind, state: &State) -> Option<String> {
    let result = state.result.as_ref().filter(|_| kind == JobKind::Scan)?;
    let roots = result.get("unreachable")?.as_array()?;
    let names: Vec<&str> = roots.iter().filter_map(|r| r.as_str()).collect();
    (!names.is_empty()).then(|| format!("NAS に届きません: {}", names.join("・")))
}

/// Opens the data_dir: its pmm.toml, its database (upgraded when older), then settles the operations a crash
/// left half done (design doc 6.5, 6). Err: the message to show.
pub fn open(
    data_dir: &Path,
    dry_moves: bool,
    worker: Option<WorkerCommand>,
) -> Result<Parts, String> {
    let settings = read_settings(data_dir)?;
    let db_path = data_dir.join(pmm_db::DB_NAME);
    let mut db = pmm_db::open(&db_path).map_err(|e| e.to_string())?;
    // before anything is written: the database as the last session left it (design doc 6.5)
    let backup_error = pmm_db::backup::daily(&db, &db_path)
        .err()
        .map(|e| e.to_string());
    let unsure = if dry_moves {
        // a dry run moves nothing, so it leaves the record as it is
        0
    } else if let Some(_lock) = FileLock::take(data_dir).map_err(|e| lock_error(&e))? {
        people::recover(&mut db, &settings)
            .map_err(|e| e.to_string())?
            .len()
    } else {
        // a scan is reading where files are, or another app is moving them: its steps are not ours to settle
        pmm_fs::unsettled(&db).map_err(|e| e.to_string())?
    };
    let ro = pmm_db::open_read_only(&db_path).map_err(|e| e.to_string())?;
    let ro_long = pmm_db::open_read_only(&db_path).map_err(|e| e.to_string())?;
    Ok(Parts {
        data_dir: data_dir.to_owned(),
        settings,
        db,
        ro,
        ro_long,
        dry_moves,
        unsure,
        worker,
        backup_error,
    })
}

fn lock_error(e: &std::io::Error) -> String {
    format!("{} を使えません: {e}", pmm_worker_client::lock::FILE_LOCK)
}

/// What a move or an undo holds while it runs: nothing else says or changes where files are meanwhile, in this app
/// (the slot) or outside it (the lock).
struct FilesHold {
    // given back first: the scan waiting for the slot takes it
    _lock: FileLock,
    _slot: Hold,
}

/// The line under a move (or an undo), with the operation 「元に戻す」 takes back.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Note {
    pub text: String,
    /// the operation to undo; `None` when nothing moved (or it was a dry run)
    pub batch: Option<i64>,
    pub error: bool,
    pub at: Instant,
}

/// How long `1` `2` `3` do nothing after new candidates changed who they stand for.
pub const SWAP_HELD: Duration = Duration::from_secs(1);
/// How long they do nothing after the screen went on to another folder by itself.
pub const WENT_ON_HELD: Duration = Duration::from_millis(400);

/// Keeps a key pressed for what was just replaced from moving other files, or to someone else: a run of
/// `match-people` can end, or the next folder come up after a move, while the owner is about to press `1`.
pub struct SwapGuard {
    run: Option<i64>,
    /// since when, for how long, and what to say when a key is pressed meanwhile
    held: Option<(Instant, Duration, &'static str)>,
}

impl SwapGuard {
    pub fn new(index: &SortIndex) -> Self {
        SwapGuard {
            run: index.candidates_run(),
            held: None,
        }
    }

    /// The index was read again; `changed`: the same files now have other persons on `1` `2` `3`.
    pub fn read_again(&mut self, index: &SortIndex, changed: bool) {
        let run = index.candidates_run();
        if run != self.run {
            self.run = run;
            if changed {
                let why = "候補が新しくなりました。確かめてから、もう一度押してください";
                self.held = Some((Instant::now(), SWAP_HELD, why));
            }
        }
    }

    /// Another folder came up, not chosen by the owner on this screen.
    pub fn went_on(&mut self) {
        let why = "フォルダが替わったところです。確かめてから、もう一度押してください";
        self.held = Some((Instant::now(), WENT_ON_HELD, why));
    }

    /// The owner chose the folder shown: they know what the keys stand for.
    pub fn chosen(&mut self) {
        self.held = None;
    }

    /// Why a key does nothing now, if it does not.
    pub fn holds(&self) -> Option<&'static str> {
        let (at, long, why) = self.held?;
        (at.elapsed() < long).then_some(why)
    }
}

fn last_scan(conn: &Connection) -> rusqlite::Result<Option<String>> {
    Ok(pmm_db::reads::last_done_run(conn, "scan")?.map(|r| r.started_at))
}

fn hours_since(conn: &Connection, at: Option<&str>) -> Option<i64> {
    pmm_db::reads::hours_since(conn, at?).ok().flatten()
}

/// The persons on `1` `2` `3`.
pub fn persons_of(view: &View) -> Vec<i64> {
    view.cands.iter().map(|c| c.person).collect()
}

/// What the worker is for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobKind {
    Scan,
    Analyze,
    /// `analyze`, with the files that could not be analysed too
    RetryErrors,
    FolderStats,
    MatchPeople,
    /// the frame-grab search (M4 plan 4.3)
    Framegrab,
    /// thumbnails of files not analysed yet, asked by the screens (design doc 6.4)
    Thumbs,
    /// sharp face crops, asked by the screens
    Crops,
}

impl JobKind {
    pub fn label(self) -> &'static str {
        match self {
            JobKind::Scan => "走査",
            JobKind::Analyze => "解析",
            JobKind::RetryErrors => "解析できなかったファイルの解析",
            JobKind::FolderStats => "推定",
            JobKind::MatchPeople => "候補作り",
            JobKind::Framegrab => "切り抜き探し",
            JobKind::Thumbs => "サムネ作り",
            JobKind::Crops => "顔の切り抜き作り",
        }
    }

    /// The slot it waits for (design doc 5.4).
    pub fn slot(self) -> Slot {
        match self {
            JobKind::Scan => Slot::File,
            JobKind::Analyze
            | JobKind::RetryErrors
            | JobKind::FolderStats
            | JobKind::MatchPeople
            | JobKind::Framegrab => Slot::Gpu,
            JobKind::Thumbs | JobKind::Crops => Slot::Cpu,
        }
    }

    /// Its pmm-worker command.
    pub fn command(self) -> &'static str {
        match self {
            JobKind::Scan => "scan",
            JobKind::Analyze | JobKind::RetryErrors => "analyze",
            JobKind::FolderStats => "folder-stats",
            JobKind::MatchPeople => "match-people",
            JobKind::Framegrab => "framegrab",
            JobKind::Thumbs => "thumbs",
            JobKind::Crops => "crops",
        }
    }
}

/// One step of 「全部まとめて」.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Step {
    Job(JobKind),
    /// persons for the person folders (pmm-domain::persons, in this process)
    SyncPersons,
}

impl Step {
    pub fn label(self) -> &'static str {
        match self {
            Step::Job(k) => k.label(),
            Step::SyncPersons => "人物の同期",
        }
    }
}

/// 「全部まとめて」 (design doc 5.4, M2 plan 2.9): each step starts when the one before it is done.
pub const ALL_STEPS: [Step; 6] = [
    Step::Job(JobKind::Scan),
    Step::Job(JobKind::Analyze),
    Step::Job(JobKind::FolderStats),
    Step::SyncPersons,
    Step::Job(JobKind::MatchPeople),
    // the images analysed since the last run (M4 plan 4.7)
    Step::Job(JobKind::Framegrab),
];

/// `<command> --data-dir <data_dir>` of `kind`, with what this app always gives it: the same from the window and
/// from `--run-all`.
pub fn job_args(kind: JobKind, data_dir: &Path) -> Vec<OsString> {
    let mut args: Vec<OsString> = vec![kind.command().into()];
    args.push("--data-dir".into());
    args.push(data_dir.into());
    if kind == JobKind::RetryErrors {
        args.push("--retry-errors".into());
    }
    if kind == JobKind::MatchPeople {
        args.push("--scene".into()); // this app tells these candidates from the faces'
    }
    args
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ChainState {
    Running,
    Done,
    /// a step did not end well; the rest were not run (the text says where and why)
    Stopped(String),
}

/// A run of several steps, one after another: 「全部まとめて」.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Chain {
    pub title: &'static str,
    pub steps: &'static [Step],
    /// the step running, or where it stopped (`steps.len()` once done)
    pub at: usize,
    /// the queue's job of the step, when it is a job
    pub job: Option<JobId>,
    pub state: ChainState,
    /// persons made by the sync step
    pub persons_made: Option<usize>,
}

impl Chain {
    pub fn running(&self) -> bool {
        self.state == ChainState::Running
    }
}

/// The ids the screens asked of `thumbs` or `crops`: each is asked once a session.
#[derive(Default)]
struct Asks {
    asked: HashSet<i64>,
    /// not sent to a job yet, in the order asked (what was on screen first)
    waiting: Vec<i64>,
}

/// A job of the queue as the screens see it.
#[derive(Clone)]
pub struct Job {
    pub id: JobId,
    pub kind: JobKind,
    pub status: Status,
    /// the latest state taken in (empty until it starts)
    pub state: State,
}

impl Job {
    pub fn running(&self) -> bool {
        self.status == Status::Running
    }

    pub fn waiting(&self) -> bool {
        self.status == Status::Waiting
    }

    pub fn over(&self) -> bool {
        self.status.is_over()
    }
}

/// A decision of the owner that moved no file, for `Ctrl+Z`.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Decided {
    Written(Written),
    /// `S` on 混入候補
    Passed(Vec<i64>),
    /// `S` on 統合候補
    PassedPair((i64, i64)),
}

/// A decision that is in the database.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Written {
    /// `K`: the files are the person's (`who` is what the note calls them)
    Member {
        files: Vec<i64>,
        person: i64,
        who: String,
    },
    /// `D` on 振り分け: the files are not the person's
    NotMember {
        files: Vec<i64>,
        person: i64,
        who: String,
    },
    /// `N`: two different people
    Different { a: Named, b: Named },
    /// `away` was merged into `into` (`on`) while nothing of theirs moved, or that was taken back
    Merged { away: Named, into: Named, on: bool },
    /// `D` on 切り抜き: the match is not a frame grab
    NotGrab { id: i64 },
    /// `S` on 振り分け: the files (of the folder `title`) are passed over (`on`), or no longer are
    Skip {
        files: Vec<i64>,
        title: String,
        on: bool,
    },
}

/// A person, and what the notes call them.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Named {
    pub id: i64,
    pub name: String,
}

impl Written {
    /// Writes the decision (`on`), or takes it back. Ok: what the note says.
    fn write(
        &self,
        on: bool,
        conn: &mut Connection,
        settings: &Settings,
    ) -> Result<String, String> {
        let db = |e: rusqlite::Error| format!("判断を書けません: {e}");
        Ok(match self {
            Written::Member { files, person, who } => {
                let says = on.then_some(pmm_db::verdicts::Says::Member);
                let n = pmm_db::verdicts::set_member(conn, files, *person, says).map_err(db)?;
                if on {
                    format!("{n} 件を「{who} で合っている」にしました（Ctrl+Z で戻せます）")
                } else {
                    format!("{n} 件の「{who} で合っている」を取り消しました")
                }
            }
            Written::NotMember { files, person, who } => {
                let says = on.then_some(pmm_db::verdicts::Says::NotMember);
                let n = pmm_db::verdicts::set_member(conn, files, *person, says).map_err(db)?;
                if on {
                    format!("{n} 件を「{who} ではない」にしました（Ctrl+Z で戻せます）")
                } else {
                    format!("{n} 件の「{who} ではない」を取り消しました")
                }
            }
            Written::Different { a, b } => {
                if !pmm_db::verdicts::set_different(conn, a.id, b.id, on).map_err(db)? {
                    return Err("その 2 人の判断は、もう変わっています".into());
                }
                let two = format!("「{}」と「{}」", a.name, b.name);
                if on {
                    format!("{two}を別人にしました（Ctrl+Z で戻せます）")
                } else {
                    format!("{two}の「別人」を取り消しました")
                }
            }
            Written::Merged { away, into, on: to } => {
                if on == *to {
                    people::merge(conn, settings, into.id, away.id)?;
                    format!(
                        "「{}」を「{}」に統合しました（中身はまだ移していません）",
                        away.name, into.name
                    )
                } else {
                    people::unmerge(conn, settings, away.id)?;
                    format!("「{}」と「{}」の統合をやめました", away.name, into.name)
                }
            }
            Written::NotGrab { id } => {
                if !pmm_db::framegrab::set_dismissed(conn, *id, on).map_err(db)? {
                    return Err("その組の判断は、もう変わっています".into());
                }
                if on {
                    "「切り抜きではない」にしました（Ctrl+Z で戻せます）".into()
                } else {
                    "「切り抜きではない」を取り消しました".into()
                }
            }
            Written::Skip {
                files,
                title,
                on: to,
            } => {
                let skip = on == *to;
                let n = pmm_db::verdicts::set_skip(conn, files, skip).map_err(db)?;
                if skip {
                    format!("{title} の {n} 件を見送りました（もう一度 S か Ctrl+Z で戻せます）")
                } else {
                    format!("{title} の {n} 件の見送りを戻しました")
                }
            }
        })
    }
}

/// What a window asks of another through the session.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SessionEvent {
    /// 「メインで開く」: show the folder (its sorting place key) on the main window's 振り分け screen
    OpenInMain((String, String)),
    /// 「人物を開く」 on 検索: show the person on the main window's 人物 screen
    OpenPerson(i64),
    /// 「小窓」: open the watch window, or close it when it is open (pmm-app has it)
    ToggleWatch,
}

/// How to reach the resident `serve` from a background thread ([`Session::serve`]).
pub struct Serve {
    /// not kept alive by a search: closing the app ends the workers
    queue: Weak<Queue>,
    spec: Spec,
}

impl Serve {
    /// The running `serve`, started when there is none (that takes a moment: not on the screen's thread).
    pub fn server(&self) -> Result<Arc<Server>, ServeError> {
        let queue = self.queue.upgrade();
        let queue = queue.ok_or_else(|| ServeError::Ended("アプリを閉じるところです".into()))?;
        queue.server(&self.spec)
    }
}

impl gpui::EventEmitter<SessionEvent> for Session {}

pub struct Session {
    pub data_dir: PathBuf,
    pub settings: Arc<Settings>,
    db: Arc<Mutex<Connection>>,
    ro: Arc<Mutex<Connection>>,
    ro_long: Arc<Mutex<Connection>>,
    pub dry_moves: bool,
    pub index: Arc<SortIndex>,
    pub data_version: i64,
    /// what is left to decide about on the other screens
    pub left: Arc<Left>,
    /// changes since the last finished `match-people` (`None`: no candidates yet)
    pub candidates_behind: Option<i64>,
    /// how the last nightly run went
    pub nightly: Option<Nightly>,
    /// when the last scan that ended well began: a night passed over before it no longer matters
    last_scan: Option<String>,
    /// how many hours ago that was
    scan_hours: Option<i64>,
    /// the `at` of the night the app took over
    night_taken: Option<String>,
    /// how long nobody has touched the PC (tests give their own)
    pub idle: fn() -> Duration,
    /// the day (`20261225`) the last backup was made on
    backup_day: Option<String>,
    /// the `at` of the night the owner closed the notice of, until the app is closed
    nightly_closed: Option<String>,
    /// the last scan when the owner closed the notice: that it is long ago is not said again
    late_closed: Option<String>,
    /// raised whenever the database may have changed: the screens read again when it moves
    pub generation: u64,
    /// the reads of the index asked for, the newest taken in, and the first that knows where the last move put files
    reads_asked: Arc<AtomicU64>,
    reads_taken: u64,
    read_needed: u64,
    pub note: Option<Note>,
    /// a move or an undo is running
    pub busy: bool,
    /// steps of `move_log` whose file may be at either place (told on 「記録」)
    pub unsure: usize,
    /// the outliers passed over (`S` on 混入候補), until the app is closed. Not the `skip` of 振り分け: a file taken
    /// out later must come up there
    pub passed: Arc<HashSet<i64>>,
    /// the pairs (lower id first) passed over on 統合候補, until the app is closed
    pub passed_pairs: Arc<HashSet<(i64, i64)>>,
    /// the decisions `Ctrl+Z` can take back, each with the newest operation in effect when it was made
    decided: Vec<(Option<i64>, Decided)>,
    queue: Arc<Queue>,
    kinds: HashMap<JobId, JobKind>,
    /// the queue's jobs as last taken in: running, waiting (in order), then ended (newest first)
    pub jobs: Vec<Job>,
    /// the last run of several steps
    pub chain: Option<Chain>,
    thumbs: Asks,
    crops: Asks,
    /// raised when a `thumbs` or `crops` job ended: the screens look for the pictures again
    pub pictures: u64,
    pub worker: Option<WorkerCommand>,
    pub error: Option<String>,
    _poll: Task<()>,
    _job_poll: Task<()>,
}

impl Session {
    /// Asks the main window to show folder `key` on its 振り分け screen.
    pub fn open_in_main(&mut self, key: (String, String), cx: &mut Context<Self>) {
        cx.emit(SessionEvent::OpenInMain(key));
    }

    /// Asks for the watch window, or to close it when it is open.
    pub fn toggle_watch(&mut self, cx: &mut Context<Self>) {
        cx.emit(SessionEvent::ToggleWatch);
    }

    /// Asks the main window to show `person` on its 人物 screen.
    pub fn open_person(&mut self, person: i64, cx: &mut Context<Self>) {
        cx.emit(SessionEvent::OpenPerson(person));
    }

    /// The resident `serve` of this data_dir, for the 検索 screen. Err: why there is none.
    pub fn serve(&self) -> Result<Serve, String> {
        let w = self
            .worker
            .as_ref()
            .ok_or("pmm-worker が見つかりません（--worker で場所を指定してください）")?;
        let mut spec = Spec::new(Slot::Gpu, "検索", &w.program)
            .args(w.args.iter().cloned())
            .args([
                "serve".into(),
                "--data-dir".into(),
                self.data_dir.clone().into_os_string(),
            ]);
        spec.stderr_log = Some(self.log_path());
        Ok(Serve {
            queue: Arc::downgrade(&self.queue),
            spec,
        })
    }

    pub fn new(parts: Parts, cx: &mut Context<Self>) -> Self {
        let index = SortIndex::load(&parts.ro, &parts.settings);
        let data_version = pmm_db::data_version(&parts.ro).unwrap_or(0);
        let left = Left::read(&parts.ro, &parts.settings).unwrap_or_default();
        let candidates_behind = pmm_db::reads::candidates_behind(&parts.ro).ok().flatten();
        let last_scan = last_scan(&parts.ro).ok().flatten();
        let scan_hours = hours_since(&parts.ro, last_scan.as_deref());
        let nightly = Nightly::read(&parts.data_dir);
        let (index, error) = match index {
            Ok(i) => (i, None),
            Err(e) => (SortIndex::default(), Some(format!("DB を読めません: {e}"))),
        };
        let poll = cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor().timer(DATA_POLL).await;
                let looked = this.update(cx, |s, cx| {
                    s.check_data_version(cx);
                    s.check_nightly(cx);
                    s.take_over_night(cx);
                    s.back_up(cx);
                });
                if looked.is_err() {
                    break;
                }
            }
        });
        let job_poll = cx.spawn(async move |this, cx| {
            let mut seen = 0;
            loop {
                cx.background_executor().timer(JOB_POLL).await;
                let alive = this.update(cx, |s, cx| {
                    let v = s.queue.version();
                    if v != seen {
                        seen = v;
                        s.take_jobs(cx);
                    }
                });
                if alive.is_err() {
                    break;
                }
            }
        });
        Session {
            data_dir: parts.data_dir,
            settings: Arc::new(parts.settings),
            db: Arc::new(Mutex::new(parts.db)),
            ro: Arc::new(Mutex::new(parts.ro)),
            ro_long: Arc::new(Mutex::new(parts.ro_long)),
            dry_moves: parts.dry_moves,
            index: Arc::new(index),
            data_version,
            left: Arc::new(left),
            candidates_behind,
            nightly,
            last_scan,
            scan_hours,
            night_taken: None,
            idle: pmm_shell::idle_for,
            backup_day: None,
            nightly_closed: None,
            late_closed: None,
            generation: 0,
            reads_asked: Arc::default(),
            reads_taken: 0,
            read_needed: 0,
            note: parts.backup_error.map(|text| Note {
                text,
                batch: None,
                error: true,
                at: Instant::now(),
            }),
            busy: false,
            unsure: parts.unsure,
            passed: Arc::default(),
            passed_pairs: Arc::default(),
            decided: Vec::new(),
            queue: Arc::default(),
            kinds: HashMap::new(),
            jobs: Vec::new(),
            chain: None,
            thumbs: Asks::default(),
            crops: Asks::default(),
            pictures: 0,
            worker: parts.worker,
            error,
            _poll: poll,
            _job_poll: job_poll,
        }
    }

    /// The jobs running now.
    pub fn running_jobs(&self) -> impl Iterator<Item = &Job> {
        self.jobs.iter().filter(|j| j.running())
    }

    /// The first running job, or else the last one that ended.
    pub fn shown_job(&self) -> Option<&Job> {
        self.running_jobs()
            .next()
            .or_else(|| self.jobs.iter().find(|j| j.over()))
    }

    /// Whether a job of `kind` runs or waits.
    pub fn queued(&self, kind: JobKind) -> bool {
        self.jobs.iter().any(|j| j.kind == kind && !j.over())
    }

    /// Whether a move (or an undo) is running, or is done and where the files are now is still being read: what the
    /// screens show is the state before it.
    pub fn settling(&self) -> bool {
        self.busy || self.reads_taken < self.read_needed
    }

    /// Why a move (or an undo) cannot start now: one is running or was not read again yet, or a job of the file slot
    /// runs or waits (design doc 5.3).
    pub fn moves_blocked(&self) -> Option<String> {
        if self.busy {
            return Some("ほかの操作の途中です".into());
        }
        if self.settling() {
            return Some("動かしたあとの場所を読み直しています".into());
        }
        let j = self
            .jobs
            .iter()
            .find(|j| j.kind.slot() == Slot::File && !j.over())?;
        Some(if j.running() {
            format!("{}の途中なので、終わるまで移せません", j.kind.label())
        } else {
            format!("{}の順番待ちなので、終わるまで移せません", j.kind.label())
        })
    }

    /// Takes in the queue's jobs; reads the database again when one ended.
    fn take_jobs(&mut self, cx: &mut Context<Self>) {
        let old = std::mem::take(&mut self.jobs);
        let (mut ended, mut pictures) = (false, false);
        for v in self.queue.jobs() {
            let Some(&kind) = self.kinds.get(&v.id) else {
                continue;
            };
            let before = old.iter().find(|j| j.id == v.id);
            let state = match (before, &v.worker) {
                // an ended job's state no longer changes
                (Some(b), _) if b.over() => b.state.clone(),
                (_, Some(w)) => w.state(),
                (_, None) => State::default(),
            };
            if v.status.is_over() && !before.is_some_and(Job::over) {
                // thumbnails and crops change no row
                if kind.slot() == Slot::Cpu {
                    pictures = true;
                } else {
                    ended = true;
                }
            }
            self.jobs.push(Job {
                id: v.id,
                kind,
                status: v.status,
                state,
            });
        }
        let listed: Vec<JobId> = self.jobs.iter().map(|j| j.id).collect();
        self.kinds.retain(|id, _| listed.contains(id));
        if ended {
            self.reload(cx);
        }
        if pictures {
            self.pictures += 1;
            self.send_asks(JobKind::Thumbs, cx);
            self.send_asks(JobKind::Crops, cx);
        }
        self.chain_on(cx);
        cx.notify();
    }

    /// Asks `thumbs` for these files (not analysed, no thumbnail; design doc 6.4). Each file is asked once a
    /// session; one job runs at a time with at most [`ASK_BATCH`] ids, the rest go with the next.
    pub fn ask_thumbs(&mut self, files: impl IntoIterator<Item = i64>, cx: &mut Context<Self>) {
        self.ask(JobKind::Thumbs, files, cx);
    }

    /// Asks `crops` for these faces (no crop yet), as [`Session::ask_thumbs`] does.
    pub fn ask_crops(&mut self, faces: impl IntoIterator<Item = i64>, cx: &mut Context<Self>) {
        self.ask(JobKind::Crops, faces, cx);
    }

    fn asks(&mut self, kind: JobKind) -> &mut Asks {
        if kind == JobKind::Thumbs {
            &mut self.thumbs
        } else {
            &mut self.crops
        }
    }

    fn ask(&mut self, kind: JobKind, ids: impl IntoIterator<Item = i64>, cx: &mut Context<Self>) {
        let a = self.asks(kind);
        let before = a.waiting.len();
        for id in ids {
            if a.asked.insert(id) {
                a.waiting.push(id);
            }
        }
        if a.waiting.len() > before {
            self.send_asks(kind, cx);
        }
    }

    /// Queues the next batch of `kind`'s waiting ids, unless a job of `kind` runs or waits already.
    fn send_asks(&mut self, kind: JobKind, cx: &mut Context<Self>) {
        if self.worker.is_none() || self.queued(kind) || self.asks(kind).waiting.is_empty() {
            return;
        }
        let a = self.asks(kind);
        let n = a.waiting.len().min(ASK_BATCH);
        let ids: Vec<i64> = a.waiting.drain(..n).collect();
        let mut args = self.data_dir_args(kind);
        if kind == JobKind::Thumbs {
            args.push("--file-ids".into());
        } else {
            args.push("--face-ids".into());
        }
        args.push(serde_json::to_string(&ids).unwrap_or_default().into());
        if kind == JobKind::Crops {
            args.push("--size".into());
            args.push(pmm_media::face::CROP_PX.to_string().into());
        }
        if self.push_job(kind, args).is_ok() {
            self.take_jobs(cx);
        }
    }

    /// Starts 「全部まとめて」, unless it already runs.
    pub fn start_all(&mut self, cx: &mut Context<Self>) {
        self.start_chain("全部まとめて", &ALL_STEPS, cx);
    }

    fn start_chain(&mut self, title: &'static str, steps: &'static [Step], cx: &mut Context<Self>) {
        if self.chain.as_ref().is_some_and(Chain::running) {
            return;
        }
        if self.worker.is_none() {
            self.no_worker(cx);
            return;
        }
        self.chain = Some(Chain {
            title,
            steps,
            at: 0,
            job: None,
            state: ChainState::Running,
            persons_made: None,
        });
        self.run_step(cx);
    }

    /// Moves the chain on when its job ended: to the next step when it is done, else stops there.
    fn chain_on(&mut self, cx: &mut Context<Self>) {
        let Some(chain) = &mut self.chain else {
            return;
        };
        let Some(id) = chain.job.filter(|_| chain.running()) else {
            return;
        };
        let Some(job) = self.jobs.iter().find(|j| j.id == id) else {
            return;
        };
        let why = match &job.status {
            Status::Waiting | Status::Running => return,
            Status::Ended(e) if e.outcome == Outcome::Done => {
                unreached(job.kind, &job.state).or_else(|| none_analysed(job.kind, &job.state))
            }
            Status::Ended(e) => Some(e.outcome.label().to_owned()),
            Status::Withdrawn => Some("取り消しました".to_owned()),
            Status::NotStarted(e) => Some(format!("起動できません: {e}")),
        };
        chain.job = None;
        match why {
            None => {
                chain.at += 1;
                self.run_step(cx);
            }
            Some(why) => self.stop_chain(why),
        }
    }

    fn stop_chain(&mut self, why: String) {
        if let Some(c) = self.chain.as_mut().filter(|c| c.running()) {
            let label = c.steps.get(c.at).map_or("", |s| s.label());
            c.state = ChainState::Stopped(format!("{label}で止まりました（{why}）"));
        }
    }

    /// Starts the chain's current step, or marks the chain done after the last.
    fn run_step(&mut self, cx: &mut Context<Self>) {
        let Some(chain) = self.chain.as_mut().filter(|c| c.running()) else {
            return;
        };
        let Some(&step) = chain.steps.get(chain.at) else {
            chain.state = ChainState::Done;
            cx.notify();
            return;
        };
        match step {
            Step::Job(kind) => match self.push_job(kind, self.data_dir_args(kind)) {
                Ok(id) => {
                    if let Some(c) = &mut self.chain {
                        c.job = Some(id);
                    }
                }
                Err(why) => self.stop_chain(why),
            },
            Step::SyncPersons => {
                let db = self.db.clone();
                let work = cx.background_executor().spawn(async move {
                    let mut conn = db.lock().unwrap();
                    pmm_domain::persons::sync_persons(&mut conn)
                });
                cx.spawn(async move |this, cx| {
                    let got = work.await;
                    let _ = this.update(cx, |s, cx| {
                        match got {
                            Ok(r) => {
                                if let Some(c) = s.chain.as_mut().filter(|c| c.running()) {
                                    c.persons_made = Some(r.created.len());
                                    c.at += 1;
                                }
                                // the database changed under the screens
                                s.reload(cx);
                                s.run_step(cx);
                            }
                            Err(e) => s.stop_chain(e.to_string()),
                        }
                        cx.notify();
                    });
                })
                .detach();
            }
        }
        cx.notify();
    }

    /// `<command> --data-dir <data_dir>` of `kind`.
    fn data_dir_args(&self, kind: JobKind) -> Vec<OsString> {
        job_args(kind, &self.data_dir)
    }

    fn no_worker(&mut self, cx: &mut Context<Self>) {
        self.error =
            Some("pmm-worker が見つかりません（--worker で場所を指定してください）".into());
        cx.notify();
    }

    /// Queues pmm-worker for `kind`. Err: why it cannot.
    fn push_job(&mut self, kind: JobKind, args: Vec<OsString>) -> Result<JobId, String> {
        let Some(w) = &self.worker else {
            return Err("pmm-worker が見つかりません".into());
        };
        let mut spec = Spec::new(kind.slot(), kind.label(), &w.program)
            .args(w.args.iter().cloned())
            .args(args);
        spec.stderr_log = Some(self.log_path());
        let id = self.queue.push(spec);
        self.kinds.insert(id, kind);
        Ok(id)
    }

    /// Where the workers' stderr goes.
    pub fn log_path(&self) -> PathBuf {
        self.data_dir.join("logs").join("worker.log")
    }

    /// Takes a waiting job off the queue, or asks a running one to stop.
    pub fn cancel(&mut self, id: JobId, cx: &mut Context<Self>) {
        self.queue.cancel(id);
        cx.notify();
    }

    /// Moves a waiting job ahead of the one before it in its slot.
    pub fn raise(&mut self, id: JobId, cx: &mut Context<Self>) {
        if self.queue.raise(id) {
            self.take_jobs(cx);
        }
    }

    /// The read-only connection, for the screens' reads (held briefly, on any thread).
    pub fn ro(&self) -> Arc<Mutex<Connection>> {
        self.ro.clone()
    }

    /// The one for the reads that take long, on the background executor only.
    pub fn ro_long(&self) -> Arc<Mutex<Connection>> {
        self.ro_long.clone()
    }

    /// How many pairs of 統合候補 are left, those passed over not counted.
    pub fn pairs_left(&self) -> usize {
        self.left.pairs.difference(&self.passed_pairs).count()
    }

    /// How many files of 混入候補 are left, those passed over not counted.
    pub fn outliers_left(&self) -> usize {
        self.left.outliers.difference(&self.passed).count()
    }

    /// Whether a move really moves files: not with `--dry-moves`.
    pub fn moves_for_real(&self) -> bool {
        !self.dry_moves
    }

    /// Whether 「元に戻す」 is still shown under the last move.
    pub fn undo_offer(&self) -> Option<i64> {
        let n = self.note.as_ref()?;
        (n.at.elapsed() < UNDO_SHOWN).then_some(n.batch).flatten()
    }

    /// `Ctrl+Z` on 振り分け and the small window: the move just made while 「元に戻す」 shows under it, else the
    /// newest operation still in effect, as on 「記録」 (the owner checks the move in Explorer first, which takes
    /// longer than the offer stays). A decision made after that operation is taken back first.
    pub fn undo_last(&mut self, cx: &mut Context<Self>) {
        if let Some(batch) = self.undo_offer() {
            self.undo(batch, cx);
            return;
        }
        if self.busy {
            return; // what is being done now would be the newest
        }
        let newest = pmm_db::reads::newest_in_effect(&self.ro.lock().unwrap());
        if let Ok(newest) = &newest
            && self.decided.last().is_some_and(|(at, _)| newest <= at)
            && let Some((_, d)) = self.decided.pop()
        {
            self.take_back(d, cx);
            return;
        }
        if !self.moves_for_real() {
            self.set_note(
                "ファイルを動かさない設定なので、戻すこともしません".into(),
                None,
                true,
            );
            cx.notify();
            return;
        }
        match newest {
            Ok(Some(batch)) => self.undo(batch, cx),
            Ok(None) => {
                self.set_note("戻すものがありません".into(), None, false);
                cx.notify();
            }
            Err(e) => {
                self.set_note(format!("記録を読めません: {e}"), None, true);
                cx.notify();
            }
        }
    }

    /// Whether the app may close: not while files are being moved or put back (the note says so).
    pub fn may_close(&mut self, cx: &mut Context<Self>) -> bool {
        if self.busy {
            let text = "ファイルを動かしている途中です。終わってから閉じてください";
            self.say(text.into(), true, cx);
        }
        !self.busy
    }

    fn set_note(&mut self, text: String, batch: Option<i64>, error: bool) {
        self.note = Some(Note {
            text,
            batch,
            error,
            at: Instant::now(),
        });
    }

    /// 「候補が古い（N 回変わったあと）」 when something changed since the candidates were made (design doc 5.3).
    /// N counts `data_version` steps (one per change, however many files it moved), not files.
    pub fn stale_candidates(&self) -> Option<String> {
        self.candidates_behind
            .filter(|&n| n > 0)
            .map(|n| format!("候補が古い（{n} 回変わったあと）"))
    }

    /// The app may have been open all night: looks at how the nightly run went again.
    fn check_nightly(&mut self, cx: &mut Context<Self>) {
        let now = Nightly::read(&self.data_dir);
        if now.is_some() && now != self.nightly {
            self.nightly = now;
            cx.notify();
        }
        let hours = hours_since(&self.ro.lock().unwrap(), self.last_scan.as_deref());
        if hours != self.scan_hours {
            self.scan_hours = hours;
            cx.notify();
        }
    }

    /// Whether a night was passed over for the app being open, and the app is still to make up for it.
    fn night_to_take(&self) -> bool {
        let Some(n) = self.nightly.as_ref().filter(|n| n.left_to_the_app()) else {
            return false;
        };
        let at = Some(&n.at);
        let hours = hours_since(&self.ro.lock().unwrap(), Some(&n.at));
        // `nightly_notice`: nothing was scanned since, the owner did not close it, and nothing is on its way
        self.nightly_notice().is_some()
            && self.night_taken.as_ref() != at
            && hours.is_some_and(|h| (0..nightly::TAKE_OVER_HOURS).contains(&h))
            && self.worker.is_some()
    }

    /// Runs the steps of a night passed over because the app was open, once nobody was at the PC for a while.
    fn take_over_night(&mut self, cx: &mut Context<Self>) {
        let mut jobs = self.jobs.iter();
        let quiet = !self.busy && jobs.all(|j| j.over() || j.kind.slot() == Slot::Cpu);
        if quiet && (self.idle)() >= nightly::IDLE && self.night_to_take() {
            self.night_taken = self.nightly.as_ref().map(|n| n.at.clone());
            self.start_chain(NIGHT, &ALL_STEPS, cx);
        }
    }

    /// As if the last backup were yesterday's.
    #[cfg(test)]
    pub fn new_day(&mut self) {
        self.backup_day = Some("20260101".into());
    }

    /// The app may be open for days: backs the database up on each new day, as opening it does.
    fn back_up(&mut self, cx: &mut Context<Self>) {
        let today: rusqlite::Result<String> = self.ro.lock().unwrap().query_row(
            "SELECT strftime('%Y%m%d', 'now', 'localtime')",
            [],
            |r| r.get(0),
        );
        let Ok(today) = today else {
            return;
        };
        let before = self.backup_day.replace(today.clone());
        if before.is_none_or(|d| d == today) {
            return; // made when the app was opened, or since
        }
        let path = self.data_dir.join(pmm_db::DB_NAME);
        // a connection of its own: a move need not wait for the copy
        let work = cx.background_executor().spawn(async move {
            let conn = pmm_db::open(&path)?;
            pmm_db::backup::daily(&conn, &path)
        });
        cx.spawn(async move |this, cx| {
            if let Err(e) = work.await {
                let _ = this.update(cx, |s, cx| s.say(e.to_string(), true, cx));
            }
        })
        .detach();
    }

    /// The line over the screens: how the last night went, or else that the last scan is long ago (the PC was off at
    /// night, say). Not while one is on its way.
    pub fn notice(&self) -> Option<String> {
        if self.queued(JobKind::Scan) {
            return None;
        }
        // the app's own try at the night, before what made it try
        let tried = self.chain.as_ref().filter(|c| c.title == NIGHT);
        if let Some(ChainState::Stopped(why)) = tried.map(|c| &c.state)
            && self.nightly_closed.as_ref() != self.night_taken.as_ref()
        {
            return Some(format!("{NIGHT}は、{why}"));
        }
        let mut line = self.nightly_notice().or_else(|| self.late_notice())?;
        if self.night_to_take() {
            let minutes = nightly::IDLE.as_secs() / 60;
            line.push_str(&format!(
                "。{minutes} 分間だれもさわらなければ、このまま取り込みます（「閉じる」でやめる）"
            ));
        }
        Some(line)
    }

    fn late_notice(&self) -> Option<String> {
        let at = self.last_scan.as_ref()?;
        let running = self.chain.as_ref().is_some_and(Chain::running);
        if running || self.late_closed.as_ref() == Some(at) {
            return None;
        }
        nightly::late_line(at, self.scan_hours?)
    }

    /// The last night was passed over or stopped, and nothing was scanned since (nor is being).
    pub fn nightly_notice(&self) -> Option<String> {
        let n = self.nightly.as_ref().filter(|n| !n.went_well())?;
        let since = self.last_scan.as_ref().is_some_and(|scan| *scan > n.at);
        let closed = self.nightly_closed.as_ref() == Some(&n.at);
        let running = self.chain.as_ref().is_some_and(Chain::running);
        (!since && !closed && !running).then(|| n.line())
    }

    /// 「閉じる」: neither of the two is said again, until another night goes wrong.
    pub fn close_notice(&mut self, cx: &mut Context<Self>) {
        self.nightly_closed = self.nightly.as_ref().map(|n| n.at.clone());
        self.late_closed = self.last_scan.clone();
        cx.notify();
    }

    fn check_data_version(&mut self, cx: &mut Context<Self>) {
        // a read on its way brings the version it saw: whether that is behind is judged once it is here
        if self.reads_taken < self.reads_asked.load(Ordering::Relaxed) {
            return;
        }
        let v = pmm_db::data_version(&self.ro.lock().unwrap()).unwrap_or(self.data_version);
        if v != self.data_version {
            self.reload(cx);
        }
    }

    /// Reads the files to sort again, on the background executor. Of the reads that wait for the connection only the
    /// newest is made; one that has begun is finished and taken in, so changes that keep coming never leave the
    /// screens without an answer.
    pub fn reload(&mut self, cx: &mut Context<Self>) {
        let ro = self.ro_long.clone();
        let settings = self.settings.clone();
        let asked = self.reads_asked.clone();
        let nth = asked.fetch_add(1, Ordering::Relaxed) + 1;
        // while an operation runs its steps are `planned` too; it reads again when it ends
        let count = !self.busy && !self.dry_moves;
        let read = cx.background_executor().spawn(async move {
            let conn = ro.lock().unwrap();
            if asked.load(Ordering::Relaxed) != nth {
                return None; // a newer one was asked for while this one waited
            }
            let read = || {
                let unsure = count.then(|| pmm_fs::unsettled(&conn)).transpose()?;
                let v = pmm_db::data_version(&conn)?;
                let behind = pmm_db::reads::candidates_behind(&conn)?;
                let scan = last_scan(&conn)?;
                let hours = hours_since(&conn, scan.as_deref());
                let index = SortIndex::load(&conn, &settings)?;
                let left = Left::read(&conn, &settings)?;
                Ok::<_, rusqlite::Error>((index, left, v, behind, unsure, (scan, hours)))
            };
            Some(read())
        });
        cx.spawn(async move |this, cx| {
            let Some(got) = read.await else {
                return;
            };
            let _ = this.update(cx, |s, cx| {
                if nth < s.reads_taken {
                    return; // a newer one was taken in already
                }
                s.reads_taken = nth;
                match got {
                    Ok((index, left, v, behind, unsure, (scan, hours))) => {
                        s.index = Arc::new(index);
                        s.left = Arc::new(left);
                        s.data_version = v;
                        s.candidates_behind = behind;
                        s.last_scan = scan;
                        s.scan_hours = hours;
                        s.unsure = unsure.unwrap_or(s.unsure);
                    }
                    Err(e) => s.error = Some(format!("DB を読めません: {e}")),
                }
                s.generation += 1;
                cx.notify();
            });
        })
        .detach();
    }

    /// Reads again after a move or an undo: no other move starts until where the files are now is known.
    fn reload_moved(&mut self, cx: &mut Context<Self>) {
        self.reload(cx);
        self.read_needed = self.reads_asked.load(Ordering::Relaxed);
    }

    /// Moves `files` into `person`'s folder (design doc 6.5), or, when moves are not for real, only plans it
    /// and says what would move.
    pub fn sort_move(&mut self, files: Vec<i64>, person: i64, cx: &mut Context<Self>) {
        self.move_files(files, Target::Person(person), cx);
    }

    /// `N` (design doc 2.4, 6.3): makes the folder `name` in the category folder (`root`, `parent`), moves
    /// `files` into it, and makes it a person's folder (`role='person'`, the owner's choice) with its person.
    pub fn new_person_move(
        &mut self,
        files: Vec<i64>,
        root: String,
        parent: String,
        name: String,
        cx: &mut Context<Self>,
    ) {
        let rel = pmm_core::paths::below(&parent, &name);
        self.move_files(files, Target::New { root, rel }, cx);
    }

    /// `/` with a group chosen: moves `files` into the group's folder (`root`, `rel`; design doc 2.4).
    pub fn group_move(
        &mut self,
        files: Vec<i64>,
        root: String,
        rel: String,
        cx: &mut Context<Self>,
    ) {
        self.move_files(files, Target::Group { root, rel }, cx);
    }

    fn move_files(&mut self, files: Vec<i64>, target: Target, cx: &mut Context<Self>) {
        if self.settling() || files.is_empty() {
            return;
        }
        let Some(hold) = self.hold_files(cx) else {
            return;
        };
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let index = self.index.clone();
        let settings = self.settings.clone();
        let real = self.moves_for_real();
        let name = match &target {
            Target::Person(p) => index.person(*p).map(|p| p.name.clone()).unwrap_or_default(),
            Target::New { root, rel } => {
                format!(
                    "新しい人物「{}」",
                    pmm_domain::persons::person_name(root, rel)
                )
            }
            Target::Group { root, rel } => {
                let name = pmm_domain::persons::person_name(root, rel);
                format!("グループ「{name}」")
            }
        };
        let work = cx.background_executor().spawn(async move {
            let _hold = hold;
            let mut conn = db.lock().unwrap();
            let side = pmm_db::sorting::sidecars(&conn, &files).map_err(|e| e.to_string())?;
            let items = match &target {
                Target::Person(p) => {
                    let items = index.sort_items(&files, *p, &side)?;
                    if let Some(p) = index.person(*p)
                        && let Some(dest) = &p.dest
                    {
                        people::check_home(&p.name, dest)?;
                    }
                    items
                }
                Target::New { root, rel } => {
                    let base = index
                        .root_path(root)
                        .ok_or_else(|| format!("{root} は設定にありません"))?;
                    let dest = pmm_core::paths::join(base, rel);
                    // a new person gets a new folder; one already there is someone's
                    if std::path::Path::new(&dest).exists() {
                        return Err(format!("{dest} はもうあります。別の名前にしてください"));
                    }
                    index.items_to(&files, &dest, &side)
                }
                Target::Group { root, rel } => {
                    let base = index
                        .root_path(root)
                        .ok_or_else(|| format!("{root} は設定にありません"))?;
                    let dest = pmm_core::paths::join(base, rel);
                    let name = pmm_domain::persons::person_name(root, rel);
                    // it may have got another role, or another name, since it was listed
                    let groups = pmm_db::folders::groups(&conn).map_err(|e| e.to_string())?;
                    if !groups.iter().any(|(r, d)| r == root && d == rel) {
                        return Err(format!("「{name}」はもうグループのフォルダではありません"));
                    }
                    people::check_home(&name, &dest)?;
                    index.items_to(&files, &dest, &side)
                }
            };
            let plan = plan_moves(&items);
            let new = match &target {
                Target::New { root, rel } => Some((root.as_str(), rel.as_str())),
                Target::Person(_) | Target::Group { .. } => None,
            };
            run_files(&mut conn, &settings, &plan, "sort", real, new)
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                s.busy = false;
                match got {
                    Ok(m) => {
                        let (text, batch, error) = move_note(&name, &m);
                        s.set_note(text, batch, error);
                    }
                    Err(e) => s.set_note(e, None, true),
                }
                s.reload_moved(cx);
            });
        })
        .detach();
    }

    /// `R` on 切り抜き (M4 plan 4.6): the images of the frame grabs `matches` go to the retreat folder (design doc
    /// 6.5), or, when moves are not for real, only says what would move.
    pub fn retreat_grabs(&mut self, matches: Vec<i64>, cx: &mut Context<Self>) {
        if self.settling() || matches.is_empty() {
            return;
        }
        let Some(hold) = self.hold_files(cx) else {
            return;
        };
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let settings = self.settings.clone();
        let real = self.moves_for_real();
        let work = cx.background_executor().spawn(async move {
            let _hold = hold;
            let mut conn = db.lock().unwrap();
            let plan = pmm_domain::framegrab::plan_retreat(&conn, &settings, &matches)?;
            let reason = pmm_domain::framegrab::RETREAT;
            run_files(&mut conn, &settings, &plan, reason, real, None)
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                s.busy = false;
                match got {
                    Ok(m) => {
                        let (text, batch, error) = move_note("切り抜きの退避先", &m);
                        s.set_note(text, batch, error);
                    }
                    Err(e) => s.set_note(e, None, true),
                }
                s.reload_moved(cx);
            });
        })
        .detach();
    }

    /// One of the owner's operations on a person (design doc 2.4), as [`Session::sort_move`] does a move. `who` is
    /// what the note calls the person (or, for files taken out, where they go).
    pub fn person_op(&mut self, op: PersonOp, who: String, cx: &mut Context<Self>) {
        if self.settling() {
            return;
        }
        let Some(hold) = self.hold_files(cx) else {
            return;
        };
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let settings = self.settings.clone();
        let real = self.moves_for_real();
        let work = cx.background_executor().spawn(async move {
            let _hold = hold;
            let mut conn = db.lock().unwrap();
            let (plan, reason, what) = match &op {
                PersonOp::Merge {
                    keep,
                    away,
                    decided,
                } => return merge(&mut conn, &settings, keep, away, *decided, real),
                PersonOp::TakeOut { files, to } => {
                    let plan = people::plan_take_out(&conn, &settings, files, to)?;
                    let made = match to {
                        TakeOut::New { root, parent, name } => {
                            Some((root.as_str(), pmm_core::paths::below(parent, name)))
                        }
                        _ => None,
                    };
                    let new = made.as_ref().map(|(root, rel)| (*root, rel.as_str()));
                    let got = run_files(&mut conn, &settings, &plan, people::TAKE_OUT, real, new)?;
                    return Ok((move_note(&who, &got), None));
                }
                PersonOp::Rename { person, name } => (
                    people::plan_rename(&conn, &settings, *person, name)?,
                    people::RENAME,
                    format!("{who} の名前を「{name}」に"),
                ),
                PersonOp::Category { person, root, rel } => (
                    people::plan_category(&conn, &settings, *person, root, rel)?,
                    people::CATEGORY,
                    format!("{who} の分類を {} に", pmm_core::paths::join(root, rel)),
                ),
            };
            if !real {
                let text = format!("{what}変える予定です（動かしていません）");
                return Ok(((text, None, false), None));
            }
            let r = pmm_fs::run(&mut conn, &settings, &plan, reason).map_err(|e| e.to_string())?;
            let said = match r.failed.first() {
                Some(f) => (
                    format!("{what}変えられませんでした（{}）", f.error),
                    None,
                    true,
                ),
                None => (format!("{what}変えました"), r.batch, false),
            };
            Ok::<_, String>((said, None))
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                s.busy = false;
                let ((text, batch, error), decided) =
                    got.unwrap_or_else(|e| ((e, None, true), None));
                s.set_note(text, batch, error);
                if let Some(d) = decided {
                    s.remember(Decided::Written(d), cx);
                }
                s.reload_moved(cx);
            });
        })
        .detach();
    }

    /// Undoes the operation `batch` (design doc 6.5, 7), or says which later ones to undo first. When it was the
    /// move of a merge, the two are two persons again.
    pub fn undo(&mut self, batch: i64, cx: &mut Context<Self>) {
        if self.busy {
            return;
        }
        let Some(hold) = self.hold_files(cx) else {
            return;
        };
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let settings = self.settings.clone();
        let work = cx.background_executor().spawn(async move {
            let _hold = hold;
            let mut conn = db.lock().unwrap();
            people::undo_merge(&mut conn, &settings, batch)
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                s.busy = false;
                if let Ok((_, apart)) = &got {
                    // the decision went with the move
                    s.decided.retain(|(_, d)| match d {
                        Decided::Written(Written::Merged { away, .. }) => !apart.contains(&away.id),
                        _ => true,
                    });
                }
                match got {
                    Ok((r, apart)) if r.failed.is_empty() => {
                        let mut t = format!("操作 {batch} を戻しました（{} 件）", r.undone);
                        if !apart.is_empty() {
                            t.push_str("。統合した人物も元どおり別々にしました");
                        }
                        s.set_note(t, None, false);
                    }
                    Ok((r, _)) if r.stopped => s.set_note(
                        format!(
                            "操作 {batch} を途中まで戻しました（{} 件）。つながってからもう一度戻すと、続きから戻します: {}",
                            r.undone,
                            r.failed[r.failed.len() - 1].error
                        ),
                        None,
                        true,
                    ),
                    Ok((r, _)) => s.set_note(
                        format!(
                            "操作 {batch} を戻しました（{} 件）。{} 件は戻せませんでした: {}",
                            r.undone,
                            r.failed.len(),
                            r.failed[0].error
                        ),
                        None,
                        true,
                    ),
                    Err(e) => s.set_note(e.to_string(), None, true),
                }
                s.reload_moved(cx);
            });
        })
        .detach();
    }

    /// Takes the file slot for a move or an undo, or says on the note why not (design doc 5.3).
    fn hold_files(&mut self, cx: &mut Context<Self>) -> Option<FilesHold> {
        let why = match self.queue.hold(Slot::File) {
            Some(slot) => match FileLock::take(&self.data_dir) {
                Ok(Some(lock)) => {
                    return Some(FilesHold {
                        _lock: lock,
                        _slot: slot,
                    });
                }
                Ok(None) => "ほかで走査か移動をしている（毎晩の取り込みや、もう 1 つ開いた pmm）ので、終わるまで移せません".into(),
                Err(e) => lock_error(&e),
            },
            None => self
                .moves_blocked()
                .unwrap_or_else(|| "走査の途中なので、終わるまで移せません".into()),
        };
        self.set_note(why, None, true);
        cx.notify();
        None
    }

    /// Queues pmm-worker for `kind` with `args` (the command and its own arguments); it starts when its slot
    /// is free (design doc 5.4). Nothing happens when a job of `kind` already runs or waits.
    fn start_job(&mut self, kind: JobKind, args: Vec<OsString>, cx: &mut Context<Self>) {
        if self.queued(kind) {
            return;
        }
        if self.worker.is_none() {
            self.no_worker(cx);
            return;
        }
        if self.push_job(kind, args).is_ok() {
            self.error = None;
        }
        self.take_jobs(cx);
    }

    /// Queues `kind` on this data_dir (scan, analyze, folder-stats, match-people).
    pub fn start(&mut self, kind: JobKind, cx: &mut Context<Self>) {
        let args = self.data_dir_args(kind);
        self.start_job(kind, args, cx);
    }

    /// Takes the waiting jobs off the queue and asks the running ones to stop; 「全部まとめて」 stops there.
    pub fn cancel_job(&mut self, cx: &mut Context<Self>) {
        self.queue.cancel_all();
        if self.chain.as_ref().is_some_and(Chain::running) {
            self.stop_chain("取り消しました".into());
        }
        cx.notify();
    }

    /// `scan` of every root.
    pub fn start_scan(&mut self, cx: &mut Context<Self>) {
        self.start(JobKind::Scan, cx);
    }

    /// The owner chose `role` for folder `folder` (`name` is how the note calls it): writes it with
    /// `role_source='owner'`, then brings the persons in line (design doc 2.4), on the background executor.
    pub fn set_role(
        &mut self,
        folder: i64,
        role: &'static str,
        name: String,
        cx: &mut Context<Self>,
    ) {
        let db = self.db.clone();
        let work = cx.background_executor().spawn(async move {
            let mut conn = db.lock().unwrap();
            let change = pmm_db::folders::set_role(&mut conn, folder, role)?;
            let sync = pmm_domain::persons::sync_persons(&mut conn)?;
            Ok::<_, rusqlite::Error>((change, sync))
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                match got {
                    Ok((change, sync)) => {
                        let mut t = format!("{name} を「{}」にしました", role_label(role));
                        if change.below > 0 {
                            t.push_str(&format!("。下の {} 個は中身にしました", change.below));
                        }
                        if !sync.created.is_empty() {
                            t.push_str(&format!("。人物を {} 人作りました", sync.created.len()));
                        }
                        if role == "category" {
                            t.push_str("。下のフォルダの役割は次の推定で決め直します");
                        }
                        s.set_note(t, None, false);
                    }
                    Err(e) => s.set_note(format!("役割を変えられません: {e}"), None, true),
                }
                s.reload(cx);
            });
        })
        .detach();
    }
}

impl Session {
    /// Says `text` on the line under the screens (`error`: as something that went wrong).
    pub fn say(&mut self, text: String, error: bool, cx: &mut Context<Self>) {
        self.set_note(text, None, error);
        cx.notify();
    }
}

impl Session {
    /// Remembers `d` for `Ctrl+Z`; says so and returns false when the record cannot be read.
    fn remember(&mut self, d: Decided, cx: &mut Context<Self>) -> bool {
        let newest = pmm_db::reads::newest_in_effect(&self.ro.lock().unwrap());
        match newest {
            Ok(at) => self.decided.push((at, d)),
            Err(e) => {
                self.say(format!("記録を読めません: {e}"), true, cx);
                return false;
            }
        }
        true
    }

    /// `K` on 混入候補: `files` are `person`'s, so they are no outliers of theirs again (`verdicts`).
    pub fn set_member(
        &mut self,
        files: Vec<i64>,
        person: i64,
        who: String,
        cx: &mut Context<Self>,
    ) {
        self.decide(Written::Member { files, person, who }, cx);
    }

    /// Writes `d`, and remembers it for `Ctrl+Z`.
    pub fn decide(&mut self, d: Written, cx: &mut Context<Self>) {
        if self.busy {
            self.say("ほかの操作の途中です".into(), true, cx);
            return;
        }
        if self.remember(Decided::Written(d.clone()), cx) {
            self.write(d, true, cx);
        }
    }

    fn write(&mut self, d: Written, on: bool, cx: &mut Context<Self>) {
        // what comes next (Ctrl+Z among it) waits for the writing
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let settings = self.settings.clone();
        let work = cx
            .background_executor()
            .spawn(async move { d.write(on, &mut db.lock().unwrap(), &settings) });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                s.busy = false;
                let error = got.is_err();
                if on && error {
                    s.decided.pop();
                }
                s.set_note(got.unwrap_or_else(|e| e), None, error);
                s.reload(cx);
            });
        })
        .detach();
    }

    /// `S` on 混入候補: passes `files` over until the app is closed (`on`), or takes that back.
    pub fn set_passed(&mut self, files: Vec<i64>, on: bool, cx: &mut Context<Self>) {
        let n = files.len();
        if on {
            if self.remember(Decided::Passed(files.clone()), cx) {
                Arc::make_mut(&mut self.passed).extend(files);
                let text = format!("{n} 件を見送りました（アプリを閉じるまで。Ctrl+Z で戻せます）");
                self.say(text, false, cx);
            }
            return;
        }
        Arc::make_mut(&mut self.passed).retain(|f| !files.contains(f));
        for (_, d) in &mut self.decided {
            if let Decided::Passed(p) = d {
                p.retain(|f| !files.contains(f));
            }
        }
        self.decided
            .retain(|(_, d)| !matches!(d, Decided::Passed(p) if p.is_empty()));
        self.say(format!("{n} 件の見送りを戻しました"), false, cx);
    }

    /// `S` on 統合候補: passes the pair over until the app is closed (`on`), or takes that back.
    pub fn set_passed_pair(&mut self, pair: (i64, i64), on: bool, cx: &mut Context<Self>) {
        if on {
            if self.remember(Decided::PassedPair(pair), cx) {
                Arc::make_mut(&mut self.passed_pairs).insert(pair);
                let text = "この組を見送りました（アプリを閉じるまで。Ctrl+Z で戻せます）";
                self.say(text.into(), false, cx);
            }
            return;
        }
        Arc::make_mut(&mut self.passed_pairs).remove(&pair);
        self.decided
            .retain(|(_, d)| *d != Decided::PassedPair(pair));
        self.say("見送りを戻しました".into(), false, cx);
    }

    fn take_back(&mut self, d: Decided, cx: &mut Context<Self>) {
        match d {
            Decided::Written(d) => self.write(d, false, cx),
            Decided::Passed(files) => self.set_passed(files, false, cx),
            Decided::PassedPair(pair) => self.set_passed_pair(pair, false, cx),
        }
    }
}

/// The words of `folders.role` (design doc 6.3).
pub fn role_label(role: &str) -> &str {
    match role {
        "category" => "分類",
        "person" => "人物",
        "content" => "中身",
        "group" => "グループ",
        "sort" => "振り分け",
        "unset" => "未定",
        other => other,
    }
}

enum Moved {
    Planned {
        files: usize,
        refused: usize,
    },
    Done {
        /// photos and videos moved, and those that could not be (sidecars are not counted)
        moved: usize,
        media_failed: usize,
        report: Report,
        /// why the plan left items out (nothing of them moved)
        refused: Vec<String>,
        /// what came after the move (a new person's folder made a person), said at the end of the line
        after: Option<Result<(), String>>,
    },
}

/// What a note says of an operation: (text, the operation to undo, whether it went wrong).
type Said = (String, Option<i64>, bool);

/// `Y` on 統合候補: `away` becomes `keep`, and what is in their folders goes there (or, unless `real`, only says so).
/// Also the decision to remember when undoing the move does not take it back.
fn merge(
    conn: &mut Connection,
    settings: &Settings,
    keep: &Named,
    away: &Named,
    decided: bool,
    real: bool,
) -> Result<(Said, Option<Written>), String> {
    let (k, a) = (&keep.name, &away.name);
    if !real {
        let plan = people::plan_merge(conn, settings, keep.id, away.id)?;
        let mut t = format!("「{a}」を「{k}」に統合して、中身を移す予定です（動かしていません）");
        if !plan.refused.is_empty() {
            t.push_str(&format!("。{} か所は移せません", plan.refused.len()));
        }
        return Ok(((t, None, false), None));
    }
    let m = people::merge_and_move(conn, settings, keep.id, away.id, decided)?;
    let mut t = if decided {
        format!("「{a}」の残りから {} 件を「{k}」へ移しました", m.moved)
    } else {
        format!("「{a}」を「{k}」に統合し、{} 件移しました", m.moved)
    };
    if m.waits {
        let why = m.why.unwrap_or_else(|| "フォルダが残っています".into());
        t.push_str(&format!(
            "。{} 件はまだ移せていません（{why}）。「統合候補」の先頭に出ます",
            m.left
        ));
    }
    let alone = !decided && !m.with_batch;
    let d = alone.then(|| Written::Merged {
        away: away.clone(),
        into: keep.clone(),
        on: true,
    });
    let batch = m.batch.filter(|_| !alone);
    Ok(((t, batch, m.waits), d))
}

/// What the owner does to a person.
#[derive(Debug, Clone)]
pub enum PersonOp {
    Rename {
        person: i64,
        name: String,
    },
    /// their folder goes into this category folder
    Category {
        person: i64,
        root: String,
        rel: String,
    },
    TakeOut {
        files: Vec<i64>,
        to: TakeOut,
    },
    /// `away` is the same person as `keep`; `decided`: that is recorded already, what waited is moved
    Merge {
        keep: Named,
        away: Named,
        decided: bool,
    },
}

/// Runs a plan that moves files (or, unless `real`, only counts what it would move). `new` is the folder
/// (root, rel_dir) the move makes for a new person.
fn run_files(
    conn: &mut Connection,
    settings: &Settings,
    plan: &Plan,
    reason: &str,
    real: bool,
    new: Option<(&str, &str)>,
) -> Result<Moved, String> {
    // the owner counts photos and videos; their sidecars go along
    let media: Vec<&str> = plan
        .steps
        .iter()
        .filter(|s| s.action.is_file() && s.parent.is_none())
        .map(|s| s.src.as_str())
        .collect();
    if !real {
        return Ok(Moved::Planned {
            files: media.len(),
            refused: plan.refused.len(),
        });
    }
    let report = pmm_fs::run(conn, settings, plan, reason).map_err(|e| e.to_string())?;
    let media_failed = report
        .failed
        .iter()
        .filter(|f| media.contains(&f.src.as_str()))
        .count();
    let moved = media.len() - media_failed;
    let after = new
        .filter(|_| moved > 0)
        .map(|(root, rel)| make_person(conn, root, rel, report.batch));
    Ok(Moved::Done {
        moved,
        media_failed,
        report,
        refused: plan.refused.iter().map(|r| r.why.clone()).collect(),
        after,
    })
}

/// Where a move goes.
enum Target {
    Person(i64),
    /// a new folder (`rel` under `root`) for a new person
    New {
        root: String,
        rel: String,
    },
    /// a group's folder
    Group {
        root: String,
        rel: String,
    },
}

/// The new folder (`root`, `rel`), made by the move `batch`, becomes a person's folder and gets its person.
fn make_person(
    conn: &mut Connection,
    root: &str,
    rel: &str,
    batch: Option<i64>,
) -> Result<(), String> {
    let id = pmm_db::folders::id_of(conn, root, rel)
        .map_err(|e| e.to_string())?
        .ok_or_else(|| "作ったフォルダが記録にありません".to_owned())?;
    if let Some(batch) = batch {
        people::leave_merged(conn, id, batch).map_err(|e| e.to_string())?;
    }
    pmm_db::folders::set_role(conn, id, "person").map_err(|e| e.to_string())?;
    pmm_domain::persons::sync_persons(conn).map_err(|e| e.to_string())?;
    Ok(())
}

/// The line under a move: (text, the operation to undo, whether it, or a part of it, went wrong).
fn move_note(name: &str, m: &Moved) -> (String, Option<i64>, bool) {
    match m {
        Moved::Planned { files, refused } => {
            let mut t = format!("{name} へ {files} 件を移す予定です（動かしていません）");
            if *refused > 0 {
                t.push_str(&format!("。{refused} 件は移せません"));
            }
            (t, None, false)
        }
        Moved::Done {
            moved,
            media_failed,
            report,
            refused,
            after,
        } => {
            let mut t = format!("{name} へ {moved} 件移しました");
            if let Some(Err(e)) = after {
                t.push_str(&format!(
                    "。人物にできませんでした（{e}）。「フォルダの役割」画面で P で決めてください"
                ));
            }
            let n_failed = media_failed + refused.len();
            if n_failed > 0 {
                let why = report
                    .failed
                    .first()
                    .map(|f| f.error.clone())
                    .or_else(|| refused.first().cloned())
                    .unwrap_or_default();
                t.push_str(&format!("。{n_failed} 件は動かせませんでした（{why}）"));
            }
            if report.removed_dirs > 0 {
                t.push_str(&format!(
                    "。空のフォルダを {} 個片付けました",
                    report.removed_dirs
                ));
            }
            // nothing done, nothing to take back: `Ctrl+Z` goes to the operation before it
            let batch = report
                .batch
                .filter(|_| *moved > 0 || report.removed_dirs > 0);
            let wrong = n_failed > 0 || matches!(after, Some(Err(_)));
            (t, batch, wrong)
        }
    }
}
