//! T6: the foreground Explorer window's folder and selection, a port of
//! src/pmm/lookup/explorer.py (ShellExplorer.current / navigate) to the windows crate.
//!
//! Rules kept from the Python version:
//! - the foreground window must be an Explorer window (class CabinetWClass), else None
//! - among Shell.Application windows with that HWND (one per tab), take the tab whose
//!   LocationName starts the window title, else the first
//! - folder path and selected item paths; more than MAX_SELECTED selected -> no selection
//! - a folder path starting with "::" (This PC, Recycle Bin, ...) -> Some((None, []))
//! - drive-letter paths are turned into UNC paths with WNetGetConnectionW, cached UNC_TTL

use std::collections::HashMap;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::HWND;
use windows::Win32::NetworkManagement::WNet::WNetGetConnectionW;
use windows::Win32::System::Com::{
    CLSCTX_ALL, COINIT_APARTMENTTHREADED, CoCreateInstance, CoInitializeEx,
};
use windows::Win32::System::Variant::VARIANT;
use windows::Win32::UI::Shell::{
    Folder2, FolderItem, IShellFolderViewDual, IShellWindows, IWebBrowser2, ShellWindows,
};
use windows::Win32::UI::WindowsAndMessaging::{GetClassNameW, GetForegroundWindow, GetWindowTextW};
use windows::core::{BSTR, HSTRING, Interface, PWSTR};

pub const EXPLORER_CLASS: &str = "CabinetWClass";
pub const MAX_SELECTED: i32 = 500;
pub const UNC_TTL: Duration = Duration::from_secs(30);

/// (folder as UNC or None for a special place, selected paths); None = not an Explorer window.
pub type Current = Option<(Option<String>, Vec<String>)>;

pub struct ShellExplorer {
    windows: IShellWindows,
    unc: HashMap<String, (Option<String>, Instant)>,
    last: Option<IWebBrowser2>,
}

impl ShellExplorer {
    /// Must be called on the thread that will use it; initialises COM there as STA.
    pub fn new() -> windows::core::Result<Self> {
        unsafe {
            // S_FALSE (already initialised) is fine.
            let _ = CoInitializeEx(None, COINIT_APARTMENTTHREADED);
            let windows: IShellWindows = CoCreateInstance(&ShellWindows, None, CLSCTX_ALL)?;
            Ok(Self { windows, unc: HashMap::new(), last: None })
        }
    }

    fn front(&self) -> Option<IWebBrowser2> {
        unsafe {
            let fg = GetForegroundWindow();
            if fg.is_invalid() || window_class(fg) != EXPLORER_CLASS {
                return None;
            }
            let title = window_text(fg);
            let count = self.windows.Count().ok()?;
            let mut tabs = Vec::new();
            for i in 0..count {
                let Ok(disp) = self.windows.Item(&VARIANT::from(i)) else { continue };
                let Ok(wb) = disp.cast::<IWebBrowser2>() else { continue };
                // HWND fails for an Internet Explorer leftover or a closing window.
                if wb.HWND().map(|h| h.0).unwrap_or(0) == fg.0 as isize {
                    tabs.push(wb);
                }
            }
            if tabs.is_empty() {
                return None;
            }
            let named = tabs.iter().position(|w| {
                w.LocationName().map(|n| title.starts_with(&n.to_string())).unwrap_or(false)
            });
            Some(tabs.swap_remove(named.unwrap_or(0)))
        }
    }

    pub fn current(&mut self) -> Current {
        let w = self.front()?;
        self.last = Some(w.clone());
        let (folder, selected) = match read_view(&w) {
            Ok(v) => v,
            // A window closing or changing while it is read.
            Err(_) => return None,
        };
        if folder.is_empty() || folder.starts_with("::") {
            return Some((None, Vec::new()));
        }
        let folder = self.unc_of(&folder);
        let selected = selected
            .into_iter()
            .filter(|s| !s.is_empty() && !s.starts_with("::"))
            .map(|s| self.unc_of(&s))
            .collect();
        Some((Some(folder), selected))
    }

    /// Open `path` in the Explorer window read last.
    pub fn navigate(&self, path: &str) -> Result<(), String> {
        let Some(w) = &self.last else { return Err("no window read yet".into()) };
        let url = VARIANT::from(BSTR::from(path));
        // The optional arguments must be empty VARIANTs, not null pointers.
        let empty = VARIANT::default();
        unsafe {
            w.Navigate2(&url, Some(&empty), Some(&empty), Some(&empty), Some(&empty))
                .map_err(|e| e.to_string())
        }
    }

    /// A path on a mapped drive letter as its UNC path; any other path as it is.
    pub fn unc_of(&mut self, path: &str) -> String {
        let b = path.as_bytes();
        if b.len() >= 2 && b[1] == b':' && b[0].is_ascii_alphabetic() {
            let drive = path[..2].to_ascii_uppercase();
            let now = Instant::now();
            let fresh = matches!(self.unc.get(&drive), Some((_, at)) if now.duration_since(*at) <= UNC_TTL);
            if !fresh {
                self.unc.insert(drive.clone(), (ask_unc(&drive), now));
            }
            if let Some((Some(unc), _)) = self.unc.get(&drive) {
                return format!("{unc}{}", &path[2..]);
            }
        }
        path.to_string()
    }
}

