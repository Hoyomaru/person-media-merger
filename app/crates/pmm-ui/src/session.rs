//! What the main window and the watch window share (design doc 6.3: one process, so the candidates and the
//! undo are shared): the settings, the database, the files to sort in memory, the last move, and the worker
//! that is running.
//!
//! Moves, undos and reads of the index run on the background executor; the screens observe the session and
//! draw what it holds. `meta.data_version` is looked at every 2 seconds (design doc 6.4), and the index is read
//! again when it moved (a move, an undo, or the worker changed the database).

use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use gpui::{Context, Task};
use rusqlite::Connection;

use pmm_core::config::Settings;
use pmm_domain::sorting::SortIndex;
use pmm_fs::{Report, Unsure, plan_moves};
use pmm_worker_client::{Options, State, Worker};

/// How often `meta.data_version` is looked at.
pub const DATA_POLL: Duration = Duration::from_secs(2);
/// How often a running worker's state is taken in.
const JOB_POLL: Duration = Duration::from_millis(100);
/// How long 「元に戻す」 stays under a move.
pub const UNDO_SHOWN: Duration = Duration::from_secs(8);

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
    pub dry_moves: bool,
    /// `meta.migrated_from_v25` is set: the rehearsal's database (M1 plan 2)
    pub migrated: bool,
    pub unsure: Vec<Unsure>,
    pub worker: Option<WorkerCommand>,
}

/// Opens the data_dir: its pmm.toml, its database (upgraded when older), then settles the operations a crash
/// left half done (design doc 6.5, 6). Err: the message to show.
pub fn open(
    data_dir: &Path,
    dry_moves: bool,
    worker: Option<WorkerCommand>,
) -> Result<Parts, String> {
    let toml_path = data_dir.join("pmm.toml");
    let text = std::fs::read_to_string(&toml_path)
        .map_err(|e| format!("設定ファイルを読めません: {}: {e}", toml_path.display()))?;
    let settings = Settings::from_toml(&text).map_err(|e| e.to_string())?;
    let db_path = data_dir.join(pmm_db::DB_NAME);
    let mut db = pmm_db::open(&db_path).map_err(|e| e.to_string())?;
    let unsure = if dry_moves {
        // a dry run moves nothing, so it leaves the record as it is
        Vec::new()
    } else {
        pmm_fs::recover_planned(&mut db, &settings).map_err(|e| e.to_string())?
    };
    let ro = pmm_db::open_read_only(&db_path).map_err(|e| e.to_string())?;
    let migrated = pmm_db::sorting::meta(&ro, "migrated_from_v25")
        .map_err(|e| e.to_string())?
        .is_some();
    Ok(Parts {
        data_dir: data_dir.to_owned(),
        settings,
        db,
        ro,
        dry_moves,
        migrated,
        unsure,
        worker,
    })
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

/// What the worker is for.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobKind {
    Scan,
    MigrateCheck,
    Migrate,
}

impl JobKind {
    pub fn label(self) -> &'static str {
        match self {
            JobKind::Scan => "走査",
            JobKind::MigrateCheck => "移行の検査（--dry-run）",
            JobKind::Migrate => "移行",
        }
    }
}

pub struct Job {
    pub kind: JobKind,
    pub worker: Arc<Worker>,
    /// the latest state taken in
    pub state: State,
    pub started: Instant,
}

impl Job {
    pub fn running(&self) -> bool {
        self.state.exit.is_none()
    }
}

pub struct Session {
    pub data_dir: PathBuf,
    pub settings: Arc<Settings>,
    db: Arc<Mutex<Connection>>,
    ro: Arc<Mutex<Connection>>,
    pub dry_moves: bool,
    pub migrated: bool,
    /// the owner said real moves are meant on the rehearsal's database
    pub moves_confirmed: bool,
    pub index: Arc<SortIndex>,
    pub data_version: i64,
    /// raised whenever the database may have changed: the screens read again when it moves
    pub generation: u64,
    pub note: Option<Note>,
    /// a move or an undo is running
    pub busy: bool,
    pub unsure: Vec<Unsure>,
    pub job: Option<Job>,
    /// the last job that ended (shown until the next one starts)
    pub last_job: Option<Job>,
    pub worker: Option<WorkerCommand>,
    pub error: Option<String>,
    _poll: Task<()>,
}

