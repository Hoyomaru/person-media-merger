//! M0 spike: is GPUI usable for the pmm rewrite? (docs/rewrite-m0-plan.md)
//!
//! Usage:
//!   m0-gpui                      main window (grid + tree) and the topmost mini window
//!   m0-gpui --bench grid         T2 benchmark, writes %TEMP%\pmm-m0\results\grid.jsonl, then quits
//!   m0-gpui --bench tree         T3 benchmark, writes %TEMP%\pmm-m0\results\tree.jsonl, then quits
//!   m0-gpui --mini popup|none    mini window as WindowKind::PopUp, or no mini window
//!   m0-gpui --gen-only           only generate the fake thumbnails
//!   m0-gpui --print-mem          print working set / private bytes every second
//!
//! Env: M0_AUTO_SECS (autoscroll length, default 10), M0_FIRST_LEVEL (bench start level 0..4)

mod data;
mod grid;
mod mini;
mod stats;
mod tree;

use gpui::{
    App, Bounds, Context, Entity, FocusHandle, Focusable, KeyDownEvent, TitlebarOptions, Window,
    WindowBounds, WindowOptions, div, prelude::*, px, rgb, size,
};

use grid::Grid;
use tree::Tree;

#[derive(Clone, Copy, PartialEq)]
enum Tab {
    Grid,
    Tree,
}

struct Root {
    tab: Tab,
    grid: Entity<Grid>,
    tree: Entity<Tree>,
    focus: FocusHandle,
}

impl Root {
    fn on_key(&mut self, ev: &KeyDownEvent, window: &mut Window, cx: &mut Context<Self>) {
        if ev.keystroke.modifiers.control || ev.keystroke.modifiers.alt {
            return;
        }
        let tab = match ev.keystroke.key.as_str() {
            "g" => Tab::Grid,
            "t" => Tab::Tree,
            _ => return,
        };
        self.switch(tab, window, cx);
    }

    fn switch(&mut self, tab: Tab, window: &mut Window, cx: &mut Context<Self>) {
        self.tab = tab;
        match tab {
            Tab::Grid => window.focus(&self.grid.focus_handle(cx), cx),
            Tab::Tree => window.focus(&self.tree.focus_handle(cx), cx),
        }
        cx.notify();
    }
}

impl Focusable for Root {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus.clone()
    }
}

impl Render for Root {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        // The info line reads child state, so keep refreshing while visible.
        window.request_animation_frame();
        let info = match self.tab {
            Tab::Grid => self.grid.read(cx).info(),
            Tab::Tree => self.tree.read(cx).info(),
        };
        let mem = format!(
            "作業セット {}MB / 確保 {}MB",
            stats::mb(stats::WORKING_SET.load(std::sync::atomic::Ordering::Relaxed)),
            stats::mb(stats::PRIVATE_BYTES.load(std::sync::atomic::Ordering::Relaxed)),
        );
        let tab_button = |label: &'static str, active: bool| {
            div()
                .px_3()
                .py_1()
                .rounded_md()
                .bg(if active { rgb(0x3d5afe) } else { rgb(0x333333) })
                .child(label)
        };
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
                    .child(div().text_xs().text_color(rgb(0x9e9e9e)).child(mem)),
            )
            .child(
                div()
                    .px_2()
                    .pb_1()
                    .text_xs()
                    .text_color(rgb(0xbdbdbd))
                    .child(info),
            )
            .child(div().flex_1().min_h_0().map(|d| match self.tab {
                Tab::Grid => d.child(self.grid.clone()),
                Tab::Tree => d.child(self.tree.clone()),
            }))
    }
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let arg_after = |flag: &str| {
        args.iter()
            .position(|a| a == flag)
            .and_then(|i| args.get(i + 1).cloned())
    };
    let bench = arg_after("--bench");
    let mini_mode = arg_after("--mini").unwrap_or_else(|| {
        if bench.is_some() { "none".into() } else { "normal".into() }
    });

    if let Err(e) = data::ensure_thumbs() {
        eprintln!("[data] failed: {e}");
        std::process::exit(1);
    }
    if args.iter().any(|a| a == "--gen-only") {
        return;
    }
    stats::start_memory_thread(args.iter().any(|a| a == "--print-mem"));

    gpui_platform::application().run(move |cx: &mut App| {
        let bounds = Bounds::centered(None, size(px(1280.), px(800.)), cx);
        let bench_grid = bench.as_deref() == Some("grid");
        let bench_tree = bench.as_deref() == Some("tree");
        let window = cx
            .open_window(
                WindowOptions {
                    window_bounds: Some(WindowBounds::Windowed(bounds)),
                    titlebar: Some(TitlebarOptions {
                        title: Some("pmm M0 (GPUI)".into()),
                        ..Default::default()
                    }),
                    // Measure raw capability: don't throttle frames when unfocused.
                    inactive_frame_interval: None,
                    ..Default::default()
                },
                move |window, cx| {
                    let grid = cx.new(|cx| Grid::new(bench_grid, cx));
                    let tree = cx.new(|cx| Tree::new(bench_tree, cx));
                    let root = cx.new(|cx| Root {
                        tab: if bench_tree { Tab::Tree } else { Tab::Grid },
                        grid,
                        tree,
                        focus: cx.focus_handle(),
                    });
                    root.update(cx, |r, cx| {
                        let tab = r.tab;
                        r.switch(tab, window, cx);
                    });
                    if bench_tree {
                        let tree = root.read(cx).tree.clone();
                        window.on_next_frame(move |window, cx| {
                            tree.update(cx, |t, cx| t.start_bench(window, cx));
                        });
                    }
                    window.on_window_should_close(cx, |_, cx| {
                        cx.quit();
                        true
                    });
                    root
                },
            );
        window.detach_and_log_err(cx);
        match mini_mode.as_str() {
            "none" => {}
            "popup" => mini::open(true, cx),
            _ => mini::open(false, cx),
        }
        cx.activate(true);
    });
}
