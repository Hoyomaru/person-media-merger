//! M0 T8: the always-on-top mini window (T1) and the IME rename (T4) rebuilt
//! with egui/eframe, to compare with the GPUI spike in `spikes/m0-gpui`.
//! Only fake names are used; everything is written under %TEMP%\pmm-m0.
//!
//! Usage: m0-egui [--mini none]

use std::io::Write as _;
use std::path::PathBuf;

use eframe::egui;
use egui::text::{CCursor, CCursorRange};
use egui::{Event, ImeEvent, Key, ViewportBuilder, ViewportId, WindowLevel};
use windows::Win32::Foundation::POINT;
use windows::Win32::Graphics::Gdi::{
    GetMonitorInfoW, MONITOR_DEFAULTTONULL, MONITOR_DEFAULTTOPRIMARY, MONITORINFO,
    MonitorFromPoint,
};

fn root_dir() -> PathBuf {
    std::env::temp_dir().join("pmm-m0")
}

fn state_path() -> PathBuf {
    root_dir().join("window-egui.json")
}

/// Append one JSON line to results/ime.jsonl (shared with the GPUI spike).
fn trace(mut v: serde_json::Value) {
    v["app"] = "egui".into();
    let dir = root_dir().join("results");
    let _ = std::fs::create_dir_all(&dir);
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(dir.join("ime.jsonl"))
    {
        let _ = writeln!(f, "{v}");
    }
}

/// Why a folder name is refused, or None when it is usable on Windows.
fn check_name(name: &str) -> Option<&'static str> {
    if name.trim().is_empty() {
        return Some("空の名前は付けられません");
    }
    if name
        .chars()
        .any(|c| matches!(c, '\\' | '/' | ':' | '*' | '?' | '"' | '<' | '>' | '|') || c < ' ')
    {
        return Some("\\ / : * ? \" < > | は名前に使えません");
    }
    if name.ends_with(['.', ' ']) {
        return Some("名前の最後に . や空白は付けられません");
    }
    None
}

fn utf16_len_of_chars(s: &str, chars: usize) -> usize {
    s.chars().take(chars).map(char::len_utf16).sum()
}

#[derive(serde::Serialize, serde::Deserialize, Clone, Copy, Debug, PartialEq)]
struct Saved {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
    /// Frame size (outer minus inner); egui opens windows by inner size.
    #[serde(default)]
    frame_w: i32,
    #[serde(default)]
    frame_h: i32,
}

fn load_saved() -> Option<Saved> {
    serde_json::from_str(&std::fs::read_to_string(state_path()).ok()?).ok()
}

