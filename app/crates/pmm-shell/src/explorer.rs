//! The foreground Explorer window's folder and selection, and opening a folder in it (M1 plan 1.12).
//!
//! A port of the old pmm's `lookup/explorer.py` (`ShellExplorer.current` / `navigate`), by way of M0's
//! `explorer.rs`. The rules kept from it:
//! - the foreground window must be an Explorer window (class `CabinetWClass`), else `None`
//! - among the Shell.Application windows with that HWND (one per tab), take the tab whose `LocationName`
//!   starts the window title, else the first
//! - more than [`MAX_SELECTED`] selected items count as no selection
//! - a folder path starting with `::` (This PC, the Recycle Bin, ...) is a special place: no folder and no
//!   selection
//! - a path on a mapped drive letter is turned into its UNC path (`WNetGetConnectionW`, cached for
//!   [`UNC_TTL`])
//!
//! New here: every path first goes through [`long_path`](crate::long_path), because past 260 characters
//! Explorer reports 8.3 short names (M1 plan A4).

use std::collections::HashMap;
use std::path::Path;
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

/// What the foreground Explorer window shows.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Reading {
    /// `None`: a special place (This PC, the Recycle Bin, ...).
    pub folder: Option<String>,
    /// In the window's order; empty when nothing (or more than [`MAX_SELECTED`]) is selected.
    pub selected: Vec<String>,
}

/// Reads Explorer through COM. It lives on one thread: [`ShellExplorer::new`] makes that thread a
/// single-threaded COM apartment, and the reading is done there (the screen polls it from a thread of
/// its own).
pub struct ShellExplorer {
    windows: IShellWindows,
    unc: UncCache,
    last: Option<IWebBrowser2>,
}

impl ShellExplorer {
    pub fn new() -> windows::core::Result<Self> {
        // SAFETY: COM is set up on this thread before any interface is made; S_FALSE (already set up)
        // is fine.
        unsafe {
            let _ = CoInitializeEx(None, COINIT_APARTMENTTHREADED);
            let windows: IShellWindows = CoCreateInstance(&ShellWindows, None, CLSCTX_ALL)?;
            Ok(Self {
                windows,
                unc: UncCache::new(ask_unc),
                last: None,
            })
        }
    }

    /// The foreground Explorer window's folder and selection; `None` when the foreground window is not
    /// Explorer, or it closed or changed while it was read.
    pub fn current(&mut self) -> Option<Reading> {
        let w = self.front()?;
        self.last = Some(w.clone());
        let (folder, selected) = read_view(&w).ok()?;
        Some(tidy(&folder, selected, |p| self.unc.unc_of(p)))
    }

    /// Opens `path` in the Explorer window read last.
    pub fn navigate(&self, path: &str) -> Result<(), String> {
        let Some(w) = &self.last else {
            return Err("まだエクスプローラーを読んでいません".into());
        };
        let url = VARIANT::from(BSTR::from(path));
        // The optional arguments must be empty VARIANTs, not null pointers (M0 T6).
        let empty = VARIANT::default();
        // SAFETY: a COM call on the thread the window was read on.
        unsafe { w.Navigate2(&url, Some(&empty), Some(&empty), Some(&empty), Some(&empty)) }
            .map_err(|e| e.to_string())
    }

    fn front(&self) -> Option<IWebBrowser2> {
        // SAFETY: COM and Win32 calls on the thread COM was set up on.
        unsafe {
            let fg = GetForegroundWindow();
            if fg.is_invalid() || window_class(fg) != EXPLORER_CLASS {
                return None;
            }
            let count = self.windows.Count().ok()?;
            let mut tabs = Vec::new();
            for i in 0..count {
                let Ok(disp) = self.windows.Item(&VARIANT::from(i)) else {
                    continue;
                };
                let Ok(wb) = disp.cast::<IWebBrowser2>() else {
                    continue;
                };
                // HWND fails for an Internet Explorer leftover or a closing window.
                if wb.HWND().map(|h| h.0).unwrap_or(0) == fg.0 as isize {
                    tabs.push(wb);
                }
            }
            let names: Vec<Option<String>> = tabs
                .iter()
                .map(|w| w.LocationName().ok().map(|n| n.to_string()))
                .collect();
            let i = pick_tab(&window_text(fg), &names)?;
            Some(tabs.swap_remove(i))
        }
    }
}

/// Of the tabs of the foreground window, the one whose name starts the window title, else the first.
fn pick_tab(title: &str, names: &[Option<String>]) -> Option<usize> {
    if names.is_empty() {
        return None;
    }
    Some(
        names
            .iter()
            .position(|n| n.as_deref().is_some_and(|n| title.starts_with(n)))
            .unwrap_or(0),
    )
}

/// The raw reading as the screen uses it: a special place has no folder; every other path is made long
/// and then UNC.
fn tidy(folder: &str, selected: Vec<String>, mut unc: impl FnMut(&str) -> String) -> Reading {
    if folder.is_empty() || folder.starts_with("::") {
        return Reading {
            folder: None,
            selected: Vec::new(),
        };
    }
    let mut fix = |p: &str| unc(&crate::long_path(Path::new(p)).to_string_lossy());
    Reading {
        folder: Some(fix(folder)),
        selected: selected
            .iter()
            .filter(|s| !s.is_empty() && !s.starts_with("::"))
            .map(|s| fix(s))
            .collect(),
    }
}

