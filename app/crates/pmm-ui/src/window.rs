//! Window helpers (M1 plan, A5), from M0's `spikes/m0-gpui/src/mini.rs` (in git history): the HWND of a GPUI window,
//! always-on-top, and a window's position and size kept across restarts.
//!
//! Positions are screen coordinates in physical pixels, as `GetWindowRect` and `SetWindowPos` use them.
//! They are saved per window name in `%APPDATA%\pmm\window.json` (app settings, not `data_dir`).
//! A saved position whose title bar would be on no monitor (a monitor was unplugged, or the layout
//! changed) is moved to the bottom-right of the primary monitor's work area.

use std::collections::BTreeMap;
use std::io;
use std::path::{Path, PathBuf};

use gpui::{Context, Subscription, Window};
use raw_window_handle::{HasWindowHandle, RawWindowHandle};
use serde::{Deserialize, Serialize};
use windows::Win32::Foundation::{HWND, LPARAM, RECT};
use windows::Win32::Graphics::Gdi::{
    EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetWindowRect, HWND_TOPMOST, IsIconic, IsZoomed, SET_WINDOW_POS_FLAGS, SWP_NOACTIVATE,
    SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, SetWindowPos,
};
use windows::core::BOOL;

/// Gap kept between a moved window and the edges of the work area.
pub const MARGIN: i32 = 24;

/// The smallest size a restored window gets, so a damaged file cannot make it vanish.
pub const MIN_SIZE: (i32, i32) = (160, 120);

/// How far down from the top edge the title bar is judged (it must be on a monitor to drag the window).
const TITLE_DEPTH: i32 = 10;

/// A rectangle on the virtual screen, in physical pixels (right and bottom excluded).
#[derive(Serialize, Deserialize, Clone, Copy, Debug, PartialEq, Eq)]
pub struct Rect {
    pub left: i32,
    pub top: i32,
    pub right: i32,
    pub bottom: i32,
}

impl Rect {
    pub fn width(&self) -> i32 {
        self.right - self.left
    }

    pub fn height(&self) -> i32 {
        self.bottom - self.top
    }

    pub fn contains(&self, x: i32, y: i32) -> bool {
        (self.left..self.right).contains(&x) && (self.top..self.bottom).contains(&y)
    }
}

impl From<RECT> for Rect {
    fn from(r: RECT) -> Self {
        Rect {
            left: r.left,
            top: r.top,
            right: r.right,
            bottom: r.bottom,
        }
    }
}

/// One monitor: its whole area and its work area (without the taskbar).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Monitor {
    pub area: Rect,
    pub work: Rect,
    pub primary: bool,
}

/// How [`place`] decided.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Placement {
    /// Put back where it was saved.
    Restored,
    /// Its title bar would have been on no monitor; moved to the primary work area's bottom-right.
    MovedOnScreen,
}

/// Where a window saved at `saved` should open, given the monitors there are now.
///
/// Kept as it was when the middle of its title bar is on some monitor; otherwise moved to the
/// bottom-right of the primary monitor's work area (the first monitor if none is marked primary),
/// shrunk to fit it if needed.
pub fn place(saved: Rect, monitors: &[Monitor]) -> (Rect, Placement) {
    let w = saved.width().max(MIN_SIZE.0);
    let h = saved.height().max(MIN_SIZE.1);
    let title = (saved.left + w / 2, saved.top + TITLE_DEPTH);
    let sized = Rect {
        left: saved.left,
        top: saved.top,
        right: saved.left + w,
        bottom: saved.top + h,
    };
    if monitors.iter().any(|m| m.area.contains(title.0, title.1)) {
        return (sized, Placement::Restored);
    }
    let Some(primary) = monitors.iter().find(|m| m.primary).or(monitors.first()) else {
        // No monitor information at all: leave it to Windows.
        return (sized, Placement::Restored);
    };
    let wa = primary.work;
    let w = w.min(wa.width() - 2 * MARGIN).max(MIN_SIZE.0);
    let h = h.min(wa.height() - 2 * MARGIN).max(MIN_SIZE.1);
    let left = wa.right - MARGIN - w;
    let top = wa.bottom - MARGIN - h;
    (
        Rect {
            left,
            top,
            right: left + w,
            bottom: top + h,
        },
        Placement::MovedOnScreen,
    )
}

/// Saved window positions, by window name, in one JSON file.
#[derive(Clone, Debug)]
pub struct WindowStore {
    path: PathBuf,
}

impl WindowStore {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self { path: path.into() }
    }

    /// `%APPDATA%\pmm\window.json`, or `None` when `APPDATA` is not set.
    pub fn in_app_data() -> Option<Self> {
        let app_data = std::env::var_os("APPDATA")?;
        Some(Self::new(
            Path::new(&app_data).join("pmm").join("window.json"),
        ))
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// The saved position of window `name`. A missing or unreadable file is "nothing saved".
    pub fn load(&self, name: &str) -> Option<Rect> {
        self.read_all().remove(name)
    }

    /// Saves the position of window `name`, keeping the other windows' entries. Writes a temporary
    /// file and renames it over the old one, so a crash never leaves half a file.
    pub fn save(&self, name: &str, rect: Rect) -> io::Result<()> {
        let mut all = self.read_all();
        if all.get(name) == Some(&rect) {
            return Ok(());
        }
        all.insert(name.to_string(), rect);
        if let Some(dir) = self.path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let tmp = self.path.with_extension("json.tmp");
        std::fs::write(
            &tmp,
            serde_json::to_string_pretty(&all).map_err(io::Error::other)?,
        )?;
        std::fs::rename(&tmp, &self.path)
    }

    fn read_all(&self) -> BTreeMap<String, Rect> {
        std::fs::read_to_string(&self.path)
            .ok()
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or_default()
    }
}

