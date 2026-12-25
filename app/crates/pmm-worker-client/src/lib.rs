//! Running pmm-worker and reading its progress (design doc 4.2 and 4.4, M1 plan 1.11).
//!
//! Built on M0's `worker.rs`: stdout is read on a thread of its own and only the latest state is kept, so
//! the screen draws once per frame however fast the lines come. The worker is put in a Job Object, so it
//! and anything it started end with this process, even when this process is killed.
//!
//! - [`Worker::start`] starts it; [`Worker::state`] is the latest state; [`Worker::version`] changes with
//!   every change, so the screen can skip copying the state when nothing happened.
//! - [`Worker::cancel`] writes `{"t":"cancel"}` on its stdin. If it has not ended after
//!   [`Options::cancel_grace`] (10 s, design doc 4.2) the job is ended.
//! - stderr is the worker's log: it goes to [`Options::stderr_log`], and its last lines are kept for the
//!   screen.
//! - A line off the protocol is counted and otherwise ignored; it never ends the reading.
//! - [`Queue`] runs workers one per slot (GPU, files, CPU), the others waiting (design doc 5.4).
//! - [`FileLock`] keeps the owner's moves off a scan of another process.
//! - [`Server`] is the resident `serve`: requests on stdin, each answered by a `reply` line (design doc
//!   4.5). The queue keeps it in the GPU slot and stops it when a GPU job is to start.

mod job;
pub mod lock;
pub mod protocol;
pub mod queue;
pub mod server;

use std::fs::OpenOptions;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

pub use lock::FileLock;
pub use protocol::{Bye, ByeStatus, ErrorLine, Hello, Item, Level, Line, Phase, Progress, Reply};
pub use queue::{Hold, JobId, JobView, Queue, Slot, Spec, Status};
pub use server::{ServeError, Server};

use job::Job;

const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// How many `item` lines are kept; past it they are only counted.
pub const MAX_ITEMS: usize = 1000;
/// How many lines of stderr are kept for the screen.
pub const STDERR_TAIL: usize = 20;
/// How long to wait for the pipes to close after the worker ended, before ending what it left running.
const PIPE_GRACE: Duration = Duration::from_secs(2);

pub struct Options {
    /// Where stderr goes (appended; the folders are made). `None`: kept only as the tail in the state.
    pub stderr_log: Option<PathBuf>,
    /// How long a cancel may take before the worker is ended.
    pub cancel_grace: Duration,
    /// Called (on a reading thread) after every change, e.g. to wake the screen.
    pub on_change: Option<Arc<dyn Fn() + Send + Sync>>,
    /// Called (on the stdout thread) with every `reply` line, which is not kept in the state.
    pub on_reply: Option<Arc<dyn Fn(Reply) + Send + Sync>>,
}

impl Default for Options {
    fn default() -> Self {
        Self {
            stderr_log: None,
            cancel_grace: Duration::from_secs(10),
            on_change: None,
            on_reply: None,
        }
    }
}

/// How the worker ended (design doc 4.2).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Done,
    Failed,
    GpuAborted,
    Cancelled,
    BadArgs,
    SchemaMismatch,
    Busy,
    /// The disk is full, or nothing can be written for another reason.
    CannotWrite,
    /// Ended by us: no answer to a cancel in time, or [`Worker::kill`].
    Killed,
    /// Ended without its last line (`bye`), or with an exit code the worker never uses.
    Crashed,
}

