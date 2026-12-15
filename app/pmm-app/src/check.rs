//! `pmm --check`: the windows the tools in app/tools/ drive with real keys and the real mouse
//! (M1 plan A7). A grid of fake thumbnails that takes drops, a fake folder tree to rename with F2,
//! and a small topmost window that remembers where it was. Results go to JSON Lines files in the
//! results folder; nothing real is read or changed.

use std::path::PathBuf;
use std::sync::Arc;

use gpui::{
    App, Bounds, Context, Entity, ExternalPaths, FocusHandle, Focusable, KeyDownEvent,
    TitlebarOptions, Window, WindowBounds, WindowOptions, div, prelude::*, px, rgb, size,
};
use pmm_ui::text_input::{self, InputTrace};
use pmm_ui::thumb_grid::{LEVELS, ThumbGrid};
use pmm_ui::tree::{Tree, TreeEvent, TreeNode};
use pmm_ui::window::{WindowStore, restore_and_remember};

use crate::{drop_check, fake_data};

/// The main check window's title; the tools find the window by it.
pub const MAIN_TITLE: &str = "pmm 確かめ";
/// The small topmost window's title.
pub const MINI_TITLE: &str = "pmm 確かめ（小窓）";
/// The small window's entry in the window store.
const MINI_NAME: &str = "check-mini";

pub struct Options {
    pub results: PathBuf,
    /// Where the small window keeps its position. Never the real %APPDATA%\pmm\window.json.
    pub window_store: PathBuf,
    pub mini: bool,
}

#[derive(Clone, Copy, PartialEq)]
enum Tab {
    Grid,
    Tree,
}

struct Root {
    tab: Tab,
    grid: Entity<ThumbGrid>,
    tree: Entity<Tree>,
    status: String,
    results: PathBuf,
    focus: FocusHandle,
    _subs: Vec<gpui::Subscription>,
}

/// The fake folder tree (as in pmm-ui's tests): Japanese names, emoji and a combining dakuten.
fn fake_tree() -> Vec<TreeNode> {
    vec![
        TreeNode::new("作り物", None),
        TreeNode::new("人物別", Some(0)).with_detail("3 人"),
        TreeNode::new("山田 花子", Some(1)).with_detail("120 枚"),
        TreeNode::new("佐藤 太郎", Some(1)).with_detail("48 枚"),
        TreeNode::new("2024", Some(3)),
        TreeNode::new("2025", Some(3)),
        TreeNode::new("鈴木 一郎😀", Some(1)),
        TreeNode::new("退避", Some(0)),
        TreeNode::new("古い分か\u{3099}", Some(7)),
        TreeNode::new("Pre", Some(0)),
    ]
}

impl Root {
    fn new(results: PathBuf, window: &mut Window, cx: &mut Context<Self>) -> Self {
        let grid = cx.new(|cx| {
            ThumbGrid::new(
                fake_data::THUMB_COUNT as usize,
                Arc::new(fake_data::thumb_path),
                cx,
            )
        });
        let trace_dir = results.clone();
        let tree = cx.new(|cx| {
            let mut t = Tree::new(fake_tree(), cx);
            t.set_editor_trace(move |tr: &InputTrace<'_>| {
                let line = serde_json::json!({
                    "event": tr.event,
                    "text": tr.text,
                    "marked": tr.marked,
                    "cursor16": tr.cursor16,
                    "selected16": [tr.selected16.start, tr.selected16.end],
                });
                fake_data::write_result(&trace_dir, "ime.jsonl", &line.to_string());
            });
            t
        });
        let renamed = cx.subscribe_in(&tree, window, |this: &mut Self, tree, ev, _, cx| {
            let TreeEvent::RenameRequested { node, to } = ev;
            // Only the fake tree in memory changes; there is no folder behind it.
            tree.update(cx, |t, cx| t.set_name(*node, to.clone(), cx));
            let line = serde_json::json!({ "event": "tree", "status": "renamed", "name": to });
            fake_data::write_result(&this.results, "ime.jsonl", &line.to_string());
            this.status = format!("名前を「{to}」に変えました（作り物の木だけ）");
            cx.notify();
        });
        Self {
            tab: Tab::Grid,
            grid,
            tree,
            status: String::new(),
            results,
            focus: cx.focus_handle(),
            _subs: vec![renamed],
        }
    }

    fn switch(&mut self, tab: Tab, window: &mut Window, cx: &mut Context<Self>) {
        self.tab = tab;
        match tab {
            Tab::Grid => window.focus(&self.grid.focus_handle(cx), cx),
            Tab::Tree => window.focus(&self.tree.focus_handle(cx), cx),
        }
        cx.notify();
    }

    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        let k = &ev.keystroke;
        if k.modifiers.control || k.modifiers.alt || self.tree.read(cx).is_editing() {
            return;
        }
        match k.key.as_str() {
            "g" => self.switch(Tab::Grid, window, cx),
            "t" => self.switch(Tab::Tree, window, cx),
            _ => {}
        }
    }

    fn on_drop(&mut self, paths: &ExternalPaths, _: &mut Window, cx: &mut Context<Self>) {
        let report = drop_check::check(paths.paths());
        self.status = report.summary();
        let line = serde_json::to_string(&report).unwrap_or_default();
        fake_data::write_result(&self.results, "drop.jsonl", &line);
        cx.notify();
    }
}

