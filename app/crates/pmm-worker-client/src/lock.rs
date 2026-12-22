//! The worker's file lock (`data_dir\\worker-fs.lock`, the worker's `locks.py`), taken by the app too while it moves
//! files: [`crate::Queue`] keeps a move and a scan apart only within one app, and this also keeps off a scan started
//! elsewhere (the nightly `--run-all`, a command line) and a second app (design doc 5.3).

use std::fs::{File, OpenOptions, TryLockError};
use std::io;
use std::path::Path;

/// `locks.LOCK_FILES["fs"]` of the worker.
pub const FILE_LOCK: &str = "worker-fs.lock";

/// Held until dropped, or until this process ends, however it ends. The lock file itself stays.
#[derive(Debug)]
pub struct FileLock(File);

impl FileLock {
    /// Takes the lock at once. `None`: another process has it (or another [`FileLock`] of this one).
    pub fn take(data_dir: &Path) -> io::Result<Option<FileLock>> {
        let f = OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .open(data_dir.join(FILE_LOCK))?;
        // the whole file, so the first byte, which the worker locks, is in it
        match f.try_lock() {
            Ok(()) => Ok(Some(FileLock(f))),
            Err(TryLockError::WouldBlock) => Ok(None),
            Err(TryLockError::Error(e)) => Err(e),
        }
    }
}

impl Drop for FileLock {
    fn drop(&mut self) {
        // closing the file would do it too, but Windows does not say how soon
        let _ = self.0.unlock();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_at_a_time_and_free_again() {
        let dir = std::env::temp_dir().join(format!("pmm-file-lock-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let held = FileLock::take(&dir).unwrap();
        assert!(held.is_some());
        assert!(FileLock::take(&dir).unwrap().is_none());
        drop(held);
        assert!(FileLock::take(&dir).unwrap().is_some());
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(FileLock::take(&dir).is_err(), "no such folder");
    }
}
