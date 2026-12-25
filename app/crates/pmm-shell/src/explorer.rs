//! The foreground Explorer window's folder and selection, and opening a folder in it (M1 plan 1.12).
//!
//! A port of the old pmm's `lookup/explorer.py` (`ShellExplorer.current` / `navigate`), by way of M0's
//! `explorer.rs`. The rules kept from it:
//! - the foreground window must be an Explorer window (class `CabinetWClass`), else `None`
//! - among the Shell.Application windows with that HWND (one per tab), take the tab in front
//! - a folder path starting with `::` (This PC, the Recycle Bin, ...) is a special place: no folder and no
//!   selection
//! - a path on a mapped drive letter is turned into its UNC path (`WNetGetConnectionW`, cached for
//!   [`UNC_TTL`])
//!
//! New here: every path first goes through [`long_path`](crate::long_path), because past 260 characters
//! Explorer reports 8.3 short names (M1 plan A4). The tab in front is found by its window, not by its name (two tabs
//! may have the same one). What cannot be told for sure ([`Unsure`]: which tab it is, more than [`MAX_SELECTED`]
//! selected) is said instead of guessed, since `1` `2` `3` move what was read.

use std::collections::HashMap;
use std::path::Path;
use std::time::{Duration, Instant};

use windows::Win32::Foundation::HWND;
use windows::Win32::NetworkManagement::WNet::WNetGetConnectionW;
use windows::Win32::System::Com::{
    CLSCTX_ALL, COINIT_APARTMENTTHREADED, CoCreateInstance, CoInitializeEx, IServiceProvider,
};
use windows::Win32::System::Variant::VARIANT;
use windows::Win32::UI::Shell::{
    Folder2, FolderItem, IShellBrowser, IShellFolderViewDual, IShellWindows, IWebBrowser2,
    SID_STopLevelBrowser, ShellWindows,
};
use windows::Win32::UI::WindowsAndMessaging::{
    FindWindowExW, GetClassNameW, GetForegroundWindow, GetWindowTextW,
};
use windows::core::{BSTR, HSTRING, Interface, PWSTR};

pub const EXPLORER_CLASS: &str = "CabinetWClass";
/// The window of one tab, a child of the Explorer window; the first of them is the tab in front.
const TAB_CLASS: &str = "ShellTabWindowClass";
pub const MAX_SELECTED: i32 = 500;
pub const UNC_TTL: Duration = Duration::from_secs(30);

/// What the foreground Explorer window shows.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Reading {
    /// `None`: a special place (This PC, the Recycle Bin, ...).
    pub folder: Option<String>,
    /// In the window's order; empty when nothing is selected.
    pub selected: Vec<String>,
    /// What could not be told: nothing may be moved by this reading.
    pub unsure: Option<Unsure>,
}

/// Why a reading does not say what the owner is looking at.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unsure {
    /// which of the window's tabs is in front
    Tab,
    /// more than [`MAX_SELECTED`] items are selected (their number)
    TooMany(i32),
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
        let w = match self.front()? {
            Ok(w) => w,
            Err(unsure) => {
                self.last = None;
                return Some(Reading {
                    unsure: Some(unsure),
                    ..Reading::default()
                });
            }
        };
        self.last = Some(w.clone());
        let (folder, selected) = read_view(&w).ok()?;
        Some(match selected {
            Ok(selected) => tidy(&folder, selected, |p| self.unc.unc_of(p)),
            Err(n) => Reading {
                unsure: Some(Unsure::TooMany(n)),
                ..tidy(&folder, Vec::new(), |p| self.unc.unc_of(p))
            },
        })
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

    /// The tab in front of the foreground Explorer window. `None`: that window is not Explorer's.
    fn front(&self) -> Option<Result<IWebBrowser2, Unsure>> {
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
            if tabs.is_empty() {
                return None;
            }
            let front = FindWindowExW(Some(fg), None, &HSTRING::from(TAB_CLASS), None).ok();
            let known: Vec<Tab> = tabs
                .iter()
                .map(|w| Tab {
                    window: tab_window(w).ok().map(|h| h.0 as isize),
                    name: w.LocationName().ok().map(|n| n.to_string()),
                })
                .collect();
            let i = pick_tab(front.map(|h| h.0 as isize), &window_text(fg), &known);
            Some(i.map(|i| tabs.swap_remove(i)).ok_or(Unsure::Tab))
        }
    }
}

/// What tells a tab from the others of its window.
#[derive(Default)]
struct Tab {
    window: Option<isize>,
    name: Option<String>,
}

