//! A picture of the tree drawn by the real Windows renderer (Direct3D 11), with the window off screen
//! (M1 plan, A6; M0 results 13, level 2). Not a pass/fail check: fonts and the GPU change the pixels.
//! Take it again after a large change to the screens and compare by eye.
//!
//! Run with: cargo test -p pmm-ui --test snapshot -- --ignored --nocapture
//! Writes %TEMP%\pmm-m1\snapshot-tree.png (a fake tree only).

use std::time::Duration;

use gpui::{Bounds, WindowBounds, WindowOptions, point, prelude::*, px, size};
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