impl Focusable for Root {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for Root {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let tab_button = |label: &'static str, active: bool| {
            div()
                .px_3()
                .py_1()
                .rounded_md()
                .bg(if active { rgb(0x3d5afe) } else { rgb(0x333333) })
                .child(label)
        };
        let grid = self.grid.read(cx);
        let info = format!(
            "格子 {}px ×{}列 / 表示 {}/{} / キャッシュ {}MB / 手放す待ち {}",
            LEVELS[grid.level()],
            grid.cols(),
            grid.visible_loaded().0,
            grid.visible_loaded().1,
            grid.cache_bytes() >> 20,
            grid.waiting_release(),
        );
        div()
            .track_focus(&self.focus)
            .on_key_down(cx.listener(Self::on_key))
            .size_full()
            .flex()
            .flex_col()
            .bg(rgb(0x1e1e1e))
            .text_color(rgb(0xe0e0e0))
            .text_sm()
            .child(
                div()
                    .flex()
                    .flex_row()
                    .gap_2()
                    .p_2()
                    .items_center()
                    .child(tab_button("格子 (G)", self.tab == Tab::Grid))
                    .child(tab_button("木 (T)", self.tab == Tab::Tree))
                    .child(div().text_xs().text_color(rgb(0x9e9e9e)).child(info)),
            )
            .child(
                div()
                    .px_2()
                    .pb_1()
                    .text_xs()
                    .text_color(rgb(0xbdbdbd))
                    .child(self.status.clone()),
            )
            .child(
                div()
                    .id("check-body")
                    .flex_1()
                    .min_h_0()
                    .drag_over::<ExternalPaths>(|style, _, _, _| style.bg(rgb(0x1b2a4a)))
                    .on_drop(cx.listener(Self::on_drop))
                    .map(|d| match self.tab {
                        Tab::Grid => d.child(self.grid.clone()),
                        Tab::Tree => d.child(self.tree.clone()),
                    }),
            )
    }
}

/// The small topmost window: only its place matters.
struct Mini {
    _remember: Option<gpui::Subscription>,
}

impl Render for Mini {
    fn render(&mut self, _: &mut Window, _: &mut Context<Self>) -> impl IntoElement {
        div()
            .size_full()
            .p_2()
            .bg(rgb(0x263238))
            .text_color(rgb(0xe0e0e0))
            .text_sm()
            .child("小窓（常に手前・位置を覚える）")
    }
}

pub fn run(opts: Options) {
    if let Err(e) = fake_data::ensure_thumbs() {
        eprintln!("[data] could not make the fake thumbnails: {e}");
        std::process::exit(1);
    }
    if let Err(e) = fake_data::ensure_explorer_folders() {
        eprintln!("[data] could not make the fake folders: {e}");
    }
    let Options {
        results,
        window_store,
        mini,
    } = opts;
    gpui_platform::application().run(move |cx: &mut App| {
        text_input::bind_keys(cx);
        let bounds = Bounds::centered(None, size(px(1280.), px(800.)), cx);
        let main = cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                titlebar: Some(TitlebarOptions {
                    title: Some(MAIN_TITLE.into()),
                    ..Default::default()
                }),
                ..Default::default()
            },
            move |window, cx| {
                let root = cx.new(|cx| Root::new(results, window, cx));
                root.update(cx, |r, cx| r.switch(Tab::Grid, window, cx));
                window.on_window_should_close(cx, |_, cx| {
                    cx.quit();
                    true
                });
                root
            },
        );
        main.detach_and_log_err(cx);
        if mini {
            let bounds = Bounds::centered(None, size(px(240.), px(160.)), cx);
            let store = WindowStore::new(window_store);
            let mini = cx.open_window(
                WindowOptions {
                    window_bounds: Some(WindowBounds::Windowed(bounds)),
                    titlebar: Some(TitlebarOptions {
                        title: Some(MINI_TITLE.into()),
                        ..Default::default()
                    }),
                    focus: false,
                    ..Default::default()
                },
                move |window, cx| {
                    cx.new(|cx| {
                        let (_, sub) = restore_and_remember(store, MINI_NAME, true, window, cx);
                        Mini { _remember: sub }
                    })
                },
            );
            mini.detach_and_log_err(cx);
        }
        cx.activate(true);
    });
}