/// The window of the tab `w` is.
fn tab_window(w: &IWebBrowser2) -> windows::core::Result<HWND> {
    // SAFETY: COM calls on the thread the window was read on.
    unsafe {
        let services: IServiceProvider = w.cast()?;
        let browser: IShellBrowser = services.QueryService(&SID_STopLevelBrowser)?;
        browser.GetWindow()
    }
}

/// Of the tabs of the foreground window, the one whose window is `front`. When no tab's window is known (or there is
/// no `front`): the only one, or the one with the longest name that starts the window title. `None`: it cannot be told.
fn pick_tab(front: Option<isize>, title: &str, tabs: &[Tab]) -> Option<usize> {
    if let Some(front) = front {
        if let Some(i) = tabs.iter().position(|t| t.window == Some(front)) {
            return Some(i);
        }
        if tabs.iter().any(|t| t.window.is_some()) {
            return None; // the tab in front is not among them (it is only just opened, say)
        }
    }
    if tabs.len() == 1 {
        return Some(0);
    }
    let fits = |t: &Tab| {
        let n = t.name.as_deref().filter(|n| title.starts_with(n))?;
        Some(n.len())
    };
    let longest = tabs.iter().filter_map(fits).max()?;
    let mut found = (0..tabs.len()).filter(|&i| fits(&tabs[i]) == Some(longest));
    let i = found.next()?;
    found.next().is_none().then_some(i)
}

/// The raw reading as the screen uses it: a special place has no folder; every other path is made long
/// and then UNC.
fn tidy(folder: &str, selected: Vec<String>, mut unc: impl FnMut(&str) -> String) -> Reading {
    if folder.is_empty() || folder.starts_with("::") {
        return Reading::default();
    }
    let mut fix = |p: &str| unc(&crate::long_path(Path::new(p)).to_string_lossy());
    Reading {
        folder: Some(fix(folder)),
        selected: selected
            .iter()
            .filter(|s| !s.is_empty() && !s.starts_with("::"))
            .map(|s| fix(s))
            .collect(),
        unsure: None,
    }
}

/// The folder and what is selected (Err: how many, when more than [`MAX_SELECTED`]).
type RawView = (String, Result<Vec<String>, i32>);

fn read_view(w: &IWebBrowser2) -> windows::core::Result<RawView> {
    // SAFETY: COM calls on the thread the window was read on.
    unsafe {
        let view: IShellFolderViewDual = w.Document()?.cast()?;
        // Folder.Self lives on Folder2 (what pywin32 reaches through IDispatch).
        let folder = item_path(&view.Folder()?.cast::<Folder2>()?.Self_()?)?;
        let items = view.SelectedItems()?;
        let n = items.Count()?;
        if n > MAX_SELECTED {
            return Ok((folder, Err(n)));
        }
        let mut selected = Vec::new();
        for i in 0..n {
            selected.push(item_path(&items.Item(&VARIANT::from(i))?)?);
        }
        Ok((folder, Ok(selected)))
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

    fn tab(window: Option<isize>, name: &str) -> Tab {
        Tab {
            window,
            name: Some(name.to_string()),
        }
    }

    #[test]
    fn the_tab_in_front_is_told_by_its_window() {
        // 「写真」 starts the title too, and two tabs have the same name
        let tabs = [
            tab(Some(1), "写真"),
            tab(Some(2), "写真2"),
            tab(Some(3), "写真2"),
        ];
        let title = "写真2 および他 2 個のタブ - エクスプローラー";
        assert_eq!(pick_tab(Some(3), title, &tabs), Some(2));
        assert_eq!(pick_tab(Some(2), title, &tabs), Some(1));
        assert_eq!(pick_tab(Some(9), title, &tabs), None, "none of them");
        assert_eq!(pick_tab(Some(9), "写真", &tabs[..1]), None);
    }

    #[test]
    fn without_the_windows_the_name_must_leave_one_tab() {
        let tabs = [tab(None, "写真"), tab(None, "写真2"), Tab::default()];
        let title = "写真2 - エクスプローラー";
        assert_eq!(pick_tab(None, title, &tabs), Some(1), "the longest name");
        assert_eq!(pick_tab(Some(9), title, &tabs), Some(1));
        assert_eq!(pick_tab(None, "ほか", &tabs), None);
        let twins = [tab(None, "写真"), tab(None, "写真")];
        assert_eq!(pick_tab(None, "写真", &twins), None);
        assert_eq!(pick_tab(None, "ほか", &[Tab::default()]), Some(0));
        assert_eq!(pick_tab(None, "写真", &[]), None);
    }

    #[test]
    fn a_special_place_has_no_folder_and_no_selection() {
        let r = tidy(
            "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}",
            vec!["C:\\a".into()],
            str::to_string,
        );
        assert_eq!(r, Reading::default());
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
