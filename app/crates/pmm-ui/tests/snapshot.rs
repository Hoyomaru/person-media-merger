//! A picture of the tree drawn by the real Windows renderer (Direct3D 11), with the window off screen
//! (M1 plan, A6; M0 results 13, level 2). Not a pass/fail check: fonts and the GPU change the pixels.
//! Take it again after a large change to the screens and compare by eye.
//!
//! Run with: cargo test -p pmm-ui --test snapshot -- --ignored --nocapture
//! Writes %TEMP%\pmm-m1\snapshot-tree.png (a fake tree only), and one picture of every screen on a demo made in a
//! temporary folder (it needs worker\.venv): snapshot-sort.png, those of [`SCREENS`], and snapshot-search.png. The
//! README's picture (docs/images/sort.png) is snapshot-sort.png.
//!
//! `PMM_SNAPSHOT_SIZE=935x756` draws the screens in a window of that size, `PMM_SNAPSHOT_DIR` writes them elsewhere,
//! `PMM_SNAPSHOT_ONLY=people,pairs` takes only those (and goes through what they need first): 5 to 10 seconds for one
//! instead of 35 for all. What the pictures before would have left is not there: the last message, a moved file.

use std::time::{Duration, Instant};

use gpui::{
    App, AsyncApp, Bounds, Context, Keystroke, Window, WindowBounds, WindowHandle, WindowOptions,
    point, prelude::*, px, size,
};
use image::RgbaImage;
use pmm_ui::main_window::{MainWindow, Screen};
use pmm_ui::session::{self, Session, WorkerCommand};
use pmm_ui::theme::Assets;
use pmm_ui::tree::{Tree, TreeNode};

fn fake_nodes() -> Vec<TreeNode> {
    let mut n = vec![TreeNode::new("作り物", None)];
    for (i, name) in ["人物別", "退避", "Pre"].into_iter().enumerate() {
        n.push(TreeNode::new(name, Some(0)).with_detail(format!("{} 件", (i + 1) * 120)));
    }
    for name in [
        "山田 花子 😀",
        "か\u{3099}くと",
        "👨\u{200D}👩\u{200D}👧 家族",
    ] {
        n.push(TreeNode::new(name, Some(1)).with_detail("12 件"));
    }
    n
}

#[test]
#[ignore = "opens a real window off screen; run on demand"]
fn snapshot_tree_with_the_real_renderer() {
    let dir = std::env::temp_dir().join("pmm-m1");
    std::fs::create_dir_all(&dir).unwrap();
    let out = dir.join("snapshot-tree.png");
    let _ = std::fs::remove_file(&out);
    let out2 = out.clone();
    gpui_platform::application()
        .with_assets(Assets)
        .run(move |cx| {
            pmm_ui::theme::init(cx);
            let options = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(Bounds {
                    origin: point(px(40.), px(40.)),
                    size: size(px(600.), px(300.)),
                })),
                focus: false,
                ..Default::default()
            };
            let task = cx.open_window(options, |window, cx| {
                pmm_ui::window::move_off_screen(window);
                cx.new(|cx| {
                    let mut tree = Tree::new(fake_nodes(), cx);
                    // Open 人物別 so the nested rows are in the picture.
                    tree.open_all(cx);
                    tree
                })
            });
            let out = out2.clone();
            cx.spawn(async move |cx| {
                let handle = task.await.expect("open window");
                cx.background_executor()
                    .timer(Duration::from_millis(500))
                    .await;
                let result = handle.update(cx, |_, window, _| window.render_to_image());
                match result {
                    Ok(Ok(img)) => {
                        img.save(&out).expect("save png");
                        eprintln!("saved {} ({}x{})", out.display(), img.width(), img.height());
                    }
                    Ok(Err(e)) => eprintln!("render_to_image failed: {e:#}"),
                    Err(e) => eprintln!("window update failed: {e:#}"),
                }
                cx.update(|cx| cx.quit());
            })
            .detach();
        });
    assert!(out.exists(), "no snapshot was written");
}

/// The pictures after snapshot-sort.png, in the order they are taken.
const SCREENS: [&str; 15] = [
    "chosen",
    "large",
    "by-person",
    "top",
    "people",
    "rename",
    "same",
    "roles",
    "pairs",
    "outliers",
    "grabs",
    "grabs-together",
    "search-empty",
    "record",
    "process",
];

/// The pictures that show what the one before left there: the ones to go through first.
fn needs(name: &str) -> &'static [&'static str] {
    match name {
        "top" => &["by-person"],
        "rename" => &["people"],
        "same" => &["people", "rename"],
        "grabs-together" => &["grabs"],
        _ => &[],
    }
}

