//! The resident `pmm-worker serve` (design doc 4.5, M4 plan 4.10).
//!
//! A request is one line on its stdin, `{"id": 7, "method": "...", "params": {...}}`, and it answers each
//! with one `reply` line carrying the same id. [`Server::request`] sends one and blocks until its reply,
//! the end of the worker or the timeout, so it is called off the screen's thread. Requests may be sent
//! from several threads at once; each gets its own reply.
//!
//! [`Server::stop`] writes `{"t":"cancel"}`: `serve` answers the requests before it, then ends. If it has
//! not ended after [`Options::cancel_grace`] it is ended (it writes nothing, so that loses nothing).
//!
//! [`crate::Queue::server`] keeps one in the GPU slot; it is not started on its own in the app.

use std::collections::HashMap;
use std::io;
use std::process::Command;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{Map, Value, json};

use crate::{Options, Reply, Worker};

/// How often a waiting request looks whether the worker has ended.
const EXIT_POLL: Duration = Duration::from_millis(50);

/// Why a request got no answer. [`ServeError::message`] is for the screen.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ServeError {
    /// `serve` answered with an error (its message is Japanese, for the screen).
    Refused(String),
    /// The worker has ended, or is ending, before it answered: why.
    Ended(String),
    /// No answer in time; the worker still runs.
    Timeout,
    /// The GPU slot is taken by this job (its label), so no `serve` is started now.
    Busy(String),
    /// The worker could not be started.
    NotStarted(String),
}

impl ServeError {
    pub fn message(&self) -> String {
        match self {
            Self::Refused(m) => m.clone(),
            Self::Ended(why) => format!("検索のワーカーが終わりました（{why}）"),
            Self::Timeout => "検索のワーカーが時間内に答えませんでした".into(),
            Self::Busy(label) => {
                format!("「{label}」が GPU を使っています。終わってから検索してください")
            }
            Self::NotStarted(why) => format!("検索のワーカーを起動できません（{why}）"),
        }
    }
}

impl std::fmt::Display for ServeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message())
    }
}

type Answer = Result<Map<String, Value>, ServeError>;

/// Requests sent and not yet answered, by id.
type Pending = Arc<Mutex<HashMap<i64, mpsc::Sender<Answer>>>>;

pub struct Server {
    worker: Worker,
    pending: Pending,
    next_id: AtomicI64,
}

impl Server {
    /// Starts `cmd` (a `pmm-worker serve`). `opts.on_reply` is the server's own; any given is replaced.
    pub fn start(cmd: Command, mut opts: Options) -> io::Result<Self> {
        let pending: Pending = Arc::default();
        let p = pending.clone();
        opts.on_reply = Some(Arc::new(move |r: Reply| deliver(&p, r)));
        Ok(Self {
            worker: Worker::start(cmd, opts)?,
            pending,
            next_id: AtomicI64::new(0),
        })
    }

    /// Sends `method` with `params` and waits for its reply, at most `timeout`.
    pub fn request(&self, method: &str, params: Value, timeout: Duration) -> Answer {
        if let Some(why) = self.ending() {
            return Err(ServeError::Ended(why));
        }
        let id = self.next_id.fetch_add(1, Ordering::Relaxed) + 1;
        let (tx, rx) = mpsc::channel();
        self.pending.lock().unwrap().insert(id, tx);
        let line = json!({"id": id, "method": method, "params": params}).to_string();
        if self.worker.send(line.as_bytes()).is_err() {
            // gone: its end is on its way, and says why
            self.worker.wait(Some(Duration::from_secs(5)));
        }
        let end = Instant::now() + timeout;
        let answer = loop {
            let left = end.saturating_duration_since(Instant::now());
            match rx.recv_timeout(left.min(EXIT_POLL)) {
                Ok(answer) => break answer,
                Err(mpsc::RecvTimeoutError::Disconnected) => unreachable!("the sender is kept"),
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
            if self.worker.exit().is_some() {
                // the reply may have come just before the end
                break rx
                    .try_recv()
                    .unwrap_or_else(|_| Err(ServeError::Ended(self.why_ended())));
            }
            if left.is_zero() {
                break Err(ServeError::Timeout);
            }
        };
        self.pending.lock().unwrap().remove(&id);
        answer
    }

    /// Asks it to end after the requests already sent; it is ended if it takes longer than the grace time.
    /// Asking again does nothing.
    pub fn stop(&self) {
        self.worker.cancel();
    }

    /// Whether it has ended or was asked to.
    pub fn is_ending(&self) -> bool {
        self.ending().is_some()
    }

    pub fn worker(&self) -> &Worker {
        &self.worker
    }

    fn ending(&self) -> Option<String> {
        let s = self.worker.state();
        if s.exit.is_some() {
            Some(self.why_ended())
        } else if s.cancel_requested {
            Some("止めているところです".into())
        } else {
            None
        }
    }

    /// The worker's own error message if it wrote one, else how it ended.
    fn why_ended(&self) -> String {
        let s = self.worker.state();
        match (s.error, s.exit) {
            (Some(e), _) => e.message,
            (None, Some(exit)) => exit.outcome.label().into(),
            (None, None) => "まだ動いています".into(),
        }
    }
}

fn deliver(pending: &Pending, r: Reply) {
    // a reply without an id answers a line `serve` could not read, which this side never sends
    let Some(id) = r.id else { return };
    let Some(tx) = pending.lock().unwrap().remove(&id) else {
        return; // given up on (timeout)
    };
    let answer = match (r.result, r.error) {
        (Some(result), _) => Ok(result),
        (None, Some(e)) => Err(ServeError::Refused(e.message)),
        (None, None) => unreachable!("parse_line takes a reply only with result or error"),
    };
    let _ = tx.send(answer);
}