impl Outcome {
    pub fn label(self) -> &'static str {
        match self {
            Self::Done => "終わりました",
            Self::Failed => "失敗しました",
            Self::GpuAborted => "GPU の失敗で止まりました",
            Self::Cancelled => "取り消しました",
            Self::BadArgs => "引数か設定に誤りがあります",
            Self::SchemaMismatch => "DB の版が合いません",
            Self::Busy => "別のワーカーが動いています",
            Self::CannotWrite => "ディスクに書けません。空きを確かめてください",
            Self::Killed => "応答がないので終わらせました",
            Self::Crashed => "異常終了しました",
        }
    }

    fn of(code: Option<i32>, killed: bool, saw_bye: bool) -> Self {
        if killed {
            return Self::Killed;
        }
        if !saw_bye {
            return Self::Crashed;
        }
        match code {
            Some(0) => Self::Done,
            Some(1) => Self::Failed,
            Some(2) => Self::GpuAborted,
            Some(3) => Self::Cancelled,
            Some(4) => Self::BadArgs,
            Some(5) => Self::SchemaMismatch,
            Some(6) => Self::Busy,
            Some(7) => Self::CannotWrite,
            _ => Self::Crashed,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Exit {
    pub code: Option<i32>,
    pub outcome: Outcome,
}

/// The latest of everything the worker said.
#[derive(Clone, Debug, Default)]
pub struct State {
    pub pid: u32,
    pub hello: Option<Hello>,
    pub phase: Option<Phase>,
    pub progress: Option<Progress>,
    /// The first [`MAX_ITEMS`] warnings and errors.
    pub items: Vec<Item>,
    pub items_dropped: u64,
    pub result: Option<serde_json::Map<String, serde_json::Value>>,
    pub error: Option<ErrorLine>,
    pub bye: Option<Bye>,
    /// Every line read, good or bad.
    pub lines: u64,
    /// The `reply` lines among them (handed to [`Options::on_reply`]).
    pub replies: u64,
    pub bad_lines: u64,
    /// Why the last bad line was not taken.
    pub last_bad: Option<String>,
    pub stderr_tail: Vec<String>,
    pub cancel_requested: bool,
    pub exit: Option<Exit>,
}

impl State {
    fn take(&mut self, line: Line) {
        match line {
            Line::Hello(h) => self.hello = Some(h),
            Line::Phase(p) => self.phase = Some(p),
            Line::Progress(p) => self.progress = Some(p),
            Line::Item(i) if self.items.len() < MAX_ITEMS => self.items.push(i),
            Line::Item(_) => self.items_dropped += 1,
            Line::Result(r) => self.result = Some(r),
            Line::Error(e) => self.error = Some(e),
            Line::Bye(b) => self.bye = Some(b),
            // handed to Options::on_reply by read_stdout
            Line::Reply(_) => self.replies += 1,
        }
    }
}

struct Shared {
    state: Mutex<State>,
    ended: Condvar,
    version: AtomicU64,
    killed: AtomicBool,
    on_change: Option<Arc<dyn Fn() + Send + Sync>>,
    on_reply: Option<Arc<dyn Fn(Reply) + Send + Sync>>,
}

impl Shared {
    fn change(&self, f: impl FnOnce(&mut State)) {
        f(&mut self.state.lock().unwrap());
        self.version.fetch_add(1, Ordering::Release);
        if let Some(cb) = &self.on_change {
            cb();
        }
    }
}

/// A running (or ended) worker. Dropping it ends the worker if it is still running.
pub struct Worker {
    shared: Arc<Shared>,
    stdin: Mutex<Option<ChildStdin>>,
    job: Arc<Job>,
    cancel_grace: Duration,
}

impl Worker {
    /// Starts `cmd` (its stdio and window flags are set here). Fails if it cannot start or cannot be put
    /// in a Job Object; then nothing is left running.
    pub fn start(mut cmd: Command, opts: Options) -> io::Result<Self> {
        cmd.stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW);
        let mut child = cmd.spawn()?;
        let job = match Job::holding(&child) {
            Ok(j) => Arc::new(j),
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(io::Error::other(format!("Job Object: {e}")));
            }
        };
        let shared = Arc::new(Shared {
            state: Mutex::new(State {
                pid: child.id(),
                ..State::default()
            }),
            ended: Condvar::new(),
            version: AtomicU64::new(0),
            killed: AtomicBool::new(false),
            on_change: opts.on_change,
            on_reply: opts.on_reply,
        });
        let stdin = child.stdin.take();
        let stdout = child.stdout.take().expect("piped");
        let stderr = child.stderr.take().expect("piped");

        let (closed_tx, closed_rx) = mpsc::channel::<()>();
        let sh = shared.clone();
        let tx = closed_tx.clone();
        spawn_named("worker-stdout", move || {
            read_stdout(stdout, &sh);
            let _ = tx.send(());
        });
        let sh = shared.clone();
        let log = opts.stderr_log;
        spawn_named("worker-stderr", move || {
            read_stderr(stderr, log, &sh);
            let _ = closed_tx.send(());
        });
        let sh = shared.clone();
        let jb = job.clone();
        spawn_named("worker-wait", move || {
            let code = child.wait().ok().and_then(|s| s.code());
            // Wait for both pipes to close, so every line is in the state before the end is. Something
            // the worker started may still hold them open: end it.
            let mut closed = 0;
            while closed < 2 {
                match closed_rx.recv_timeout(PIPE_GRACE) {
                    Ok(()) => closed += 1,
                    Err(mpsc::RecvTimeoutError::Timeout) => jb.terminate(),
                    Err(mpsc::RecvTimeoutError::Disconnected) => break,
                }
            }
            let killed = sh.killed.load(Ordering::Acquire);
            sh.change(|s| {
                let outcome = Outcome::of(code, killed, s.bye.is_some());
                s.exit = Some(Exit { code, outcome });
            });
            sh.ended.notify_all();
        });

        Ok(Self {
            shared,
            stdin: Mutex::new(stdin),
            job,
            cancel_grace: opts.cancel_grace,
        })
    }

    /// A copy of the latest state.
    pub fn state(&self) -> State {
        self.shared.state.lock().unwrap().clone()
    }

    /// Changes whenever the state does.
    pub fn version(&self) -> u64 {
        self.shared.version.load(Ordering::Acquire)
    }

    pub fn exit(&self) -> Option<Exit> {
        self.shared.state.lock().unwrap().exit
    }

    /// Asks the worker to stop at the next file boundary; ends it if it has not stopped after the grace
    /// time. Asking again does nothing.
    pub fn cancel(&self) {
        {
            let mut s = self.shared.state.lock().unwrap();
            if s.exit.is_some() || s.cancel_requested {
                return;
            }
            s.cancel_requested = true;
        }
        self.shared.version.fetch_add(1, Ordering::Release);
        if let Some(cb) = &self.shared.on_change {
            cb();
        }
        if let Some(stdin) = self.stdin.lock().unwrap().as_mut() {
            // Fails only when the worker is already gone; the end is then on its way.
            let _ = stdin
                .write_all(b"{\"t\":\"cancel\"}\n")
                .and_then(|()| stdin.flush());
        }
        let shared = self.shared.clone();
        let job = self.job.clone();
        let grace = self.cancel_grace;
        spawn_named("worker-cancel", move || {
            let s = shared.state.lock().unwrap();
            let (s, _) = shared
                .ended
                .wait_timeout_while(s, grace, |s| s.exit.is_none())
                .unwrap();
            if s.exit.is_none() {
                drop(s);
                shared.killed.store(true, Ordering::Release);
                job.terminate();
            }
        });
    }

    /// Writes one line (a newline is added) on the worker's stdin. Fails when the worker is gone.
    pub fn send(&self, line: &[u8]) -> io::Result<()> {
        let mut stdin = self.stdin.lock().unwrap();
        let Some(stdin) = stdin.as_mut() else {
            return Err(io::Error::from(io::ErrorKind::BrokenPipe));
        };
        stdin
            .write_all(line)
            .and_then(|()| stdin.write_all(b"\n"))
            .and_then(|()| stdin.flush())
    }

    /// Ends the worker and everything it started now.
    pub fn kill(&self) {
        if self.exit().is_none() {
            self.shared.killed.store(true, Ordering::Release);
            self.job.terminate();
        }
    }

    /// Waits until the worker has ended and its output is read, at most `timeout` (`None`: no limit).
    pub fn wait(&self, timeout: Option<Duration>) -> Option<Exit> {
        let s = self.shared.state.lock().unwrap();
        let s = match timeout {
            Some(t) => {
                self.shared
                    .ended
                    .wait_timeout_while(s, t, |s| s.exit.is_none())
                    .unwrap()
                    .0
            }
            None => self
                .shared
                .ended
                .wait_while(s, |s| s.exit.is_none())
                .unwrap(),
        };
        s.exit
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        self.kill();
    }
}