impl Session {
    pub fn new(parts: Parts, cx: &mut Context<Self>) -> Self {
        let index = SortIndex::load(&parts.ro, &parts.settings);
        let data_version = pmm_db::data_version(&parts.ro).unwrap_or(0);
        let (index, error) = match index {
            Ok(i) => (i, None),
            Err(e) => (SortIndex::default(), Some(format!("DB を読めません: {e}"))),
        };
        let poll = cx.spawn(async move |this, cx| {
            loop {
                cx.background_executor().timer(DATA_POLL).await;
                if this.update(cx, |s, cx| s.check_data_version(cx)).is_err() {
                    break;
                }
            }
        });
        Session {
            data_dir: parts.data_dir,
            settings: Arc::new(parts.settings),
            db: Arc::new(Mutex::new(parts.db)),
            ro: Arc::new(Mutex::new(parts.ro)),
            dry_moves: parts.dry_moves,
            migrated: parts.migrated,
            moves_confirmed: false,
            index: Arc::new(index),
            data_version,
            generation: 0,
            note: None,
            busy: false,
            unsure: parts.unsure,
            job: None,
            last_job: None,
            worker: parts.worker,
            error,
            _poll: poll,
        }
    }

    /// The read-only connection, for the screens' reads (held briefly, on any thread).
    pub fn ro(&self) -> Arc<Mutex<Connection>> {
        self.ro.clone()
    }

    /// Whether a move really moves files: not with `--dry-moves`, and on the rehearsal's database only once the
    /// owner said so (M1 plan 2).
    pub fn moves_for_real(&self) -> bool {
        !self.dry_moves && (!self.migrated || self.moves_confirmed)
    }

    pub fn confirm_real_moves(&mut self, cx: &mut Context<Self>) {
        self.moves_confirmed = true;
        cx.notify();
    }

    /// Whether 「元に戻す」 is still shown under the last move.
    pub fn undo_offer(&self) -> Option<i64> {
        let n = self.note.as_ref()?;
        (n.at.elapsed() < UNDO_SHOWN).then_some(n.batch).flatten()
    }

    fn set_note(&mut self, text: String, batch: Option<i64>, error: bool) {
        self.note = Some(Note {
            text,
            batch,
            error,
            at: Instant::now(),
        });
    }

    fn check_data_version(&mut self, cx: &mut Context<Self>) {
        let v = pmm_db::data_version(&self.ro.lock().unwrap()).unwrap_or(self.data_version);
        if v != self.data_version {
            self.reload(cx);
        }
    }

    /// Reads the files to sort again, on the background executor.
    pub fn reload(&mut self, cx: &mut Context<Self>) {
        let ro = self.ro.clone();
        let settings = self.settings.clone();
        let read = cx.background_executor().spawn(async move {
            let conn = ro.lock().unwrap();
            let v = pmm_db::data_version(&conn)?;
            Ok::<_, rusqlite::Error>((SortIndex::load(&conn, &settings)?, v))
        });
        cx.spawn(async move |this, cx| {
            let got = read.await;
            let _ = this.update(cx, |s, cx| {
                match got {
                    Ok((index, v)) => {
                        s.index = Arc::new(index);
                        s.data_version = v;
                    }
                    Err(e) => s.error = Some(format!("DB を読めません: {e}")),
                }
                s.generation += 1;
                cx.notify();
            });
        })
        .detach();
    }

