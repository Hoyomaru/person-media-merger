//! The order workers run in (design doc 5.3 and 5.4, M2 plan 2.8).
//!
//! Every job belongs to a slot, and each slot runs one job at a time; jobs in different slots run side by
//! side. A job that finds its slot taken waits, and starts when the slot is free (in the order the jobs
//! were queued; [`Queue::raise`] changes it). Cancelling a running job asks it to stop; the next one in its
//! slot starts once it has ended.
//!
//! Work done in this process, like the owner's moves, takes a slot with [`Queue::hold`] instead: it never
//! waits (the button is off while the slot is taken), and while it holds the slot the jobs of that slot
//! wait. So a scan never runs during a move, and a move never runs during a scan (design doc 5.3).
//!
//! A thread of the queue's own starts the jobs, so a job ends and the next one starts even when nobody
//! looks. [`Queue::version`] changes with every change, the jobs' own progress included.
//!
//! The resident `serve` ([`Queue::server`]) takes the GPU slot too, but it gives way: when a GPU job
//! waits, the queue stops it, and the job starts once it has ended. It is started again by the next
//! search after the slot is free (design doc 4.5, M4 plan 4.10). It is not a job: [`Queue::jobs`] does
//! not list it.

use std::collections::VecDeque;
use std::ffi::OsString;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, Weak};
use std::time::Duration;

use crate::{Exit, Options, ServeError, Server, Worker};

/// How many ended jobs are kept.
pub const ENDED_KEPT: usize = 20;

/// What a job needs to itself (design doc 5.4).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Slot {
    /// analyze, reembed, folder-stats, match-people, compare-models, framegrab, serve
    Gpu,
    /// scan, migrate, and the owner's moves: they write where files are
    File,
    /// thumbs, crops
    Cpu,
}

impl Slot {
    pub const ALL: [Slot; 3] = [Slot::Gpu, Slot::File, Slot::Cpu];

    /// The slot of a pmm-worker command; `None` for one this queue does not know.
    pub fn of(command: &str) -> Option<Slot> {
        match command {
            "analyze" | "reembed" | "folder-stats" | "match-people" | "compare-models"
            | "framegrab" | "serve" => Some(Slot::Gpu),
            "scan" | "migrate" => Some(Slot::File),
            "thumbs" | "crops" => Some(Slot::Cpu),
            _ => None,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Slot::Gpu => "GPU",
            Slot::File => "ファイル",
            Slot::Cpu => "CPU",
        }
    }

    fn index(self) -> usize {
        self as usize
    }
}

/// A job to queue: the program to start and what to call it on the screen.
#[derive(Clone, Debug)]
pub struct Spec {
    pub slot: Slot,
    pub label: String,
    pub program: PathBuf,
    pub args: Vec<OsString>,
    /// See [`Options::stderr_log`].
    pub stderr_log: Option<PathBuf>,
    /// See [`Options::cancel_grace`].
    pub cancel_grace: Duration,
}

impl Spec {
    pub fn new(slot: Slot, label: impl Into<String>, program: impl Into<PathBuf>) -> Self {
        Self {
            slot,
            label: label.into(),
            program: program.into(),
            args: Vec::new(),
            stderr_log: None,
            cancel_grace: Options::default().cancel_grace,
        }
    }

    pub fn args<I, S>(mut self, args: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<OsString>,
    {
        self.args.extend(args.into_iter().map(Into::into));
        self
    }
}

pub type JobId = u64;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Status {
    Waiting,
    Running,
    Ended(Exit),
    /// Taken off the queue before it started.
    Withdrawn,
    /// It could not be started (the message says why).
    NotStarted(String),
}

impl Status {
    pub fn is_over(&self) -> bool {
        !matches!(self, Status::Waiting | Status::Running)
    }
}

/// A job as the queue holds it.
#[derive(Clone)]
pub struct JobView {
    pub id: JobId,
    pub slot: Slot,
    pub label: String,
    pub status: Status,
    /// Once started.
    pub worker: Option<Arc<Worker>>,
}

struct Waiting {
    id: JobId,
    spec: Spec,
}

struct Running {
    id: JobId,
    slot: Slot,
    label: String,
    worker: Arc<Worker>,
}

#[derive(Default)]
struct Inner {
    next_id: JobId,
    waiting: Vec<Waiting>,
    running: Vec<Running>,
    /// newest first
    ended: VecDeque<JobView>,
    held: [bool; 3],
    /// the resident `serve`, in the GPU slot, until it has ended
    server: Option<Arc<Server>>,
    /// something changed that may let a job end or start
    dirty: bool,
    closed: bool,
}

impl Inner {
    fn taken(&self, slot: Slot) -> bool {
        self.held[slot.index()]
            || self.running.iter().any(|r| r.slot == slot)
            || (slot == Slot::Gpu && self.server.is_some())
    }

