//! The only call that moves anything: `MoveFileExW(src, dst, 0)` (design doc 6.5). Flags are exactly 0: no
//! `MOVEFILE_REPLACE_EXISTING` (never overwrite) and no `MOVEFILE_COPY_ALLOWED` (never copy and delete across
//! datasets). Folders are made and removed with `std::fs::create_dir` / `remove_dir` (`CreateDirectoryW` /
//! `RemoveDirectoryW`, which fails while anything is inside); std adds the `\\?\` prefix to long paths itself.

use std::fmt;
use std::io;
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

use windows::Win32::Storage::FileSystem::{MOVE_FILE_FLAGS, MoveFileExW};
use windows::core::HSTRING;

use pmm_core::paths::normpath;

const ERROR_FILE_NOT_FOUND: u32 = 2;
const ERROR_PATH_NOT_FOUND: u32 = 3;
const ERROR_NOT_SAME_DEVICE: u32 = 17;
const ERROR_FILE_EXISTS: u32 = 80;
const ERROR_ALREADY_EXISTS: u32 = 183;

/// Paths this long (in UTF-16 units) or longer get the `\\?\` prefix, as the old pmm's `winmove` does.
const LONG_PATH: usize = 260;

/// Why a move did not happen.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MoveError {
    /// something is already at the destination (nothing was overwritten)
    Exists,
    /// the source, or the destination's folder, is not there
    NotFound,
    /// another dataset or drive: a rename cannot do it, and copying is never used
    CrossDevice,
    /// any other Windows error code
    Other(u32),
}

impl MoveError {
    /// The Windows error code; none for [`MoveError::NotFound`], which is two of them.
    pub(crate) fn code(self) -> Option<u32> {
        match self {
            MoveError::Exists => Some(ERROR_ALREADY_EXISTS),
            MoveError::NotFound => None,
            MoveError::CrossDevice => Some(ERROR_NOT_SAME_DEVICE),
            MoveError::Other(code) => Some(code),
        }
    }
}

impl fmt::Display for MoveError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            MoveError::Exists => f.write_str("行き先に同じ名前があります"),
            MoveError::NotFound => f.write_str("元か、行き先のフォルダがありません"),
            MoveError::CrossDevice => f.write_str("別のデータセット（ドライブ）へは動かせません"),
            MoveError::Other(code) => write!(f, "{} (Windows {code})", os_message(*code)),
        }
    }
}

/// Windows' own message for an error code (in the system's language).
pub(crate) fn os_message(code: u32) -> String {
    io::Error::from_raw_os_error(code as i32).to_string()
}

/// The path as given, or with `\\?\` (`\\?\UNC\` for a share) when it is long. A prefixed path is not
/// normalized by Windows, so it is normalized here first.
pub fn extended(path: &str) -> String {
    if path.starts_with("\\\\?\\") || path.starts_with("\\\\.\\") {
        return path.to_owned();
    }
    let full = normpath(path);
    if full.encode_utf16().count() < LONG_PATH {
        return path.to_owned();
    }
    if let Some(share) = full.strip_prefix("\\\\") {
        return format!("\\\\?\\UNC\\{share}");
    }
    let b = full.as_bytes();
    if b.len() >= 3 && b[1] == b':' && b[2] == b'\\' {
        return format!("\\\\?\\{full}");
    }
    path.to_owned()
}

/// Move (or rename) `src` to `dst`, a file or a folder, never replacing anything at `dst`.
pub fn move_no_replace(src: &str, dst: &str) -> Result<(), MoveError> {
    let (s, d) = (HSTRING::from(extended(src)), HSTRING::from(extended(dst)));
    // SAFETY: both strings are valid, NUL-terminated wide strings that outlive the call.
    match unsafe { MoveFileExW(&s, &d, MOVE_FILE_FLAGS(0)) } {
        Ok(()) => Ok(()),
        Err(e) => {
            let hr = e.code().0 as u32;
            // HRESULT_FROM_WIN32: 0x8007xxxx carries the Windows error code in its low 16 bits
            let code = if hr & 0xFFFF_0000 == 0x8007_0000 {
                hr & 0xFFFF
            } else {
                hr
            };
            Err(match code {
                ERROR_FILE_EXISTS | ERROR_ALREADY_EXISTS => MoveError::Exists,
                ERROR_FILE_NOT_FOUND | ERROR_PATH_NOT_FOUND => MoveError::NotFound,
                ERROR_NOT_SAME_DEVICE => MoveError::CrossDevice,
                c => MoveError::Other(c),
            })
        }
    }
}

/// [`move_no_replace`] of a whole folder. Windows refuses it (5, 32) while any program has something in the folder
/// open, which a virus scanner or an indexer does for a moment: tried again for about a second.
pub(crate) fn move_dir_no_replace(src: &str, dst: &str) -> Result<(), MoveError> {
    for _ in 0..10 {
        match move_no_replace(src, dst) {
            Err(MoveError::Other(5 | 32)) => std::thread::sleep(Duration::from_millis(100)),
            r => return r,
        }
    }
    move_no_replace(src, dst)
}