/// The HWND of a GPUI window.
pub fn hwnd_of(window: &Window) -> Option<HWND> {
    match HasWindowHandle::window_handle(window).ok()?.as_raw() {
        RawWindowHandle::Win32(h) => Some(HWND(h.hwnd.get() as *mut _)),
        _ => None,
    }
}

/// Keeps the window above all non-topmost windows, without activating it.
pub fn make_topmost(hwnd: HWND) {
    // SAFETY: SetWindowPos only reads its arguments; an invalid HWND makes it fail, which is ignored.
    let _ = unsafe {
        SetWindowPos(
            hwnd,
            Some(HWND_TOPMOST),
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
        )
    };
}

/// The window's rectangle on screen, or `None` while it is minimized or maximized (those are not
/// positions to come back to).
pub fn normal_rect(hwnd: HWND) -> Option<Rect> {
    // SAFETY: plain queries on a window handle; an invalid HWND makes them fail.
    unsafe {
        if IsIconic(hwnd).as_bool() || IsZoomed(hwnd).as_bool() {
            return None;
        }
        let mut r = RECT::default();
        GetWindowRect(hwnd, &mut r).ok()?;
        Some(r.into())
    }
}

/// Every monitor, as Windows sees them now.
pub fn monitors() -> Vec<Monitor> {
    unsafe extern "system" fn add(m: HMONITOR, _: HDC, _: *mut RECT, data: LPARAM) -> BOOL {
        // SAFETY: `data` is the `&mut Vec<Monitor>` passed to EnumDisplayMonitors below, which only
        // calls back during that call.
        let list = unsafe { &mut *(data.0 as *mut Vec<Monitor>) };
        let mut info = MONITORINFO {
            cbSize: size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        // SAFETY: `info` is a valid MONITORINFO with cbSize set.
        if unsafe { GetMonitorInfoW(m, &mut info) }.as_bool() {
            list.push(Monitor {
                area: info.rcMonitor.into(),
                work: info.rcWork.into(),
                // MONITORINFOF_PRIMARY
                primary: info.dwFlags & 1 != 0,
            });
        }
        true.into()
    }
    let mut list: Vec<Monitor> = Vec::new();
    // SAFETY: the callback only runs inside this call, while `list` is alive and borrowed by nobody else.
    let _ =
        unsafe { EnumDisplayMonitors(None, None, Some(add), LPARAM(&mut list as *mut _ as isize)) };
    list
}

fn set_rect(hwnd: HWND, r: Rect, topmost: bool) {
    let (after, flags): (Option<HWND>, SET_WINDOW_POS_FLAGS) = if topmost {
        (Some(HWND_TOPMOST), SWP_NOACTIVATE)
    } else {
        (None, SWP_NOACTIVATE | SWP_NOZORDER)
    };
    // SAFETY: SetWindowPos only reads its arguments; an invalid HWND makes it fail, which is ignored.
    let _ = unsafe { SetWindowPos(hwnd, after, r.left, r.top, r.width(), r.height(), flags) };
}

/// Puts window `name` back where it was saved (see [`place`]), makes it topmost if asked, and saves its
/// position whenever it moves or is resized. Call it inside the `open_window` callback, before the
/// window is first shown. Keep the returned subscription as long as the window lives.
///
/// Returns `None` as the placement when nothing was saved yet (the window keeps the bounds it was
/// opened with).
pub fn restore_and_remember<V: 'static>(
    store: WindowStore,
    name: &'static str,
    topmost: bool,
    window: &mut Window,
    cx: &mut Context<V>,
) -> (Option<Placement>, Option<Subscription>) {
    let Some(hwnd) = hwnd_of(window) else {
        return (None, None);
    };
    let placement = match store.load(name) {
        Some(saved) => {
            let (rect, how) = place(saved, &monitors());
            set_rect(hwnd, rect, topmost);
            Some(how)
        }
        None => {
            if topmost {
                make_topmost(hwnd);
            }
            None
        }
    };
    // HWND is not Send; keep the raw value, as the window outlives the subscription.
    let raw = hwnd.0 as isize;
    let sub = cx.observe_window_bounds(window, move |_, _, _| {
        if let Some(rect) = normal_rect(HWND(raw as *mut _)) {
            // A position that cannot be saved is only lost for the next start; nothing to stop for.
            let _ = store.save(name, rect);
        }
    });
    (placement, Some(sub))
}