    /// The label of what keeps the GPU slot from a new `serve`: a job running or waiting, or a hold.
    fn gpu_busy(&self) -> Option<String> {
        if let Some(r) = self.running.iter().find(|r| r.slot == Slot::Gpu) {
            return Some(r.label.clone());
        }
        if let Some(w) = self.waiting.iter().find(|w| w.spec.slot == Slot::Gpu) {
            return Some(w.spec.label.clone());
        }
        self.held[Slot::Gpu.index()].then(|| "ほかの作業".to_string())
    }

    fn end(&mut self, view: JobView) {
        self.ended.push_front(view);
        self.ended.truncate(ENDED_KEPT);
    }
}

struct Shared {
    inner: Mutex<Inner>,
    wake: Condvar,
    version: AtomicU64,
    on_change: Option<Arc<dyn Fn() + Send + Sync>>,
}

impl Shared {
    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap()
    }

    /// Something changed: wake the queue's thread, which tells whoever watches (outside the lock).
    fn changed(&self, inner: &mut Inner) {
        inner.dirty = true;
        self.wake.notify_all();
    }

    fn bump(&self) {
        self.version.fetch_add(1, Ordering::Release);
        if let Some(cb) = &self.on_change {
            cb();
        }
    }
}

pub struct Queue {
    shared: Arc<Shared>,
}

impl Default for Queue {
    fn default() -> Self {
        Self::new(None)
    }
}

impl Queue {
    /// `on_change` is called (on any thread, never with the queue locked by the caller) after every change.
    pub fn new(on_change: Option<Arc<dyn Fn() + Send + Sync>>) -> Self {
        let shared = Arc::new(Shared {
            inner: Mutex::new(Inner::default()),
            wake: Condvar::new(),
            version: AtomicU64::new(0),
            on_change,
        });
        let sh = shared.clone();
        std::thread::Builder::new()
            .name("worker-queue".into())
            .spawn(move || pump(&sh))
            .expect("spawn the queue's thread");
        Self { shared }
    }

    /// Queues a job; it starts as soon as its slot is free.
    pub fn push(&self, spec: Spec) -> JobId {
        let mut g = self.shared.lock();
        g.next_id += 1;
        let id = g.next_id;
        g.waiting.push(Waiting { id, spec });
        self.shared.changed(&mut g);
        id
    }

    /// Takes a waiting job off the queue, or asks a running one to stop. False: no such job, or it is over.
    pub fn cancel(&self, id: JobId) -> bool {
        let worker = {
            let mut g = self.shared.lock();
            if let Some(i) = g.waiting.iter().position(|w| w.id == id) {
                let w = g.waiting.remove(i);
                g.end(withdrawn(w));
                self.shared.changed(&mut g);
                return true;
            }
            match g.running.iter().find(|r| r.id == id) {
                Some(r) => r.worker.clone(),
                None => return false,
            }
        };
        // Outside the lock: the worker tells of the change on this thread, and that takes the lock.
        worker.cancel();
        true
    }

    /// Takes every waiting job off the queue and asks the running ones to stop.
    pub fn cancel_all(&self) {
        let workers: Vec<_> = {
            let mut g = self.shared.lock();
            let waiting = std::mem::take(&mut g.waiting);
            for w in waiting {
                g.end(withdrawn(w));
            }
            self.shared.changed(&mut g);
            g.running.iter().map(|r| r.worker.clone()).collect()
        };
        for w in workers {
            w.cancel();
        }
    }