/// Whether something (a file or a folder) is at `path`: `None` when the disk does not answer.
pub fn exists(path: &str) -> Option<bool> {
    match std::fs::symlink_metadata(Path::new(path)) {
        Ok(_) => Some(true),
        Err(e) if not_there(path, &e) => Some(false),
        Err(_) => None,
    }
}

/// Whether the error `e` of looking at `path` says that nothing is there. `ErrorKind::NotFound` alone does not: std
/// gives it for a server or a share that cannot be reached too (53, 67), and a drive that is not connected is a
/// "path not found" (3).
pub(crate) fn not_there(path: &str, e: &io::Error) -> bool {
    match e.raw_os_error().map(|c| c as u32) {
        Some(ERROR_FILE_NOT_FOUND) => true,
        Some(ERROR_PATH_NOT_FOUND) => {
            volume(path).is_none_or(|v| std::fs::symlink_metadata(v).is_ok())
        }
        _ => false,
    }
}

/// The drive or the share `path` is on (`C:\`, `\\nas\share\`).
pub(crate) fn volume(path: &str) -> Option<PathBuf> {
    match Path::new(path).components().next()? {
        c @ Component::Prefix(_) => Some([c, Component::RootDir].iter().collect()),
        _ => None,
    }
}

/// Whether a call that failed with `code` surely changed nothing. Other errors (a lost connection: 59, 64, 121 and
/// more) may come after the server has done it.
pub(crate) fn changed_nothing(code: u32) -> bool {
    // access denied, sharing and lock violations, already there, bad parameter or name, disk full, not empty,
    // too long, not a folder
    matches!(
        code,
        5 | 17 | 32 | 33 | 80 | 87 | 112 | 123 | 145 | 183 | 206 | 267
    )
}

/// Whether something at `path` has its name spelled exactly so (case too): `None` when the disk does not answer.
pub(crate) fn spelled(path: &str) -> Option<bool> {
    let path = Path::new(path);
    match std::fs::read_dir(path.parent()?) {
        Ok(entries) => {
            for e in entries {
                if Some(e.ok()?.file_name().as_os_str()) == path.file_name() {
                    return Some(true);
                }
            }
            Some(false)
        }
        Err(e) if not_there(&path.parent()?.to_string_lossy(), &e) => Some(false),
        Err(_) => None,
    }
}

/// The text recorded for an I/O error.
pub(crate) fn io_message(e: &io::Error) -> String {
    match e.raw_os_error() {
        Some(code) => format!("{} (Windows {code})", os_message(code as u32)),
        None => e.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_paths_stay() {
        assert_eq!(extended(r"C:\a\b.jpg"), r"C:\a\b.jpg");
        assert_eq!(extended(r"\\?\C:\a"), r"\\?\C:\a");
    }

    #[test]
    fn a_folder_in_use_for_a_moment_is_moved() {
        use std::os::windows::fs::OpenOptionsExt;
        let dir = std::env::temp_dir().join(format!("pmm-fs-in-use-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("a")).unwrap();
        std::fs::write(dir.join("a").join("x.jpg"), "x").unwrap();
        let at = |n: &str| dir.join(n).to_string_lossy().into_owned();
        // open for reading only, as a scanner holds it
        let held = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(1)
            .open(dir.join("a").join("x.jpg"))
            .unwrap();
        assert!(matches!(
            move_no_replace(&at("a"), &at("b")),
            Err(MoveError::Other(5 | 32))
        ));
        let t = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(250));
            drop(held);
        });
        assert_eq!(move_dir_no_replace(&at("a"), &at("b")), Ok(()));
        t.join().unwrap();
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_disk_that_cannot_be_reached_is_not_an_empty_place() {
        let here = std::env::temp_dir();
        let missing = here.join("pmm-no-such-folder").join("x.jpg");
        assert_eq!(exists(&here.to_string_lossy()), Some(true));
        assert_eq!(exists(&missing.to_string_lossy()), Some(false));
        assert_eq!(spelled(&missing.to_string_lossy()), Some(false));
        let share = r"\\127.0.0.1\pmm-no-such-share\a\x.jpg";
        assert_eq!(exists(share), None);
        assert_eq!(spelled(share), None);
        // a drive that is not connected
        if let Some(d) = ('D'..='Z').find(|d| !Path::new(&format!("{d}:\\")).exists()) {
            assert_eq!(exists(&format!("{d}:\\a\\x.jpg")), None);
        }
    }

    #[test]
    fn long_paths_get_the_prefix() {
        let long = format!(r"C:\{}\x.jpg", "a".repeat(300));
        assert_eq!(extended(&long), format!(r"\\?\{long}"));
        let share = format!(r"\\nas\share\{}", "b".repeat(300));
        assert_eq!(
            extended(&share),
            format!(r"\\?\UNC\nas\share\{}", "b".repeat(300))
        );
        // normalized first: a prefixed path is taken as it is
        let dotted = format!(r"C:/{}/./x.jpg", "c".repeat(300));
        assert_eq!(
            extended(&dotted),
            format!(r"\\?\C:\{}\x.jpg", "c".repeat(300))
        );
    }
}
