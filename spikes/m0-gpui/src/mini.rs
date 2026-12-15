//! T1: small always-on-top window whose position survives restarts.

use std::path::PathBuf;

use gpui::{
    App, Bounds, Context, FocusHandle, Focusable, KeyDownEvent, Subscription, TitlebarOptions,
    Window, WindowBounds, WindowKind, WindowOptions, div, point, prelude::*, px, rgb, size,
};
use raw_window_handle::{HasWindowHandle, RawWindowHandle};
use windows::Win32::Foundation::{HWND, POINT, RECT};
use windows::Win32::Graphics::Gdi::{
    GetMonitorInfoW, MONITOR_DEFAULTTONULL, MONITOR_DEFAULTTOPRIMARY, MONITORINFO,
    MonitorFromPoint,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetWindowRect, HWND_TOPMOST, SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SetWindowPos,
};

use crate::data;

#[derive(serde::Serialize, serde::Deserialize, Clone, Copy, Debug)]
struct Saved {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
}

fn state_path() -> PathBuf {
    data::root_dir().join("window.json")
}

pub fn hwnd_of(window: &Window) -> Option<HWND> {
    match HasWindowHandle::window_handle(window).ok()?.as_raw() {
        RawWindowHandle::Win32(h) => Some(HWND(h.hwnd.get() as *mut _)),
        _ => None,
    }
}

fn load_saved() -> Option<Saved> {
    let text = std::fs::read_to_string(state_path()).ok()?;
    serde_json::from_str(&text).ok()
}

fn save(hwnd: HWND) {
    let mut r = RECT::default();
    if unsafe { GetWindowRect(hwnd, &mut r) }.is_ok() {
        let s = Saved {
            left: r.left,
            top: r.top,
            right: r.right,
            bottom: r.bottom,
        };
        let _ = std::fs::create_dir_all(data::root_dir());
        let _ = std::fs::write(state_path(), serde_json::to_string(&s).unwrap());
    }
}

/// Put the saved rect back, moving it onto the primary work area when its
/// title bar would be off every monitor (e.g. a monitor was unplugged).
fn restore(hwnd: HWND, s: Saved) -> &'static str {
    let w = (s.right - s.left).max(160);
    let h = (s.bottom - s.top).max(120);
    let title = POINT {
        x: s.left + w / 2,
        y: s.top + 10,
    };
    let (x, y, how) = if unsafe { !MonitorFromPoint(title, MONITOR_DEFAULTTONULL).is_invalid() } {
        (s.left, s.top, "restored")
    } else {
        let mon = unsafe { MonitorFromPoint(POINT { x: 0, y: 0 }, MONITOR_DEFAULTTOPRIMARY) };
        let mut info = MONITORINFO {
            cbSize: std::mem::size_of::<MONITORINFO>() as u32,
            ..Default::default()
        };
        let _ = unsafe { GetMonitorInfoW(mon, &mut info) };
        let wa = info.rcWork;
        (wa.right - w - 24, wa.bottom - h - 24, "moved-onscreen")
    };
    let _ = unsafe { SetWindowPos(hwnd, Some(HWND_TOPMOST), x, y, w, h, SWP_NOACTIVATE) };
    how
}

pub fn make_topmost(hwnd: HWND) {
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

pub struct Mini {
    focus: FocusHandle,
    keys: u32,
    last_key: String,
    restore_note: &'static str,
    _bounds: Option<Subscription>,
}

impl Focusable for Mini {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Mini {
    fn on_key(&mut self, ev: &KeyDownEvent, _w: &mut Window, cx: &mut Context<Self>) {
        self.keys += 1;
        self.last_key = ev.keystroke.key.clone();
        cx.notify();
    }
}

impl Render for Mini {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let active = window.is_window_active();
        div()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .p_2()
            .flex()
            .flex_col()
            .gap_1()
            .bg(if active { rgb(0x2b2b40) } else { rgb(0x252525) })
            .text_color(rgb(0xe0e0e0))
            .text_sm()
            .child("小窓（常に手前）")
            .child(format!("焦点: {}", if active { "あり" } else { "なし" }))
            .child(format!("受けたキー: {} 回", self.keys))
            .child(format!("最後のキー: {}", self.last_key))
            .child(format!("位置: {}", self.restore_note))
            .child(format!("拡大率: {:.0}%", window.scale_factor() * 100.0))
    }
}

pub fn open(popup: bool, cx: &mut App) {
    let default = Bounds {
        origin: point(px(40.), px(40.)),
        size: size(px(220.), px(360.)),
    };
    let saved = load_saved();
    let options = WindowOptions {
        window_bounds: Some(WindowBounds::Windowed(default)),
        titlebar: Some(TitlebarOptions {
            title: Some("pmm 小窓".into()),
            ..Default::default()
        }),
        focus: false,
        kind: if popup { WindowKind::PopUp } else { WindowKind::Normal },
        is_minimizable: false,
        ..Default::default()
    };
    cx.open_window(options, move |window, cx| {
        let hwnd = hwnd_of(window);
        let mut note = "default";
        if let Some(h) = hwnd {
            note = match saved {
                Some(s) => restore(h, s),
                None => {
                    make_topmost(h);
                    "default"
                }
            };
        }
        cx.new(|cx| {
            let sub = hwnd.map(|h| {
                let h = h.0 as isize;
                cx.observe_window_bounds(window, move |_, _, _| save(HWND(h as *mut _)))
            });
            Mini {
                focus: cx.focus_handle(),
                keys: 0,
                last_key: String::new(),
                restore_note: note,
                _bounds: sub,
            }
        })
    })
    .detach_and_log_err(cx);
}
