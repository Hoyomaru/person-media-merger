//! A picture of the tree drawn by the real Windows renderer (Direct3D 11), with the window off screen
//! (M1 plan, A6; M0 results 13, level 2). Not a pass/fail check: fonts and the GPU change the pixels.
//! Take it again after a large change to the screens and compare by eye.
//!
//! Run with: cargo test -p pmm-ui --test snapshot -- --ignored --nocapture
//! Writes %TEMP%\pmm-m1\snapshot-tree.png (a fake tree only), and snapshot-sort.png, snapshot-large.png (a file of it
//! shown large), snapshot-by-person.png (its folders person by person), snapshot-grabs.png, snapshot-grabs-together.png and
//! snapshot-search.png: 振り分け, 切り抜き and 検索 on a demo made in a temporary folder (it needs worker\.venv). The README's picture
//! (docs/images/sort.png) is snapshot-sort.png.

use std::time::Duration;

use gpui::{Bounds, WindowBounds, WindowOptions, point, prelude::*, px, size};
use pmm_ui::main_window::{MainWindow, Screen};
use pmm_ui::session::{self, Session, WorkerCommand};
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
    gpui_platform::application().run(move |cx| {
        pmm_ui::text_input::bind_keys(cx);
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
    let dir = std::env::temp_dir().join("pmm-m1");
    std::fs::create_dir_all(&dir).unwrap();
    let out = dir.join("snapshot-search.png");
    let out_sort = dir.join("snapshot-sort.png");
    let _ = std::fs::remove_file(&out);
    let _ = std::fs::remove_file(&out_sort);
    let (out2, sort2, demo2) = (out.clone(), out_sort.clone(), demo.clone());
    gpui_platform::application().run(move |cx| {
        pmm_ui::text_input::bind_keys(cx);
        let worker = WorkerCommand {
            program: exe.clone(),
            args: Vec::new(),
        };
        // not --dry-moves, so its band is not in the picture; nothing here moves a file
        let parts = session::open(&demo2.join("data"), false, Some(worker)).unwrap();
        let session = cx.new(|cx| Session::new(parts, cx));
        let options = WindowOptions {
            window_bounds: Some(WindowBounds::Windowed(Bounds {
                origin: point(px(40.), px(40.)),
                size: size(px(1120.), px(680.)),
            })),
            focus: false,
            ..Default::default()
        };
        let task = cx.open_window(options, move |window, cx| {
            pmm_ui::window::move_off_screen(window);
            cx.new(|cx| MainWindow::new(session, window, cx))
        });
        let (out, out_sort, demo) = (out2.clone(), sort2.clone(), demo2.clone());
        cx.spawn(async move |cx| {
            let handle = task.await.expect("open window");
            let timer = cx.background_executor().clone();
            let wait = |s| timer.timer(Duration::from_secs(s));
            handle
                .update(cx, |m, window, cx| {
                    m.show(Screen::Sort, window, cx);
                    m.sort.update(cx, |s, cx| s.step(true, cx));
                })
                .unwrap();
            wait(5).await;
            let img = handle
                .update(cx, |_, window, _| window.render_to_image())
                .unwrap()
                .unwrap();
            img.save(&out_sort).expect("save png");
            eprintln!("saved {}", out_sort.display());
            for name in ["large", "by-person", "grabs", "grabs-together"] {
                handle
                    .update(cx, |m, window, cx| match name {
                        "large" => m.sort.update(cx, |s, cx| s.toggle_large(cx)),
                        "by-person" => m.sort.update(cx, |s, cx| s.open_by_person(window, cx)),
                        "grabs" => m.show(Screen::Grabs, window, cx),
                        _ => m.grabs.update(cx, |g, cx| g.toggle_together(cx)),
                    })
                    .unwrap();
                wait(2).await;
                let img = handle
                    .update(cx, |_, window, _| window.render_to_image())
                    .unwrap()
                    .unwrap();
                let path = out_sort.with_file_name(format!("snapshot-{name}.png"));
                img.save(&path).expect("save png");
                eprintln!("saved {}", path.display());
            }
            let given = demo.join("nas\\人物別\\集合写真\\集合_0001.jpg");
            handle
                .update(cx, |m, window, cx| {
                    m.show(Screen::Search, window, cx);
                    m.search.update(cx, |s, cx| s.give_files(&[given], cx));
                })
                .unwrap();
            wait(8).await;
            handle
                .update(cx, |m, _, cx| m.search.update(cx, |s, cx| s.choose(0, cx)))
                .unwrap();
            wait(8).await;
            let img = handle
                .update(cx, |_, window, _| window.render_to_image())
                .unwrap()
                .unwrap();
            img.save(&out).expect("save png");
            eprintln!("saved {}", out.display());
            cx.update(|cx| cx.quit());
        })
        .detach();
    });
    let _ = std::fs::remove_dir_all(&demo);
    assert!(out.exists() && out_sort.exists(), "no snapshot was written");
}