fn read_view(w: &IWebBrowser2) -> windows::core::Result<(String, Vec<String>)> {
    // SAFETY: COM calls on the thread the window was read on.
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
    // SAFETY: a COM call on the item's thread.
    unsafe { Ok(item.Path()?.to_string()) }
}

/// Drive letters and the UNC paths they are mapped to, asked again after [`UNC_TTL`].
struct UncCache {
    ask: fn(&str) -> Option<String>,
    known: HashMap<String, (Option<String>, Instant)>,
}

impl UncCache {
    fn new(ask: fn(&str) -> Option<String>) -> Self {
        Self {
            ask,
            known: HashMap::new(),
        }
    }

    /// A path on a mapped drive letter as its UNC path; any other path as it is.
    fn unc_of(&mut self, path: &str) -> String {
        let b = path.as_bytes();
        if b.len() < 2 || b[1] != b':' || !b[0].is_ascii_alphabetic() {
            return path.to_string();
        }
        let drive = path[..2].to_ascii_uppercase();
        let now = Instant::now();
        let fresh =
            matches!(self.known.get(&drive), Some((_, at)) if now.duration_since(*at) <= UNC_TTL);
        if !fresh {
            self.known.insert(drive.clone(), ((self.ask)(&drive), now));
        }
        match self.known.get(&drive) {
            Some((Some(unc), _)) => format!("{unc}{}", &path[2..]),
            _ => path.to_string(),
        }
    }
}

/// The UNC path a drive letter is mapped to, or `None` for a local drive.
fn ask_unc(drive: &str) -> Option<String> {
    let mut buf = vec![0u16; 1024];
    let mut len = buf.len() as u32;
    // SAFETY: `buf` is valid for `len` characters.
    let r = unsafe {
        WNetGetConnectionW(
            &HSTRING::from(drive),
            Some(PWSTR(buf.as_mut_ptr())),
            &mut len,
        )
    };
    if r.0 != 0 {
        return None;
    }
    let end = buf.iter().position(|c| *c == 0).unwrap_or(buf.len());
    Some(
        String::from_utf16_lossy(&buf[..end])
            .trim_end_matches('\\')
            .to_string(),
    )
}

fn window_class(h: HWND) -> String {
    let mut buf = [0u16; 256];
    // SAFETY: `buf` is a valid buffer.
    let n = unsafe { GetClassNameW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

fn window_text(h: HWND) -> String {
    let mut buf = vec![0u16; 1024];
    // SAFETY: `buf` is a valid buffer.
    let n = unsafe { GetWindowTextW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_tab_named_in_the_title_wins() {
        let names = [Some("写真".to_string()), Some("動画".to_string()), None];
        assert_eq!(pick_tab("動画 - エクスプローラー", &names), Some(1));
        assert_eq!(pick_tab("ほか - エクスプローラー", &names), Some(0));
        assert_eq!(pick_tab("写真", &[None]), Some(0));
        assert_eq!(pick_tab("写真", &[]), None);
    }

    #[test]
    fn a_special_place_has_no_folder_and_no_selection() {
        let r = tidy(
            "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}",
            vec!["C:\\a".into()],
            str::to_string,
        );
        assert_eq!(
            r,
            Reading {
                folder: None,
                selected: vec![]
            }
        );
        assert_eq!(tidy("", vec![], str::to_string).folder, None);
    }

    #[test]
    fn special_items_are_left_out_of_the_selection() {
        let r = tidy(
            r"C:\写真",
            vec![
                r"C:\写真\a.jpg".into(),
                "::{645FF040-5081-101B-9F08-00AA002F954E}".into(),
                String::new(),
            ],
            str::to_string,
        );
        assert_eq!(r.folder.as_deref(), Some(r"C:\写真"));
        assert_eq!(r.selected, [r"C:\写真\a.jpg"]);
    }

    fn fake_ask(drive: &str) -> Option<String> {
        (drive == "Q:").then(|| r"\\nas\share".to_string())
    }

    #[test]
    fn a_mapped_drive_becomes_unc() {
        let mut c = UncCache::new(fake_ask);
        assert_eq!(c.unc_of(r"q:\人物\写真.jpg"), r"\\nas\share\人物\写真.jpg");
        assert_eq!(c.unc_of(r"C:\写真"), r"C:\写真");
        assert_eq!(c.unc_of(r"\\other\x"), r"\\other\x");
        assert_eq!(c.unc_of("Q"), "Q");
        assert_eq!(c.known.len(), 2);
    }

    #[test]
    fn paths_go_through_unc_after_long_path() {
        let r = tidy(r"Q:\人物", vec![r"Q:\人物\a.jpg".into()], |p| {
            UncCache::new(fake_ask).unc_of(p)
        });
        assert_eq!(r.folder.as_deref(), Some(r"\\nas\share\人物"));
        assert_eq!(r.selected, [r"\\nas\share\人物\a.jpg"]);
    }
}
