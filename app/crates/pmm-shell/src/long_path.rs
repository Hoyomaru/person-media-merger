//! Turning 8.3 short names into long ones (M1 plan A4, M0 results 8 and 9).
//!
//! Past 260 characters Explorer hands over 8.3 short names, both on a drop and when its selection is
//! read. Every path that comes from Explorer goes through [`long_path`] before it is used.

use std::ffi::OsString;
use std::os::windows::ffi::{OsStrExt, OsStringExt};
use std::path::{Path, PathBuf};

use windows::Win32::Storage::FileSystem::{GetLongPathNameW, GetShortPathNameW};
use windows::core::PCWSTR;

const VERBATIM: &str = r"\\?\";

/// The long form of `p`. A path without `~` cannot hold a short name and is returned as it is, without
/// asking Windows. A path that cannot be resolved (gone, no permission) is also returned as it is; the
/// caller then finds it missing, as it would have anyway.
pub fn long_path(p: &Path) -> PathBuf {
    if !p.as_os_str().encode_wide().any(|c| c == u16::from(b'~')) {
        return p.to_path_buf();
    }
    convert(p, |src, buf| {
        // SAFETY: `src` is NUL-terminated and `buf` is a valid buffer of the length passed.
        unsafe { GetLongPathNameW(src, Some(buf)) }
    })
    .unwrap_or_else(|| p.to_path_buf())
}

/// The 8.3 short form of `p`, or `None` if it cannot be had. The same as `p` when the volume does not
/// make short names. Used by the tests, to make the paths Explorer would send.
pub fn short_path(p: &Path) -> Option<PathBuf> {
    convert(p, |src, buf| {
        // SAFETY: `src` is NUL-terminated and `buf` is a valid buffer of the length passed.
        unsafe { GetShortPathNameW(src, Some(buf)) }
    })
}

/// Calls a Get*PathNameW function on `p` with the `\\?\` prefix (so it works past MAX_PATH) and strips
/// the prefix from the answer again.
fn convert(p: &Path, call: impl Fn(PCWSTR, &mut [u16]) -> u32) -> Option<PathBuf> {
    let prefix: Vec<u16> = VERBATIM.encode_utf16().collect();
    let path: Vec<u16> = p.as_os_str().encode_wide().collect();
    let had_prefix = path.starts_with(&prefix);
    let src: Vec<u16> = if had_prefix {
        path.iter().copied().chain([0]).collect()
    } else {
        prefix.iter().chain(&path).copied().chain([0]).collect()
    };
    let mut buf = vec![0u16; 32768];
    let n = call(PCWSTR(src.as_ptr()), &mut buf) as usize;
    if n == 0 || n >= buf.len() {
        return None;
    }
    let out = &buf[..n];
    let out = if !had_prefix && out.starts_with(&prefix) {
        &out[prefix.len()..]
    } else {
        out
    };
    Some(PathBuf::from(OsString::from_wide(out)))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A folder of our own under the temp folder, removed when the test ends.
    struct TempDir(PathBuf);

    impl TempDir {
        fn new(tag: &str) -> Self {
            let dir =
                std::env::temp_dir().join(format!("pmm-long-path-{tag}-{}", std::process::id()));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn a_path_without_a_tilde_is_left_alone() {
        let p = Path::new(r"C:\どこにも無い\フォルダ\写真.jpg");
        assert_eq!(long_path(p), p);
    }

    #[test]
    fn a_missing_path_comes_back_unchanged() {
        let p = std::env::temp_dir()
            .join("pmm-not-there~1")
            .join("ABCDEF~1.JPG");
        assert_eq!(long_path(&p), p);
    }

    #[test]
    fn short_names_past_260_characters_turn_back_into_the_long_path() {
        let tmp = TempDir::new("deep");
        let segment = "とても長いフォルダの名前を何度も重ねて二百六十文字を超えるようにする";
        let mut dir = tmp.0.clone();
        let mut i = 0;
        while dir.as_os_str().encode_wide().count() < 280 {
            i += 1;
            dir.push(format!("{i}_{segment}"));
        }
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join("奥の写真 01.jpg");
        std::fs::write(&file, b"not a real photo").unwrap();
        assert!(file.as_os_str().encode_wide().count() > 260);

        let short = short_path(&file).expect("GetShortPathNameW");
        if short == file || !short.to_string_lossy().contains('~') {
            eprintln!(
                "skipped: the volume of {} makes no 8.3 short names (fsutil 8dot3name), so there is nothing to turn back",
                tmp.0.display()
            );
            return;
        }
        assert_eq!(long_path(&short), file);
        // A folder, too (Explorer also drops folders).
        let short_dir = short_path(&dir).unwrap();
        assert_eq!(long_path(&short_dir), dir);
    }
}
