//! Reads the foreground Explorer window every half second on a thread of its own (design doc 6.3: the watch
//! window). COM wants the reader to stay on one thread, so the thread owns the `ShellExplorer`, and asking
//! Explorer to open a folder goes to it as well.
//!
//! While another window is in front (the watch window itself, when the owner clicks it), the last reading of
//! Explorer is kept: the window keeps showing the folder it was looking at.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pmm_shell::{Reading, ShellExplorer};

/// How often Explorer is read.
pub const EVERY: Duration = Duration::from_millis(500);

#[derive(Default)]
struct Latest {
    reading: Mutex<Option<Reading>>,
    version: AtomicU64,
    error: Mutex<Option<String>>,
}

pub struct ExplorerFeed {
    latest: Arc<Latest>,
    navigate: Sender<String>,
}

impl ExplorerFeed {
    /// Starts the reading thread. It ends when the feed is dropped.
    pub fn start() -> ExplorerFeed {
        let latest = Arc::new(Latest::default());
        let (tx, rx) = mpsc::channel::<String>();
        let shared = latest.clone();
        let spawned = std::thread::Builder::new()
            .name("explorer-feed".into())
            .spawn(move || {
                let mut ex = match ShellExplorer::new() {
                    Ok(e) => e,
                    Err(e) => {
                        *shared.error.lock().unwrap() =
                            Some(format!("エクスプローラーを読めません: {e}"));
                        shared.version.fetch_add(1, Ordering::Release);
                        return;
                    }
                };
                loop {
                    match rx.recv_timeout(EVERY) {
                        Ok(path) => {
                            let r = ex.navigate(&path);
                            *shared.error.lock().unwrap() = r
                                .err()
                                .map(|e| format!("エクスプローラーで開けません: {e}"));
                        }
                        Err(RecvTimeoutError::Timeout) => {}
                        Err(RecvTimeoutError::Disconnected) => return,
                    }
                    if let Some(r) = ex.current() {
                        let mut last = shared.reading.lock().unwrap();
                        if last.as_ref() != Some(&r) {
                            *last = Some(r);
                            shared.version.fetch_add(1, Ordering::Release);
                        }
                    }
                }
            });
        if let Err(e) = spawned {
            *latest.error.lock().unwrap() = Some(format!("エクスプローラーを読めません: {e}"));
        }
        ExplorerFeed {
            latest,
            navigate: tx,
        }
    }

    /// Changes whenever the reading (or the error) does.
    pub fn version(&self) -> u64 {
        self.latest.version.load(Ordering::Acquire)
    }

    pub fn reading(&self) -> Option<Reading> {
        self.latest.reading.lock().unwrap().clone()
    }

    pub fn error(&self) -> Option<String> {
        self.latest.error.lock().unwrap().clone()
    }

    /// Opens `path` in the Explorer window read last.
    pub fn navigate(&self, path: &str) {
        let _ = self.navigate.send(path.to_owned());
    }
}