    /// Moves `files` into `person`'s folder (design doc 6.5), or, when moves are not for real, only plans it
    /// and says what would move.
    pub fn sort_move(&mut self, files: Vec<i64>, person: i64, cx: &mut Context<Self>) {
        if self.busy || files.is_empty() {
            return;
        }
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let index = self.index.clone();
        let settings = self.settings.clone();
        let real = self.moves_for_real();
        let name = index
            .person(person)
            .map(|p| p.name.clone())
            .unwrap_or_default();
        let work = cx.background_executor().spawn(async move {
            let mut conn = db.lock().unwrap();
            let side = pmm_db::sorting::sidecars(&conn, &files).map_err(|e| e.to_string())?;
            let items = index.sort_items(&files, person, &side)?;
            let plan = plan_moves(&items);
            if !real {
                return Ok(Moved::Planned {
                    files: plan
                        .steps
                        .iter()
                        .filter(|s| s.action.is_file() && s.parent.is_none())
                        .count(),
                    refused: plan.refused.len(),
                });
            }
            let report =
                pmm_fs::run(&mut conn, &settings, &plan, "sort").map_err(|e| e.to_string())?;
            // the owner counts photos and videos; their sidecars go along
            let media: Vec<&str> = plan
                .steps
                .iter()
                .filter(|s| s.action.is_file() && s.parent.is_none())
                .map(|s| s.src.as_str())
                .collect();
            let media_failed = report
                .failed
                .iter()
                .filter(|f| media.contains(&f.src.as_str()))
                .count();
            Ok::<_, String>(Moved::Done {
                moved: media.len() - media_failed,
                media_failed,
                report,
                refused: plan.refused.iter().map(|r| r.why.clone()).collect(),
            })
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
                s.reload(cx);
            });
        })
        .detach();
    }

    /// Undoes the operation `batch` (design doc 6.5, 7), or says which later ones to undo first.
    pub fn undo(&mut self, batch: i64, cx: &mut Context<Self>) {
        if self.busy {
            return;
        }
        self.busy = true;
        cx.notify();
        let db = self.db.clone();
        let settings = self.settings.clone();
        let work = cx.background_executor().spawn(async move {
            let mut conn = db.lock().unwrap();
            pmm_fs::undo(&mut conn, &settings, batch)
        });
        cx.spawn(async move |this, cx| {
            let got = work.await;
            let _ = this.update(cx, |s, cx| {
                s.busy = false;
                match got {
                    Ok(r) if r.failed.is_empty() => s.set_note(
                        format!("操作 {batch} を戻しました（{} 件）", r.undone),
                        None,
                        false,
                    ),
                    Ok(r) => s.set_note(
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
                s.reload(cx);
            });
        })
        .detach();
    }

    /// Starts pmm-worker for `kind` with `args` (the command and its own arguments). One at a time.
    pub fn start_job(&mut self, kind: JobKind, args: Vec<OsString>, cx: &mut Context<Self>) {
        if self.job.is_some() {
            return;
        }
        let Some(w) = &self.worker else {
            self.error =
                Some("pmm-worker が見つかりません（--worker で場所を指定してください）".into());
            cx.notify();
            return;
        };
        let mut cmd = Command::new(&w.program);
        cmd.args(&w.args).args(&args);
        let opts = Options {
            stderr_log: Some(self.data_dir.join("logs").join("worker.log")),
            ..Options::default()
        };
        let worker = match Worker::start(cmd, opts) {
            Ok(w) => Arc::new(w),
            Err(e) => {
                self.error = Some(format!("pmm-worker を起動できません: {e}"));
                cx.notify();
                return;
            }
        };
        self.error = None;
        self.job = Some(Job {
            kind,
            state: worker.state(),
            worker: worker.clone(),
            started: Instant::now(),
        });
        cx.notify();
        cx.spawn(async move |this, cx| {
            let mut seen = u64::MAX;
            loop {
                cx.background_executor().timer(JOB_POLL).await;
                let v = worker.version();
                if v == seen {
                    continue;
                }
                seen = v;
                let state = worker.state();
                let ended = state.exit.is_some();
                let alive = this.update(cx, |s, cx| {
                    if let Some(job) = &mut s.job {
                        job.state = state;
                    }
                    if ended {
                        s.last_job = s.job.take();
                        s.reload(cx);
                    }
                    cx.notify();
                });
                if ended || alive.is_err() {
                    break;
                }
            }
        })
        .detach();
    }

    /// Asks the running worker to stop.
    pub fn cancel_job(&mut self, cx: &mut Context<Self>) {
        if let Some(job) = &self.job {
            job.worker.cancel();
            cx.notify();
        }
    }

    /// `scan` of every root.
    pub fn start_scan(&mut self, cx: &mut Context<Self>) {
        let args = vec![
            "scan".into(),
            "--data-dir".into(),
            self.data_dir.clone().into(),
        ];
        self.start_job(JobKind::Scan, args, cx);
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
    },
}

/// The line under a move: (text, the operation to undo, whether it went wrong).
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
        } => {
            let mut t = format!("{name} へ {moved} 件移しました");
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
            (t, report.batch, n_failed > 0 && *moved == 0)
        }
    }
}