/// `PMM_SNAPSHOT_ONLY`: the pictures to take. All of them when it is not given.
fn wanted() -> Vec<String> {
    let all = || ["sort"].into_iter().chain(SCREENS).chain(["search"]);
    let given = std::env::var("PMM_SNAPSHOT_ONLY").unwrap_or_default();
    let names: Vec<String> = given
        .split(',')
        .map(str::trim)
        .filter(|n| !n.is_empty())
        .map(str::to_owned)
        .collect();
    for n in &names {
        assert!(
            all().any(|a| a == n),
            "PMM_SNAPSHOT_ONLY: no picture is named {n}; there are {}",
            all().collect::<Vec<_>>().join(", ")
        );
    }
    if names.is_empty() {
        all().map(str::to_owned).collect()
    } else {
        names
    }
}

/// A picture that stays the same this long is finished: what is read, loaded and moved for it has come.
const STILL: Duration = Duration::from_secs(1);

/// Waits until `ready` and the window has stayed the same for [`STILL`], but no longer than `most` seconds; gives what
/// it shows then.
async fn settled(
    window: WindowHandle<MainWindow>,
    most: u64,
    ready: impl Fn(&MainWindow, &App) -> bool,
    cx: &mut AsyncApp,
) -> RgbaImage {
    let timer = cx.background_executor().clone();
    let end = Instant::now() + Duration::from_secs(most);
    let mut last: Option<(RgbaImage, Instant)> = None;
    loop {
        timer.timer(Duration::from_millis(100)).await;
        let (now, ready) = window
            .update(cx, |m, w, cx| (w.render_to_image().unwrap(), ready(m, cx)))
            .unwrap();
        let since = match last {
            Some((before, since)) if ready && before == now => since,
            _ => Instant::now(),
        };
        if since.elapsed() >= STILL {
            return now;
        }
        if Instant::now() >= end {
            eprintln!("still changing after {most} s");
            return now;
        }
        last = Some((now, since));
    }
}

/// Presses a key once the main window is no longer borrowed. (The text an input has selected is only coloured in the
/// window in front, so not in these pictures.)
fn press(key: &'static str, window: &mut Window, cx: &mut Context<MainWindow>) {
    window.defer(cx, move |window, cx| {
        window.dispatch_keystroke(Keystroke::parse(key).unwrap(), cx);
    });
}

/// Brings the main window to what the picture `name` shows.
fn go_to(name: &str, m: &mut MainWindow, window: &mut Window, cx: &mut Context<MainWindow>) {
    match name {
        "chosen" => m.sort.update(cx, |s, cx| s.select_all(cx)),
        "large" => m.sort.update(cx, |s, cx| {
            s.select_all(cx);
            s.toggle_large(cx)
        }),
        "by-person" => m.sort.update(cx, |s, cx| s.open_by_person(window, cx)),
        // no folder is chosen, as when the app has just been opened
        "top" => {
            m.sort
                .update(cx, |s, cx| s.tree.update(cx, |t, cx| t.reveal(0, cx)));
            // `Esc` closes by-person
            press("escape", window, cx);
        }
        "people" => {
            m.show(Screen::People, window, cx);
            m.people.update(cx, |p, cx| p.select(1, cx));
        }
        // the input with a name in it, and the one over a list
        "rename" => press("f2", window, cx),
        "same" => {
            m.people.update(cx, |p, cx| p.same(window, cx));
            press("down", window, cx);
        }
        "roles" => {
            m.show(Screen::Roles, window, cx);
            m.roles
                .update(cx, |r, cx| r.tree.update(cx, |t, cx| t.open_all(cx)));
        }
        "pairs" => m.show(Screen::Pairs, window, cx),
        // the screen is there already, with its files read (see the loop below)
        "outliers" => m.outliers.update(cx, |o, cx| o.step_file(1, cx)),
        "grabs" => m.show(Screen::Grabs, window, cx),
        "grabs-together" => m.grabs.update(cx, |g, cx| g.toggle_together(cx)),
        "search-empty" => m.show(Screen::Search, window, cx),
        "record" => m.show(Screen::Record, window, cx),
        "process" => m.show(Screen::Process, window, cx),
        _ => unreachable!("{name}"),
    }
}

/// `PMM_SNAPSHOT_SIZE`, or the size the README's picture has.
fn window_size() -> (f32, f32) {
    let given = std::env::var("PMM_SNAPSHOT_SIZE").ok();
    let given = given.as_deref().and_then(|s| s.split_once('x'));
    given.map_or((1120., 680.), |(w, h)| {
        (w.parse().unwrap(), h.parse().unwrap())
    })
}