    /// Moves a waiting job ahead of the one before it in the same slot. False: it is not waiting, or it is
    /// already the first of its slot.
    pub fn raise(&self, id: JobId) -> bool {
        let mut g = self.shared.lock();
        let Some(i) = g.waiting.iter().position(|w| w.id == id) else {
            return false;
        };
        let slot = g.waiting[i].spec.slot;
        let Some(j) = g.waiting[..i].iter().rposition(|w| w.spec.slot == slot) else {
            return false;
        };
        g.waiting.swap(i, j);
        self.shared.changed(&mut g);
        true
    }

    /// Takes `slot` for work done in this process, until the returned hold is dropped. `None` when a job
    /// runs or waits in the slot, or it is already held: the work is not to start now.
    pub fn hold(&self, slot: Slot) -> Option<Hold> {
        let mut g = self.shared.lock();
        if g.taken(slot) || g.waiting.iter().any(|w| w.spec.slot == slot) {
            return None;
        }
        g.held[slot.index()] = true;
        self.shared.changed(&mut g);
        Some(Hold {
            shared: self.shared.clone(),
            slot,
        })
    }

    /// The resident `serve`, started from `spec` (its slot is not looked at) if none runs. A GPU job
    /// running or waiting, or a hold of the GPU slot, keeps it from starting: [`ServeError::Busy`]. One
    /// that is being stopped for a waiting job counts as that job.
    pub fn server(&self, spec: &Spec) -> Result<Arc<Server>, ServeError> {
        let mut g = self.shared.lock();
        if let Some(label) = g.gpu_busy() {
            return Err(ServeError::Busy(label));
        }
        if let Some(s) = &g.server {
            if s.worker().exit().is_none() {
                if s.is_ending() {
                    return Err(ServeError::Ended("止めているところです".into()));
                }
                return Ok(s.clone());
            }
            // it ended and the queue's thread has not taken it out yet: start the next one now
            g.server = None;
        }
        let mut cmd = Command::new(&spec.program);
        cmd.args(&spec.args);
        let server = Server::start(cmd, options(spec, Arc::downgrade(&self.shared)))
            .map_err(|e| ServeError::NotStarted(e.to_string()))?;
        let server = Arc::new(server);
        g.server = Some(server.clone());
        self.shared.changed(&mut g);
        Ok(server)
    }

    /// The resident `serve`, if one runs (or is ending).
    pub fn running_server(&self) -> Option<Arc<Server>> {
        self.shared.lock().server.clone()
    }

    /// Whether a job runs in `slot` (for the GPU slot, also `serve`) or it is held.
    pub fn taken(&self, slot: Slot) -> bool {
        self.shared.lock().taken(slot)
    }

    /// The job running in `slot`.
    pub fn running_in(&self, slot: Slot) -> Option<JobView> {
        let g = self.shared.lock();
        g.running.iter().find(|r| r.slot == slot).map(running)
    }

    /// Every job: the running ones, the waiting ones in the order they will start, then the ended ones,
    /// newest first.
    pub fn jobs(&self) -> Vec<JobView> {
        let g = self.shared.lock();
        let mut out: Vec<JobView> = g.running.iter().map(running).collect();
        out.extend(g.waiting.iter().map(|w| JobView {
            id: w.id,
            slot: w.spec.slot,
            label: w.spec.label.clone(),
            status: Status::Waiting,
            worker: None,
        }));
        out.extend(g.ended.iter().cloned());
        out
    }

    /// Changes whenever the queue or one of its running jobs does.
    pub fn version(&self) -> u64 {
        self.shared.version.load(Ordering::Acquire)
    }
}

impl Drop for Queue {
    /// Ends the queue's thread and the running jobs; the waiting ones never start.
    fn drop(&mut self) {
        let (workers, server): (Vec<_>, _) = {
            let mut g = self.shared.lock();
            g.closed = true;
            self.shared.wake.notify_all();
            let workers = g.running.iter().map(|r| r.worker.clone()).collect();
            (workers, g.server.take())
        };
        for w in workers {
            w.kill();
        }
        if let Some(s) = server {
            s.worker().kill();
        }
    }
}

/// A slot taken by work done in this process; dropping it gives the slot back.
pub struct Hold {
    shared: Arc<Shared>,
    slot: Slot,
}

impl Hold {
    pub fn slot(&self) -> Slot {
        self.slot
    }
}