/// Where to open the mini window: the saved rect, or the primary work area's
/// bottom-right corner when the saved title bar is on no monitor.
fn placement(saved: Option<Saved>) -> (Option<(i32, i32)>, (i32, i32), &'static str) {
    let Some(s) = saved else {
        return (Some((40, 40)), (220, 360), "default");
    };
    let w = (s.right - s.left - s.frame_w).max(160);
    let h = (s.bottom - s.top - s.frame_h).max(120);
    let title = POINT {
        x: s.left + w / 2,
        y: s.top + 10,
    };
    if unsafe { !MonitorFromPoint(title, MONITOR_DEFAULTTONULL).is_invalid() } {
        return (Some((s.left, s.top)), (w, h), "restored");
    }
    let mon = unsafe { MonitorFromPoint(POINT { x: 0, y: 0 }, MONITOR_DEFAULTTOPRIMARY) };
    let mut info = MONITORINFO {
        cbSize: std::mem::size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    let _ = unsafe { GetMonitorInfoW(mon, &mut info) };
    let wa = info.rcWork;
    (
        Some((wa.right - w - 24, wa.bottom - h - 24)),
        (w, h),
        "moved-onscreen",
    )
}

struct Mini {
    builder: ViewportBuilder,
    note: &'static str,
    keys: u32,
    last_key: String,
    last_saved: Option<Saved>,
}

struct Editing {
    row: usize,
    buf: String,
    started: bool,
    last_logged: String,
}

struct App {
    names: Vec<String>,
    selected: usize,
    editing: Option<Editing>,
    status: String,
    mini: Option<Mini>,
    marked: Option<String>,
}

fn install_fonts(ctx: &egui::Context) {
    let mut fonts = egui::FontDefinitions::default();
    // Yu Gothic (Windows 10/11) first, egui's bundled fonts (emoji) as fallback.
    let fonts_dir = PathBuf::from(std::env::var("WINDIR").unwrap_or_else(|_| "C:\\Windows".into()))
        .join("Fonts");
    for (name, file) in [("yugothic", "YuGothM.ttc"), ("seguiemj", "seguiemj.ttf")] {
        let Ok(bytes) = std::fs::read(fonts_dir.join(file)) else {
            eprintln!("font missing: {file}");
            continue;
        };
        fonts
            .font_data
            .insert(name.into(), egui::FontData::from_owned(bytes).into());
    }
    for family in [egui::FontFamily::Proportional, egui::FontFamily::Monospace] {
        let list = fonts.families.entry(family).or_default();
        if fonts.font_data.contains_key("yugothic") {
            list.insert(0, "yugothic".into());
        }
        if fonts.font_data.contains_key("seguiemj") {
            list.push("seguiemj".into());
        }
    }
    ctx.set_fonts(fonts);
}

impl App {
    fn new(cc: &eframe::CreationContext<'_>, with_mini: bool) -> Self {
        install_fonts(&cc.egui_ctx);
        let mini = with_mini.then(|| {
            let saved = load_saved();
            let (pos, (w, h), note) = placement(saved);
            let mut b = ViewportBuilder::default()
                .with_title("pmm 小窓 (egui)")
                .with_inner_size([w as f32, h as f32])
                .with_window_level(WindowLevel::AlwaysOnTop)
                .with_minimize_button(false)
                .with_active(false);
            if let Some((x, y)) = pos {
                b = b.with_position([x as f32, y as f32]);
            }
            Mini {
                builder: b,
                note,
                keys: 0,
                last_key: String::new(),
                last_saved: saved,
            }
        });
        let names = [
            "人物フォルダ（作り物）",
            "サンプル 2",
            "長い名前のフォルダ_ああああああああああ",
            "記号 & 空白",
            "絵文字😀",
        ]
        .into_iter()
        .map(String::from)
        .collect();
        trace(serde_json::json!({"event": "start"}));
        App {
            names,
            selected: 0,
            editing: None,
            status: String::new(),
            mini,
            marked: None,
        }
    }

    fn show_mini(&mut self, ctx: &egui::Context) {
        let Some(m) = self.mini.as_mut() else { return };
        ctx.show_viewport_immediate(
            ViewportId::from_hash_of("mini"),
            m.builder.clone(),
            |ui, _class| {
                let ctx = ui.ctx().clone();
                let (focused, outer, inner, ppp) = ctx.input(|i| {
                    let v = i.viewport();
                    (v.focused, v.outer_rect, v.inner_rect, i.pixels_per_point)
                });
                ctx.input(|i| {
                    for e in &i.events {
                        if let Event::Key {
                            key, pressed: true, ..
                        } = e
                        {
                            m.keys += 1;
                            m.last_key = format!("{key:?}");
                        }
                    }
                });
                // Remember the outer rect (physical pixels, like the GPUI spike).
                if let (Some(r), Some(ir)) = (outer, inner) {
                    let s = Saved {
                        left: (r.min.x * ppp).round() as i32,
                        top: (r.min.y * ppp).round() as i32,
                        right: (r.max.x * ppp).round() as i32,
                        bottom: (r.max.y * ppp).round() as i32,
                        frame_w: ((r.width() - ir.width()) * ppp).round() as i32,
                        frame_h: ((r.height() - ir.height()) * ppp).round() as i32,
                    };
                    if m.last_saved != Some(s) {
                        let _ = std::fs::create_dir_all(root_dir());
                        let _ = std::fs::write(state_path(), serde_json::to_string(&s).unwrap());
                        m.last_saved = Some(s);
                    }
                }
                let focused = focused.unwrap_or(false);
                egui::CentralPanel::default().show(ui, |ui| {
                    ui.label("小窓（常に手前）");
                    ui.label(format!("焦点: {}", if focused { "あり" } else { "なし" }));
                    ui.label(format!("受けたキー: {} 回", m.keys));
                    ui.label(format!("最後のキー: {}", m.last_key));
                    ui.label(format!("位置: {}", m.note));
                    ui.label(format!("拡大率: {:.0}%", ppp * 100.0));
                });
            },
        );
    }

    fn log_ime_events(&mut self, ctx: &egui::Context) {
        let events = ctx.input(|i| i.events.clone());
        for e in events {
            match e {
                Event::Ime(ImeEvent::Preedit { text: s, .. }) => {
                    self.marked = (!s.is_empty()).then(|| s.clone());
                    trace(serde_json::json!({"event": "mark", "marked": s}));
                }
                Event::Ime(ImeEvent::Commit(s)) => {
                    self.marked = None;
                    trace(serde_json::json!({"event": "commit", "marked": s}));
                }
                Event::Key {
                    key: k @ (Key::Enter | Key::Escape | Key::Backspace | Key::ArrowLeft),
                    pressed: true,
                    ..
                } if self.editing.is_some() => {
                    trace(serde_json::json!({"event": "key", "key": format!("{k:?}"),
                        "composing": self.marked.is_some()}));
                }
                _ => {}
            }
        }
    }

    fn finish_edit(&mut self, submit: bool) {
        let Some(ed) = self.editing.take() else { return };
        let text: String = ed.buf.chars().filter(|c| *c != '\n' && *c != '\r').collect();
        self.status = if !submit {
            "名前の変更を取り消しました".into()
        } else if let Some(why) = check_name(&text) {
            format!("名前の変更: {why}")
        } else if text != self.names[ed.row] {
            self.names[ed.row] = text.clone();
            format!("名前を「{text}」に変えました（作り物の中だけ）")
        } else {
            "名前は変わっていません".into()
        };
        trace(serde_json::json!({"event": if submit {"submit"} else {"cancel"}, "text": text}));
        trace(serde_json::json!({"event": "tree", "status": self.status, "name": self.names[ed.row]}));
    }
}

impl eframe::App for App {
    fn ui(&mut self, ui: &mut egui::Ui, _frame: &mut eframe::Frame) {
        let ctx = &ui.ctx().clone();
        self.log_ime_events(ctx);
        self.show_mini(ctx);
        let edit_id = egui::Id::unique("rename");
        if self.editing.is_none() {
            ctx.input(|i| {
                if i.key_pressed(Key::ArrowDown) {
                    self.selected = (self.selected + 1).min(self.names.len() - 1);
                }
                if i.key_pressed(Key::ArrowUp) {
                    self.selected = self.selected.saturating_sub(1);
                }
            });
            if ctx.input(|i| i.key_pressed(Key::F2)) {
                let buf = self.names[self.selected].clone();
                self.editing = Some(Editing {
                    row: self.selected,
                    last_logged: buf.clone(),
                    buf,
                    started: false,
                });
            }
        }
        egui::Panel::bottom("status").show(ui, |ui| {
            ui.label(format!("状態: {}", self.status));
        });
        let mut finish: Option<bool> = None;
        egui::CentralPanel::default().show(ui, |ui| {
            ui.heading("名前の変更（F2 で入力、Enter で決定、Esc で取り消し）");
            for row in 0..self.names.len() {
                let editing_here = self.editing.as_ref().is_some_and(|e| e.row == row);
                if editing_here {
                    let ed = self.editing.as_mut().unwrap();
                    let resp = ui.add(
                        egui::TextEdit::singleline(&mut ed.buf)
                            .id(edit_id)
                            .desired_width(360.0),
                    );
                    if !ed.started {
                        // Start with everything selected, like Explorer.
                        resp.request_focus();
                        if let Some(mut st) = egui::TextEdit::load_state(ctx, edit_id) {
                            let n = ed.buf.chars().count();
                            st.cursor.set_char_range(Some(CCursorRange::two(
                                CCursor::new(0),
                                CCursor::new(n),
                            )));
                            st.store(ctx, edit_id);
                        }
                        ed.started = true;
                        trace(serde_json::json!({"event": "edit", "text": ed.buf}));
                    }
                    let cursor16 = egui::TextEdit::load_state(ctx, edit_id)
                        .and_then(|s| s.cursor.char_range())
                        .map(|r| utf16_len_of_chars(&ed.buf, r.primary.index.0));
                    if ed.buf != ed.last_logged {
                        trace(serde_json::json!({"event": "change", "text": ed.buf,
                            "marked": self.marked, "cursor16": cursor16}));
                        ed.last_logged = ed.buf.clone();
                    }
                    if resp.lost_focus() {
                        let (enter, esc) =
                            ctx.input(|i| (i.key_pressed(Key::Enter), i.key_pressed(Key::Escape)));
                        finish = Some(enter && !esc);
                    }
                } else {
                    let sel = row == self.selected;
                    if ui.selectable_label(sel, &self.names[row]).clicked() {
                        self.selected = row;
                    }
                }
            }
        });
        if let Some(submit) = finish {
            self.finish_edit(submit);
        }
    }
}

fn main() -> eframe::Result {
    let args: Vec<String> = std::env::args().collect();
    let with_mini = !args.windows(2).any(|w| w[0] == "--mini" && w[1] == "none");
    let options = eframe::NativeOptions {
        viewport: ViewportBuilder::default()
            .with_title("pmm M0 egui")
            .with_inner_size([900.0, 600.0]),
        ..Default::default()
    };
    eframe::run_native(
        "m0-egui",
        options,
        Box::new(move |cc| Ok(Box::new(App::new(cc, with_mini)))),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names() {
        assert!(check_name("日本").is_none());
        assert!(check_name("a:b").is_some());
        assert!(check_name("末尾.").is_some());
        assert!(check_name(" ").is_some());
    }

    #[test]
    fn utf16() {
        assert_eq!(utf16_len_of_chars("😀𠮷か", 2), 4);
    }
}
