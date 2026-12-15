//! T9: can a test take a picture of a window drawn by the real Windows
//! renderer (Direct3D 11), without the window being on screen?
//!
//! Run with: cargo test snapshot -- --ignored --nocapture
//! Writes %TEMP%\pmm-m0\results\snapshot-tree.png (fake tree only).

use std::time::Duration;

use gpui::{Bounds, WindowBounds, WindowOptions, point, prelude::*, px, size};
use windows::Win32::UI::WindowsAndMessaging::{
    SWP_NOACTIVATE, SWP_NOSIZE, SWP_NOZORDER, SetWindowPos,
};

use crate::tree::Tree;

#[test]
#[ignore = "opens a real window off-screen; run on demand"]
fn snapshot_tree_with_the_real_renderer() {
    let out = crate::data::results_dir().join("snapshot-tree.png");
    let _ = std::fs::remove_file(&out);
    let out2 = out.clone();
    gpui_platform::application().run(move |cx| {
        crate::input::bind_keys(cx);
        let options = WindowOptions {
            // GPUI moves off-screen bounds back onto a monitor, and a hidden
            // window (show: false) renders a 1x1 image. So open it normally
            // and move it far off-screen before it is first shown.
            window_bounds: Some(WindowBounds::Windowed(Bounds {
                origin: point(px(40.), px(40.)),
                size: size(px(800.), px(500.)),
            })),
            focus: false,
            ..Default::default()
        };
        let task = cx.open_window(options, |window, cx| {
            if let Some(h) = crate::mini::hwnd_of(window) {
                let _ = unsafe {
                    SetWindowPos(h, None, -12000, -12000, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
                };
            }
            cx.new(|cx| Tree::new(false, cx))
        });
        let out = out2.clone();
        cx.spawn(async move |cx| {
            let handle = task.await.expect("open window");
            cx.background_executor()
                .timer(Duration::from_millis(500))
                .await;
            let result = handle.update(cx, |_, window, _| {
                eprintln!(
                    "window bounds {:?}, scale {}",
                    window.bounds(),
                    window.scale_factor()
                );
                window.render_to_image()
            });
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