fn spawn_named(name: &str, f: impl FnOnce() + Send + 'static) {
    std::thread::Builder::new()
        .name(name.into())
        .spawn(f)
        .expect("spawn a worker thread");
}

fn read_stdout(stdout: impl Read, shared: &Shared) {
    // split, not lines: one line that is not UTF-8 must not end the reading.
    for raw in BufReader::new(stdout).split(b'\n') {
        let Ok(raw) = raw else { break };
        // Parse outside the lock; the screen only ever takes it briefly.
        let parsed = protocol::parse_line(&raw);
        let reply = match &parsed {
            Ok(Line::Reply(r)) => Some(r.clone()),
            _ => None,
        };
        shared.change(|s| {
            s.lines += 1;
            match parsed {
                Ok(line) => s.take(line),
                Err(bad) => {
                    s.bad_lines += 1;
                    s.last_bad = Some(bad.0);
                }
            }
        });
        if let (Some(r), Some(cb)) = (reply, &shared.on_reply) {
            cb(r);
        }
    }
}

fn read_stderr(stderr: impl Read, log: Option<PathBuf>, shared: &Shared) {
    let mut file = log.and_then(|path| {
        if let Some(dir) = path.parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        OpenOptions::new()
            .create(true)
            .append(true)
            .open(&path)
            .inspect_err(|e| eprintln!("[worker] cannot write {}: {e}", path.display()))
            .ok()
    });
    for raw in BufReader::new(stderr).split(b'\n') {
        let Ok(raw) = raw else { break };
        if let Some(f) = file.as_mut() {
            let _ = f.write_all(&raw).and_then(|()| f.write_all(b"\n"));
        }
        let text = String::from_utf8_lossy(&raw).trim_end().to_string();
        if text.is_empty() {
            continue;
        }
        shared.change(|s| {
            if s.stderr_tail.len() == STDERR_TAIL {
                s.stderr_tail.remove(0);
            }
            s.stderr_tail.push(text);
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn outcomes_follow_the_exit_codes_only_after_a_bye() {
        assert_eq!(Outcome::of(Some(0), false, true), Outcome::Done);
        assert_eq!(Outcome::of(Some(3), false, true), Outcome::Cancelled);
        assert_eq!(Outcome::of(Some(6), false, true), Outcome::Busy);
        assert_eq!(Outcome::of(Some(7), false, true), Outcome::CannotWrite);
        assert_eq!(Outcome::of(Some(0), false, false), Outcome::Crashed);
        assert_eq!(Outcome::of(Some(1), false, false), Outcome::Crashed);
        assert_eq!(Outcome::of(Some(9), false, true), Outcome::Crashed);
        assert_eq!(Outcome::of(Some(0), true, true), Outcome::Killed);
    }
}