fn read_view(w: &IWebBrowser2) -> windows::core::Result<(String, Vec<String>)> {
    unsafe {
        let view: IShellFolderViewDual = w.Document()?.cast()?;
        // Folder.Self lives on Folder2 (what pywin32 reaches through IDispatch).
        let folder = item_path(&view.Folder()?.cast::<Folder2>()?.Self_()?)?;
        let items = view.SelectedItems()?;
        let n = items.Count()?;
        let mut selected = Vec::new();
        if n <= MAX_SELECTED {
            for i in 0..n {
                selected.push(item_path(&items.Item(&VARIANT::from(i))?)?);
            }
        }
        Ok((folder, selected))
    }
}

fn item_path(item: &FolderItem) -> windows::core::Result<String> {
    unsafe { Ok(item.Path()?.to_string()) }
}

/// The UNC path a drive letter (Z:) is mapped to, or None for a local drive.
fn ask_unc(drive: &str) -> Option<String> {
    let mut buf = vec![0u16; 1024];
    let mut len = buf.len() as u32;
    let r = unsafe { WNetGetConnectionW(&HSTRING::from(drive), Some(PWSTR(buf.as_mut_ptr())), &mut len) };
    if r.0 != 0 {
        return None;
    }
    let end = buf.iter().position(|c| *c == 0).unwrap_or(buf.len());
    Some(String::from_utf16_lossy(&buf[..end]).trim_end_matches('\\').to_string())
}

fn window_class(h: HWND) -> String {
    let mut buf = [0u16; 256];
    let n = unsafe { GetClassNameW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

fn window_text(h: HWND) -> String {
    let mut buf = vec![0u16; 1024];
    let n = unsafe { GetWindowTextW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

pub fn to_json(c: &Current) -> serde_json::Value {
    match c {
        None => serde_json::Value::Null,
        Some((folder, selected)) => serde_json::json!({"folder": folder, "selected": selected}),
    }
}

/// `--explorer-serve`: one reading per stdin line, for scripts/t6_compare.py.
///   "read"        -> {"current": ..., "us": microseconds}
///   "nav <path>"  -> {"navigated": bool, "error"?: text}
pub fn serve() {
    use std::io::{BufRead, Write};
    let mut ex = match ShellExplorer::new() {
        Ok(e) => e,
        Err(e) => {
            println!("{}", serde_json::json!({"error": e.to_string()}));
            return;
        }
    };
    let stdin = std::io::stdin();
    let mut out = std::io::stdout().lock();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let line = line.trim_end();
        let reply = if line == "read" {
            let started = Instant::now();
            let c = ex.current();
            let us = started.elapsed().as_micros() as u64;
            serde_json::json!({"current": to_json(&c), "us": us})
        } else if let Some(path) = line.strip_prefix("nav ") {
            match ex.navigate(path) {
                Ok(()) => serde_json::json!({"navigated": true}),
                Err(e) => serde_json::json!({"navigated": false, "error": e}),
            }
        } else if line == "quit" {
            break;
        } else {
            serde_json::json!({"error": format!("unknown command: {line}")})
        };
        let _ = writeln!(out, "{reply}");
        let _ = out.flush();
    }
}

/// Background STA thread polling every 0.5 s, as the app will do. The latest reading
/// and its timing go into `shared` for the status line.
pub fn start_poller(shared: std::sync::Arc<std::sync::Mutex<String>>) {
    std::thread::Builder::new()
        .name("explorer-poll".into())
        .spawn(move || {
            let mut ex = match ShellExplorer::new() {
                Ok(e) => e,
                Err(e) => {
                    *shared.lock().unwrap() = format!("エクスプローラー: 読めません（{e}）");
                    return;
                }
            };
            let mut times = crate::stats::FrameStats::default();
            loop {
                let started = Instant::now();
                let c = ex.current();
                let ms = started.elapsed().as_secs_f64() * 1000.0;
                times.push(ms);
                let s = times.summary();
                let what = match &c {
                    None => "前面はエクスプローラーではない".to_string(),
                    Some((None, _)) => "特殊な場所（フォルダ無し）".to_string(),
                    Some((Some(f), sel)) => format!("{f}（選択 {} 件）", sel.len()),
                };
                *shared.lock().unwrap() = format!(
                    "エクスプローラー: {what} / 今回 {ms:.1}ms・中央値 {:.1}ms・95% 点 {:.1}ms・最大 {:.1}ms（{} 回）",
                    s.median_ms, s.p95_ms, s.max_ms, s.frames
                );
                std::thread::sleep(Duration::from_millis(500));
            }
        })
        .expect("spawn explorer poller");
}
