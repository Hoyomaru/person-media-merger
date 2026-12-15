//! What the check window received from a drop (`t5-drop.ps1`, M1 plan A7). Only metadata is read
//! (exists, folder or file), never file contents, and paths outside the fake folders are counted but
//! not written down.

use std::collections::HashSet;
use std::os::windows::ffi::OsStrExt;
use std::path::PathBuf;

use pmm_shell::long_path;

use crate::fake_data;

#[derive(serde::Serialize, Default)]
pub struct DropReport {
    pub count: usize,
    pub dirs: usize,
    pub files: usize,
    pub exists: usize,
    pub in_manifest: usize,
    pub outside_fixture: usize,
    pub over_260: usize,
    pub non_ascii: usize,
    pub max_utf16_len: usize,
    /// Paths that came as 8.3 short names and were turned into long ones.
    pub short_names: usize,
    pub elevated: bool,
    pub paths: Vec<String>,
}

impl DropReport {
    pub fn summary(&self) -> String {
        format!(
            "ドロップ {} 件（フォルダ {}・ファイル {}）/ 実在 {} / 作り物の一覧と一致 {} / 作り物の外 {} / 260 文字超 {} / 最長 {} / 短い名前を直した {} / 管理者 {}",
            self.count,
            self.dirs,
            self.files,
            self.exists,
            self.in_manifest,
            self.outside_fixture,
            self.over_260,
            self.max_utf16_len,
            self.short_names,
            if self.elevated { "はい" } else { "いいえ" },
        )
    }
}

pub fn check(paths: &[PathBuf]) -> DropReport {
    let known: HashSet<String> = std::fs::read_to_string(fake_data::manifest_path())
        .map(|t| t.lines().map(str::to_string).collect())
        .unwrap_or_default();
    let root = fake_data::explorer_dir();
    let mut r = DropReport {
        count: paths.len(),
        elevated: is_elevated(),
        ..Default::default()
    };
    for p in paths {
        // Explorer hands over 8.3 short names past 260 characters.
        let long = long_path(p);
        if long != *p {
            r.short_names += 1;
        }
        let s = long.display().to_string();
        let len = long.as_os_str().encode_wide().count();
        r.max_utf16_len = r.max_utf16_len.max(len);
        if len > 260 {
            r.over_260 += 1;
        }
        if !s.is_ascii() {
            r.non_ascii += 1;
        }
        if let Ok(m) = std::fs::metadata(&long) {
            r.exists += 1;
            if m.is_dir() {
                r.dirs += 1;
            } else {
                r.files += 1;
            }
        }
        if long.starts_with(&root) {
            if known.contains(&s) {
                r.in_manifest += 1;
            }
            r.paths.push(s);
        } else {
            r.outside_fixture += 1;
        }
    }
    r
}

/// Whether this process runs as administrator (a drop from a normal Explorer is refused then).
fn is_elevated() -> bool {
    use windows::Win32::Foundation::{CloseHandle, HANDLE};
    use windows::Win32::Security::{
        GetTokenInformation, TOKEN_ELEVATION, TOKEN_QUERY, TokenElevation,
    };
    use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
    let mut token = HANDLE::default();
    // SAFETY: the token handle is ours and closed below; GetTokenInformation writes at most `len`
    // bytes into `elevation`.
    unsafe {
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token).is_err() {
            return false;
        }
        let mut elevation = TOKEN_ELEVATION::default();
        let mut len = 0u32;
        let ok = GetTokenInformation(
            token,
            TokenElevation,
            Some(&mut elevation as *mut _ as *mut _),
            size_of::<TOKEN_ELEVATION>() as u32,
            &mut len,
        )
        .is_ok();
        let _ = CloseHandle(token);
        ok && elevation.TokenIsElevated != 0
    }
}