impl Drop for Hold {
    fn drop(&mut self) {
        let mut g = self.shared.lock();
        g.held[self.slot.index()] = false;
        self.shared.changed(&mut g);
    }
}

fn withdrawn(w: Waiting) -> JobView {
    JobView {
        id: w.id,
        slot: w.spec.slot,
        label: w.spec.label,
        status: Status::Withdrawn,
        worker: None,
    }
}

fn running(r: &Running) -> JobView {
    JobView {
        id: r.id,
        slot: r.slot,
        label: r.label.clone(),
        status: Status::Running,
        worker: Some(r.worker.clone()),
    }
}

/// The queue's thread: whenever something changed, moves ended jobs out and starts the next ones.
fn pump(shared: &Arc<Shared>) {
    let weak = Arc::downgrade(shared);
    loop {
        let mut g = shared.lock();
        g = shared
            .wake
            .wait_while(g, |i| !i.dirty && !i.closed)
            .unwrap();
        if g.closed {
            return;
        }
        g.dirty = false;
        let stop = advance(&mut g, &weak);
        drop(g);
        // Outside the lock: the worker tells of the change on this thread, and that takes the lock.
        if let Some(s) = stop {
            s.stop();
        }
        shared.bump();
    }
}

/// Moves ended jobs to the ended list and starts the first waiting job of each free slot. Returns the
/// `serve` to stop, when a GPU job waits for it.
fn advance(g: &mut Inner, weak: &Weak<Shared>) -> Option<Arc<Server>> {
    if g.server
        .as_ref()
        .is_some_and(|s| s.worker().exit().is_some())
    {
        g.server = None;
    }
    let stop = g
        .server
        .as_ref()
        .filter(|s| !s.is_ending() && g.waiting.iter().any(|w| w.spec.slot == Slot::Gpu))
        .cloned();
    let mut i = 0;
    while i < g.running.len() {
        match g.running[i].worker.exit() {
            Some(exit) => {
                let r = g.running.remove(i);
                g.end(JobView {
                    id: r.id,
                    slot: r.slot,
                    label: r.label,
                    status: Status::Ended(exit),
                    worker: Some(r.worker),
                });
            }
            None => i += 1,
        }
    }
    for slot in Slot::ALL {
        // A job that cannot start leaves the slot free for the next one.
        while !g.taken(slot) {
            let Some(i) = g.waiting.iter().position(|w| w.spec.slot == slot) else {
                break;
            };
            let w = g.waiting.remove(i);
            match start(&w.spec, weak.clone()) {
                Ok(worker) => g.running.push(Running {
                    id: w.id,
                    slot,
                    label: w.spec.label,
                    worker: Arc::new(worker),
                }),
                Err(e) => g.end(JobView {
                    id: w.id,
                    slot,
                    label: w.spec.label,
                    status: Status::NotStarted(e.to_string()),
                    worker: None,
                }),
            }
        }
    }
    stop
}

fn start(spec: &Spec, weak: Weak<Shared>) -> std::io::Result<Worker> {
    let mut cmd = Command::new(&spec.program);
    cmd.args(&spec.args);
    Worker::start(cmd, options(spec, weak))
}

/// `spec`'s options, with every change waking the queue's thread.
fn options(spec: &Spec, weak: Weak<Shared>) -> Options {
    let on_change: Arc<dyn Fn() + Send + Sync> = Arc::new(move || {
        if let Some(sh) = weak.upgrade() {
            let mut g = sh.lock();
            sh.changed(&mut g);
        }
    });
    Options {
        stderr_log: spec.stderr_log.clone(),
        cancel_grace: spec.cancel_grace,
        on_change: Some(on_change),
        on_reply: None,
    }
}

#[cfg(test)]
mod tests {
    use super::Slot;

    #[test]
    fn slots_follow_the_design() {
        assert_eq!(Slot::of("analyze"), Some(Slot::Gpu));
        assert_eq!(Slot::of("match-people"), Some(Slot::Gpu));
        assert_eq!(Slot::of("compare-models"), Some(Slot::Gpu));
        assert_eq!(Slot::of("scan"), Some(Slot::File));
        assert_eq!(Slot::of("thumbs"), Some(Slot::Cpu));
        assert_eq!(Slot::of("demo"), None);
    }
}