/// For tests that take a picture with the real renderer (M0 results 13): moves the window far off
/// screen. Call it inside the `open_window` callback, before the window is first shown. GPUI moves
/// off-screen `WindowOptions` bounds back onto a monitor, and a hidden window (`show: false`) renders
/// a 1x1 image, so the window has to be opened normally and moved here.
pub fn move_off_screen(window: &Window) {
    if let Some(hwnd) = hwnd_of(window) {
        // SAFETY: SetWindowPos only reads its arguments; an invalid HWND makes it fail, which is ignored.
        let _ = unsafe {
            SetWindowPos(
                hwnd,
                None,
                -12000,
                -12000,
                0,
                0,
                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
            )
        };
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rect(left: i32, top: i32, w: i32, h: i32) -> Rect {
        Rect {
            left,
            top,
            right: left + w,
            bottom: top + h,
        }
    }

    /// 1920x1080 primary with a 48 px taskbar at the bottom, and a 2560x1440 monitor on its left.
    fn two_monitors() -> Vec<Monitor> {
        vec![
            Monitor {
                area: rect(0, 0, 1920, 1080),
                work: rect(0, 0, 1920, 1032),
                primary: true,
            },
            Monitor {
                area: rect(-2560, 0, 2560, 1440),
                work: rect(-2560, 0, 2560, 1440),
                primary: false,
            },
        ]
    }

    #[test]
    fn a_position_on_a_monitor_is_kept() {
        let saved = rect(100, 100, 220, 360);
        assert_eq!(place(saved, &two_monitors()), (saved, Placement::Restored));
        let on_left = rect(-2000, 500, 220, 360);
        assert_eq!(
            place(on_left, &two_monitors()),
            (on_left, Placement::Restored)
        );
    }

    #[test]
    fn partly_off_screen_is_kept_while_the_title_bar_is_on_a_monitor() {
        // Hanging off the bottom-right corner, but the middle of its title bar is visible.
        let saved = rect(1800, 1000, 220, 360);
        assert_eq!(place(saved, &two_monitors()).1, Placement::Restored);
    }

    #[test]
    fn a_position_on_no_monitor_goes_to_the_primary_bottom_right() {
        // Saved on a monitor that has since been unplugged.
        let saved = rect(3000, 200, 220, 360);
        let (r, how) = place(saved, &two_monitors());
        assert_eq!(how, Placement::MovedOnScreen);
        assert_eq!(r, rect(1920 - MARGIN - 220, 1032 - MARGIN - 360, 220, 360));
        // Title bar above every monitor.
        assert_eq!(
            place(rect(100, -500, 220, 360), &two_monitors()).1,
            Placement::MovedOnScreen
        );
        // A minimized window's position, if one was ever saved.
        assert_eq!(
            place(rect(-32000, -32000, 160, 28), &two_monitors()).1,
            Placement::MovedOnScreen
        );
    }

    #[test]
    fn a_moved_window_is_shrunk_to_fit_and_never_below_the_minimum() {
        let (r, _) = place(rect(5000, 0, 4000, 3000), &two_monitors());
        assert_eq!(
            r,
            rect(MARGIN, MARGIN, 1920 - 2 * MARGIN, 1032 - 2 * MARGIN)
        );
        let (r, _) = place(rect(5000, 0, 10, 10), &two_monitors());
        assert_eq!((r.width(), r.height()), MIN_SIZE);
    }

    #[test]
    fn without_a_primary_flag_the_first_monitor_is_used() {
        let mut mons = two_monitors();
        mons.reverse();
        for m in &mut mons {
            m.primary = false;
        }
        let (r, how) = place(rect(9000, 0, 220, 360), &mons);
        assert_eq!(how, Placement::MovedOnScreen);
        assert_eq!(r.right, -MARGIN);
        assert_eq!(r.bottom, 1440 - MARGIN);
    }

    #[test]
    fn no_monitor_information_leaves_it_alone() {
        let saved = rect(9000, 0, 220, 360);
        assert_eq!(place(saved, &[]), (saved, Placement::Restored));
    }

    fn temp_store(test: &str) -> WindowStore {
        let dir = std::env::temp_dir().join(format!("pmm-ui-window-{test}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        WindowStore::new(dir.join("sub").join("window.json"))
    }

    #[test]
    fn store_keeps_each_window_and_survives_a_bad_file() {
        let store = temp_store("store");
        assert_eq!(store.load("watch"), None);
        store.save("watch", rect(1, 2, 300, 400)).unwrap();
        store.save("main", rect(-100, 50, 1280, 800)).unwrap();
        assert_eq!(store.load("watch"), Some(rect(1, 2, 300, 400)));
        assert_eq!(store.load("main"), Some(rect(-100, 50, 1280, 800)));
        assert!(!store.path().with_extension("json.tmp").exists());

        std::fs::write(store.path(), "{ not json").unwrap();
        assert_eq!(store.load("watch"), None);
        store.save("watch", rect(5, 6, 200, 200)).unwrap();
        assert_eq!(store.load("watch"), Some(rect(5, 6, 200, 200)));
        let _ = std::fs::remove_dir_all(store.path().parent().unwrap().parent().unwrap());
    }
}
