//! The only call that moves anything: `MoveFileExW(src, dst, 0)` (design doc 6.5). Flags are exactly 0: no
//! `MOVEFILE_REPLACE_EXISTING` (never overwrite) and no `MOVEFILE_COPY_ALLOWED` (never copy and delete across
//! datasets). Folders are made and removed with `std::fs::create_dir` / `remove_dir` (`CreateDirectoryW` /
//! `RemoveDirectoryW`, which fails while anything is inside); std adds the `\\?\` prefix to long paths itself.

use std::fmt;
use std::io;
use std::path::Path;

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

/// Whether something (a file or a folder) is at `path`: `None` when the disk does not answer.
pub fn exists(path: &str) -> Option<bool> {
    match std::fs::symlink_metadata(Path::new(path)) {
        Ok(_) => Some(true),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Some(false),
        Err(_) => None,
    }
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
        Err(e) if e.kind() == io::ErrorKind::NotFound => Some(false),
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
