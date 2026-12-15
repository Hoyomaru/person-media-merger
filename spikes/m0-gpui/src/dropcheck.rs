//! T5: fake folders for Explorer tests and checking paths dropped onto the grid.
//!
//! %TEMP%\pmm-m0\explorer\ holds Japanese names, spaces, emoji, a combining dakuten,
//! a supplementary-plane kanji, a path longer than 260 characters and a folder with
//! 1,000 files. manifest.txt lists every path that was created (UTF-8, one per line),
//! so a drop can be checked character by character. Nothing is ever overwritten.

use std::collections::HashSet;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use crate::data;

pub fn explorer_dir() -> PathBuf {
    data::root_dir().join("explorer")
}

fn manifest_path() -> PathBuf {
    explorer_dir().join("manifest.txt")
}

/// Write `bytes` to `path` only if nothing is there yet.
fn create_new(path: &Path, bytes: &[u8]) -> io::Result<()> {
    match fs::OpenOptions::new().write(true).create_new(true).open(path) {
        Ok(mut f) => io::Write::write_all(&mut f, bytes),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        Err(e) => Err(e),
    }
}

/// Folders (relative to explorer_dir) and how many files each gets.
fn layout() -> Vec<(PathBuf, Vec<String>)> {
    let mut v: Vec<(PathBuf, Vec<String>)> = vec![
        (
            "日本語のフォルダ".into(),
            (1..=10).map(|i| format!("写真 {i:03}.jpg")).collect(),
        ),
        (
            "空白 入り の 名前".into(),
            vec!["動画 a b.mp4".into(), " 先頭に空白.jpg".into()],
        ),
        (
            "絵文字😀と濁点か\u{3099}".into(),
            vec!["顔 😀.jpg".into(), "家族👨\u{200D}👩\u{200D}👧.jpg".into()],
        ),
        ("サロゲート\u{20BB7}野家".into(), vec!["\u{20BB7}.jpg".into()]),
        ("全角　ＡＢＣ（１）".into(), vec!["ｶﾀｶﾅ半角.jpg".into()]),
        (
            "千件".into(),
            (1..=1000).map(|i| format!("{i:04}.jpg")).collect(),
        ),
    ];
    // Nested folders until the full path of the file inside passes 260 characters.
    let mut long = PathBuf::from("長いパス");
    let segment = "とても長いフォルダの名前を何度も重ねて二百六十文字を超えるようにする";
    let base_len = explorer_dir().as_os_str().encode_wide_len();
    let mut i = 0;
    while base_len + long.as_os_str().encode_wide_len() < 300 {
        i += 1;
        long = long.join(format!("{i}_{segment}"));
    }
    v.push((long, vec!["奥の写真 01.jpg".into(), "奥の写真 02.jpg".into()]));
    v
}

trait WideLen {
    fn encode_wide_len(&self) -> usize;
}

impl WideLen for std::ffi::OsStr {
    fn encode_wide_len(&self) -> usize {
        use std::os::windows::ffi::OsStrExt;
        self.encode_wide().count()
    }
}

pub fn ensure_fixture() -> io::Result<PathBuf> {
    let root = explorer_dir();
    if manifest_path().exists() {
        return Ok(root);
    }
    fs::create_dir_all(&root)?;
    let jpg = fs::read(data::thumb_path(1))?;
    let mut manifest = Vec::new();
    for (dir, files) in layout() {
        let full = root.join(&dir);
        fs::create_dir_all(&full)?;
        // Every folder on the way is a valid drop target too.
        let mut p = root.clone();
        for c in dir.components() {
            p.push(c);
            manifest.push(p.clone());
        }
        for f in files {
            let path = full.join(&f);
            create_new(&path, &jpg)?;
            manifest.push(path);
        }
    }
    manifest.sort();
    manifest.dedup();
    let text: String = manifest
        .iter()
        .map(|p| format!("{}\n", p.display()))
        .collect();
    create_new(&manifest_path(), text.as_bytes())?;
    eprintln!("[fixture] {} paths under {}", manifest.len(), root.display());
    Ok(root)
}

fn manifest() -> HashSet<String> {
    fs::read_to_string(manifest_path())
        .map(|t| t.lines().map(str::to_string).collect())
        .unwrap_or_default()
}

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
    /// Paths that came as 8.3 short names and were turned into long names.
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

/// Check dropped paths. Only metadata is read (exists / is_dir), never file contents,
/// and paths outside the fixture are counted but not recorded.
pub fn check(paths: &[PathBuf]) -> DropReport {
    let known = manifest();
    let root = explorer_dir();
    let mut r = DropReport {
        count: paths.len(),
        elevated: is_elevated(),
        ..Default::default()
    };
    for p in paths {
        // Explorer hands over 8.3 short names for paths past MAX_PATH.
        let long = long_path(p);
        if long != *p {
            r.short_names += 1;
        }
        let p = &long;
        let s = p.display().to_string();
        let len = p.as_os_str().encode_wide_len();
        r.max_utf16_len = r.max_utf16_len.max(len);
        if len > 260 {
            r.over_260 += 1;
        }
        if !s.is_ascii() {
            r.non_ascii += 1;
        }
        if let Ok(m) = fs::metadata(p) {
            r.exists += 1;
            if m.is_dir() {
                r.dirs += 1;
            } else {
                r.files += 1;
            }
        }
        if p.starts_with(&root) {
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

/// The long form of a path that may contain 8.3 short names; the path itself if it
/// has none or cannot be resolved. The \\?\ prefix lets this work past MAX_PATH.
pub fn long_path(p: &Path) -> PathBuf {
    use std::os::windows::ffi::{OsStrExt, OsStringExt};
    use windows::Win32::Storage::FileSystem::GetLongPathNameW;
    use windows::core::PCWSTR;
    let s = p.as_os_str();
    if !s.encode_wide().any(|c| c == u16::from(b'~')) {
        return p.to_path_buf();
    }
    let prefixed: Vec<u16> = r"\\?\".encode_utf16().chain(s.encode_wide()).chain([0]).collect();
    let mut buf = vec![0u16; 32768];
    let n = unsafe { GetLongPathNameW(PCWSTR(prefixed.as_ptr()), Some(&mut buf)) } as usize;
    if n == 0 || n > buf.len() {
        return p.to_path_buf();
    }
    let out = std::ffi::OsString::from_wide(&buf[..n]);
    let out = out.to_string_lossy();
    PathBuf::from(out.strip_prefix(r"\\?\").unwrap_or(&out).to_string())
}

pub fn is_elevated() -> bool {
    use windows::Win32::Foundation::{CloseHandle, HANDLE};
    use windows::Win32::Security::{GetTokenInformation, TOKEN_ELEVATION, TOKEN_QUERY, TokenElevation};
    use windows::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
    unsafe {
        let mut token = HANDLE::default();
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