#[test]
#[ignore = "opens a real window off screen; run on demand"]
fn snapshot_screens_on_a_demo() {
    let exe = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("..\\..\\..\\worker\\.venv\\Scripts\\pmm-worker.exe");
    let demo = std::env::temp_dir().join(format!("pmm-snapshot-demo-{}", std::process::id()));
    std::fs::create_dir_all(&demo).unwrap();
    let made = std::process::Command::new(&exe)
        .args(["demo", "--to"])
        .arg(&demo)
        .output()
        .unwrap();
    assert!(made.status.success());
    let dir = std::env::var_os("PMM_SNAPSHOT_DIR").map_or_else(
        || std::env::temp_dir().join("pmm-m1"),
        std::path::PathBuf::from,
    );
    std::fs::create_dir_all(&dir).unwrap();
    let wanted = wanted();
    let files: Vec<_> = wanted
        .iter()
        .map(|n| dir.join(format!("snapshot-{n}.png")))
        .collect();
    for f in &files {
        let _ = std::fs::remove_file(f);
    }
    let demo2 = demo.clone();
    gpui_platform::application()
        .with_assets(Assets)
        .run(move |cx| {
            pmm_ui::theme::init(cx);
            let worker = WorkerCommand {
                program: exe.clone(),
                args: Vec::new(),
            };
            // not --dry-moves, so its band is not in the picture; only the demo's files move
            let parts = session::open(&demo2.join("data"), false, Some(worker)).unwrap();
            let session = cx.new(|cx| Session::new(parts, cx));
            let (w, h) = window_size();
            let options = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(Bounds {
                    origin: point(px(40.), px(40.)),
                    size: size(px(w), px(h)),
                })),
                focus: false,
                ..Default::default()
            };
            let task = cx.open_window(options, move |window, cx| {
                pmm_ui::window::move_off_screen(window);
                cx.new(|cx| MainWindow::new(session, window, cx))
            });
            let (dir, demo) = (dir.clone(), demo2.clone());
            cx.spawn(async move |cx| {
                let handle = task.await.expect("open window");
                let any = |_: &MainWindow, _: &App| true;
                let answered = |m: &MainWindow, cx: &App| m.search.read(cx).doing().is_none();
                let take = |name: &str| wanted.iter().any(|w| w == name);
                let save = |name: &str, img: RgbaImage| {
                    if !take(name) {
                        return;
                    }
                    let path = dir.join(format!("snapshot-{name}.png"));
                    img.save(&path).expect("save png");
                    eprintln!("saved {}", path.display());
                };
                let next_folder = |cx: &mut AsyncApp| {
                    handle
                        .update(cx, |m, window, cx| {
                            m.show(Screen::Sort, window, cx);
                            m.sort.update(cx, |s, cx| s.step(true, cx));
                        })
                        .unwrap();
                };
                next_folder(cx);
                save("sort", settled(handle, 15, any, cx).await);
                for name in SCREENS {
                    if !take(name) && !wanted.iter().any(|w| needs(w).contains(&name)) {
                        continue;
                    }
                    if name == "outliers" {
                        // the key chooses a file only once they are read
                        handle
                            .update(cx, |m, window, cx| m.show(Screen::Outliers, window, cx))
                            .unwrap();
                        settled(handle, 10, any, cx).await;
                    }
                    if name == "record" {
                        // an operation taken back, and one still in effect
                        for undo in [true, false] {
                            next_folder(cx);
                            settled(handle, 10, any, cx).await;
                            handle
                                .update(cx, |m, _, cx| m.sort.update(cx, |s, cx| s.move_to(0, cx)))
                                .unwrap();
                            settled(handle, 10, any, cx).await;
                            if undo {
                                handle
                                    .update(cx, |m, _, cx| {
                                        m.sort.update(cx, |s, cx| s.undo_last(cx))
                                    })
                                    .unwrap();
                                settled(handle, 10, any, cx).await;
                            }
                        }
                    }
                    handle
                        .update(cx, |m, window, cx| go_to(name, m, window, cx))
                        .unwrap();
                    save(name, settled(handle, 10, any, cx).await);
                }
                if !take("search") {
                    return cx.update(|cx| cx.quit());
                }
                let given = demo.join("nas\\人物別\\集合写真\\集合_0001.jpg");
                handle
                    .update(cx, |m, window, cx| {
                        m.show(Screen::Search, window, cx);
                        m.search.update(cx, |s, cx| s.give_files(&[given], cx));
                    })
                    .unwrap();
                settled(handle, 60, answered, cx).await;
                handle
                    .update(cx, |m, _, cx| m.search.update(cx, |s, cx| s.choose(0, cx)))
                    .unwrap();
                save("search", settled(handle, 60, answered, cx).await);
                cx.update(|cx| cx.quit());
            })
            .detach();
        });
    let _ = std::fs::remove_dir_all(&demo);
    for f in &files {
        assert!(f.exists(), "{} was not written", f.display());
    }
}
