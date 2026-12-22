//! `pmm --data-dir DIR`: the app itself (M1 plan 1.15, 1.16). The main window and the watch window share one
//! session (design doc 6.3); closing the main window ends the app.
//!
//! `--dry-moves` plans moves without moving anything. `--worker EXE`
//! names pmm-worker; without it `worker\.venv\Scripts\pmm-worker.exe` is looked for above the executable and the
//! current folder: the repository's, or an install's (scripts\install_app.ps1, design doc 6.6). Window positions go to `%APPDATA%\pmm\window.json`, or `--window-store`.

use std::path::{Path, PathBuf};

use gpui::{
    App, Bounds, Context, TitlebarOptions, Window, WindowBounds, WindowOptions, div, prelude::*,
    px, size,
};
use pmm_ui::explorer_feed::ExplorerFeed;
use pmm_ui::main_window::{self, MainWindow};
use pmm_ui::session::{self, Session, WorkerCommand};
use pmm_ui::watch::{self, WatchWindow};
use pmm_ui::window::{WindowStore, restore_and_remember};
use pmm_ui::{text_input, theme};

pub struct Options {
    pub data_dir: PathBuf,
    pub dry_moves: bool,
    pub worker: Option<PathBuf>,
    pub window_store: Option<PathBuf>,
}

const WORKER_IN_REPO: &str = "worker\\.venv\\Scripts\\pmm-worker.exe";

/// pmm-worker in the repository, looked for above `start`.
fn worker_above(start: &Path) -> Option<PathBuf> {
    start
        .ancestors()
        .map(|d| d.join(WORKER_IN_REPO))
        .find(|p| p.is_file())
}

/// `pmm --data-dir DIR --run-all`: 「全部まとめて」 without a window (the nightly task), then exit with its code.
pub fn run_all(data_dir: &Path, worker: Option<PathBuf>) -> i32 {
    let Some(worker) = find_worker(worker) else {
        eprintln!("pmm-worker が見つかりません（--worker で場所を指定してください）");
        return 2;
    };
    match pmm_ui::headless::run_all(data_dir, &worker) {
        Ok(r) => r.exit_code(),
        Err(_) => 2,
    }
}

fn find_worker(given: Option<PathBuf>) -> Option<WorkerCommand> {
    let program = given.or_else(|| {
        let exe = std::env::current_exe().ok();
        exe.as_deref()
            .and_then(Path::parent)
            .and_then(worker_above)
            .or_else(|| {
                std::env::current_dir()
                    .ok()
                    .as_deref()
                    .and_then(worker_above)
            })
    })?;
    Some(WorkerCommand {
        program,
        args: Vec::new(),
    })
}

/// Shown instead of the app when the data_dir cannot be opened.
struct Failed {
    message: String,
}

impl Render for Failed {
    fn render(&mut self, _: &mut Window, _: &mut Context<Self>) -> impl IntoElement {
        div()
            .size_full()
            .p_4()
            .bg(theme::bg())
            .text_color(theme::bad())
            .child(self.message.clone())
    }
}

fn titled(title: &'static str, bounds: Bounds<gpui::Pixels>, focus: bool) -> WindowOptions {
    WindowOptions {
        window_bounds: Some(WindowBounds::Windowed(bounds)),
        titlebar: Some(TitlebarOptions {
            title: Some(title.into()),
            ..Default::default()
        }),
        focus,
        ..Default::default()
    }
}

pub fn run(opts: Options) {
    let worker = find_worker(opts.worker);
    let parts = session::open(&opts.data_dir, opts.dry_moves, worker);
    let store = opts
        .window_store
        .map(WindowStore::new)
        .or_else(WindowStore::in_app_data);
    gpui_platform::application().run(move |cx: &mut App| {
        text_input::bind_keys(cx);
        let parts = match parts {
            Ok(p) => p,
            Err(message) => {
                let bounds = Bounds::centered(None, size(px(640.), px(200.)), cx);
                let w = cx.open_window(titled(main_window::TITLE, bounds, true), |window, cx| {
                    window.on_window_should_close(cx, |_, cx| {
                        cx.quit();
                        true
                    });
                    cx.new(|_| Failed { message })
                });
                w.detach_and_log_err(cx);
                cx.activate(true);
                return;
            }
        };
        let session = cx.new(|cx| Session::new(parts, cx));

        let bounds = Bounds::centered(None, size(px(1100.), px(720.)), cx);
        let store_main = store.clone();
        let (s, closing) = (session.clone(), session.clone());
        let main = cx.open_window(
            titled(main_window::TITLE, bounds, true),
            move |window, cx| {
                let view = cx.new(|cx| {
                    let mut m = MainWindow::new(s, window, cx);
                    if let Some(store) = store_main {
                        let (_, sub) =
                            restore_and_remember(store, main_window::STORE_NAME, false, window, cx);
                        m.keep(sub);
                    }
                    m
                });
                window.on_window_should_close(cx, move |_, cx| {
                    let close = closing.update(cx, |s, cx| s.may_close(cx));
                    if close {
                        cx.quit();
                    }
                    close
                });
                view
            },
        );
        main.detach_and_log_err(cx);

        let bounds = Bounds::centered(None, size(px(watch::SIZE.0), px(watch::SIZE.1)), cx);
        let s = session.clone();
        let mini = cx.open_window(titled(watch::TITLE, bounds, false), move |window, cx| {
            cx.new(|cx| {
                let mut w = WatchWindow::new(s, Some(ExplorerFeed::start()), cx);
                w.focus_when_active(window, cx);
                if let Some(store) = store {
                    let (_, sub) = restore_and_remember(store, watch::STORE_NAME, true, window, cx);
                    w.keep(sub);
                }
                w
            })
        });
        mini.detach_and_log_err(cx);
        cx.activate(true);
    });
}
