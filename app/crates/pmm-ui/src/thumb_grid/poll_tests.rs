//! The timer that takes finished thumbnails in.

use gpui::TestApp;

use super::*;

#[test]
fn the_timer_runs_only_while_thumbnails_are_to_come() {
    let mut app = TestApp::new();
    app.update(crate::theme::init);
    let mut win = app.open_window(|_, cx| {
        ThumbGrid::new(0, Arc::new(|_| PathBuf::from("no-such-file.jpg")), cx)
    });
    win.draw();
    win.read(|g, _| assert!(g.poll.is_none(), "nothing to load"));
    // twice: it starts again for the next files
    for ids in [vec![1, 2, 3], vec![4, 5]] {
        let n = ids.len();
        win.update(|g, _, cx| g.set_items(ids.clone(), vec![None; n], cx));
        win.draw();
        win.read(|g, _| assert!(g.poll.is_some()));
        let end = std::time::Instant::now() + Duration::from_secs(10);
        while win.read(|g, _| g.poll.is_some()) {
            assert!(std::time::Instant::now() < end, "it goes on");
            std::thread::sleep(Duration::from_millis(1));
            app.advance_clock(POLL);
            app.run_until_parked();
        }
        win.read(|g, _| {
            assert!(
                ids.iter().all(|i| g.missing.contains(i)),
                "all were taken in"
            )
        });
    }
}
