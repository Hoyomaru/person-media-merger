//! TestApp tests of the M1 screens (M1 plan 1.16: at least one per screen), on the made-up data_dir of
//! `test_support`. The moves are real, inside that temporary folder.

use gpui::{
    AppContext, ClipboardItem, Entity, ExternalPaths, FileDropEvent, Focusable, Image, ImageFormat,
    KeyDownEvent, Keystroke, MouseButton, TestApp, TestAppWindow, point, px,
};
use pmm_shell::{Reading, Unsure};

use crate::faces::FaceCache;
use crate::main_window::{MainWindow, Screen};
use crate::picker::Picker;
use crate::process::{ProcessScreen, chain_line};
use crate::record::RecordScreen;
use crate::roles::RolesScreen;
use crate::session::{ChainState, JobKind, Session, WorkerCommand};
use crate::sort::SortScreen;
use crate::test_support::{self, Temp};
use crate::theme;
use crate::thumb_grid::GridEvent;
use crate::watch::WatchWindow;

fn session(app: &mut TestApp, name: &str) -> (Temp, Entity<Session>) {
    let (t, parts) = test_support::make(name);
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    (t, s)
}

fn watch(app: &mut TestApp, s: &Entity<Session>, t: &Temp) -> TestAppWindow<WatchWindow> {
    let s = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let w = WatchWindow::new(s, None, cx);
        window.focus(&w.focus_handle(cx), cx);
        w
    });
    let folder = t.nas().join("Pre").join("撮影").display().to_string();
    win.update(|w, _, cx| {
        w.set_reading(
            Some(Reading {
                folder: Some(folder),
                ..Reading::default()
            }),
            cx,
        )
    });
    win.draw();
    win
}

#[test]
fn the_watch_window_moves_to_a_candidate_and_takes_it_back() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "watch");
    let mut win = watch(&mut app, &s, &t);
    let shoot = t.nas().join("Pre").join("撮影");
    let dest = t.nas().join("人物別").join("山田");
    win.read(|w, cx| {
        let v = w.view();
        assert_eq!(v.title, "撮影");
        assert_eq!(v.files, [1, 2]);
        assert_eq!(
            s.read(cx).index.person(v.cands[0].person).unwrap().name,
            "山田"
        );
    });

    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(
        dest.join("a.jpg").is_file()
            && dest.join("a.jpg.xmp").is_file()
            && dest.join("b.jpg").is_file()
    );
    assert!(
        !shoot.exists(),
        "the emptied folder is cleaned up (Thumbs.db is retreated)"
    );
    let batch = app.read(|cx| {
        let s = s.read(cx);
        assert!(s.note.as_ref().unwrap().text.contains("2 件移しました"));
        s.undo_offer()
    });
    assert_eq!(batch, Some(1));

    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(
        shoot.join("a.jpg").is_file()
            && shoot.join("a.jpg.xmp").is_file()
            && shoot.join("b.jpg").is_file()
    );
    assert!(!dest.join("a.jpg").exists());
}

#[test]
fn ctrl_z_takes_the_move_back_after_the_offer_is_gone() {
    // the owner checks the move in Explorer first, which takes longer than 「元に戻す」 stays
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "undo-late");
    let mut win = watch(&mut app, &s, &t);
    let shoot = t.nas().join("Pre").join("撮影");
    let dest = t.nas().join("人物別").join("山田");
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(dest.join("a.jpg").is_file());
    app.update(|cx| s.update(cx, |s, _| s.note = None));
    assert_eq!(app.read(|cx| s.read(cx).undo_offer()), None);

    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(shoot.join("a.jpg").is_file() && shoot.join("b.jpg").is_file());
    assert!(!dest.join("a.jpg").exists());
    app.read(|cx| {
        let n = s.read(cx).note.as_ref().unwrap();
        assert!(n.text.starts_with("操作 1 を戻しました"), "{}", n.text);
    });

    // nothing left in effect: says so, moves nothing
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    app.read(|cx| {
        assert_eq!(
            s.read(cx).note.as_ref().unwrap().text,
            "戻すものがありません"
        )
    });
}

/// Each whole read takes about a second on a large database, one after another: those nobody needs are not made.
#[test]
fn of_the_reads_that_wait_only_the_newest_is_made() {
    let (t, parts) = test_support::make("reads");
    let mut app = TestApp::new();
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let everyone = app.update(|cx| cx.new(|cx| crate::everyone::Everyone::new(s.clone(), cx)));
    let taken = |app: &TestApp| app.read(|cx| (s.read(cx).generation, everyone.read(cx).version));
    assert_eq!(taken(&app), (0, 0));

    app.update(|cx| s.update(cx, |s, cx| (0..3).for_each(|_| s.reload(cx))));
    app.run_until_parked();
    assert_eq!(taken(&app), (1, 0));

    // everyone: asked for when it is shown, and again by a change before the first was read
    app.update(|cx| {
        everyone.update(cx, |e, cx| e.set_shown(true, cx));
        s.update(cx, |s, cx| {
            s.generation += 1;
            cx.notify();
        });
    });
    app.run_until_parked();
    assert_eq!(taken(&app), (2, 1));
    app.read(|cx| {
        let e = everyone.read(cx);
        assert!(!e.loading && !e.roster.people.is_empty());
    });

    // a change by someone else is still seen, once
    let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    pmm_db::bump_data_version(&c).unwrap();
    for _ in 0..3 {
        app.advance_clock(crate::session::DATA_POLL);
        app.run_until_parked();
    }
    assert_eq!(taken(&app), (3, 2));
}

#[test]
fn opening_backs_up_the_database_and_says_so_when_it_cannot() {
    let (t, parts) = test_support::make("backup");
    assert_eq!(parts.backup_error, None);
    let backups = t.data().join("backups");
    assert_eq!(std::fs::read_dir(&backups).unwrap().count(), 1);
    drop(parts);
    // open past midnight: the new day's is made too
    let parts = crate::session::open(&t.data(), false, None).unwrap();
    let mut app = TestApp::new();
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    app.advance_clock(crate::session::DATA_POLL);
    app.run_until_parked();
    for f in std::fs::read_dir(&backups).unwrap() {
        std::fs::rename(f.unwrap().path(), backups.join("pmm-20260101.sqlite")).unwrap();
    }
    app.advance_clock(crate::session::DATA_POLL);
    app.run_until_parked();
    assert_eq!(
        std::fs::read_dir(&backups).unwrap().count(),
        1,
        "made today"
    );
    app.update(|cx| s.update(cx, |s, _| s.new_day()));
    app.advance_clock(crate::session::DATA_POLL);
    app.run_until_parked();
    assert_eq!(std::fs::read_dir(&backups).unwrap().count(), 2);
    drop((s, app));
    // a file where the folder goes: the app opens all the same, and says why on the line at the bottom
    std::fs::remove_dir_all(&backups).unwrap();
    std::fs::write(&backups, b"x").unwrap();
    let parts = crate::session::open(&t.data(), false, None).unwrap();
    let why = parts.backup_error.clone().unwrap();
    assert!(why.starts_with("DB のバックアップを書けません"), "{why}");
    let mut app = TestApp::new();
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    app.read(|cx| {
        let note = s.read(cx).note.clone().unwrap();
        assert!(note.error && note.batch.is_none() && note.text == why);
    });
}

#[test]
fn the_app_stays_open_while_files_are_being_put_back() {
    let mut app = TestApp::new();
    let (_t, s) = session(&mut app, "may-close");
    app.update(|cx| {
        s.update(cx, |s, cx| {
            assert!(s.may_close(cx));
            s.undo(1, cx);
            assert!(!s.may_close(cx));
            assert!(s.note.as_ref().unwrap().text.contains("途中"));
        });
    });
    app.run_until_parked();
    app.update(|cx| s.update(cx, |s, cx| assert!(s.may_close(cx))));
}

#[test]
fn run_all_without_a_window_runs_every_step_and_logs_them() {
    let (t, parts) = test_support::make("run-all");
    drop(parts);
    let worker = test_support::fake_worker(&t);
    let got = crate::headless::run_all(&t.data(), &worker).unwrap();
    assert_eq!(got, crate::headless::RunAll::Done);
    assert_eq!(got.exit_code(), 0);
    assert_eq!(
        test_support::fake_ran(&t),
        [
            "scan",
            "analyze",
            "folder-stats",
            "match-people",
            "framegrab"
        ]
    );
    let data = t.data().display().to_string();
    // as from the window: the scene candidates too (they would be dropped otherwise), and the search itself
    let args = test_support::fake_args(&t);
    assert_eq!(args[3], format!("match-people --data-dir {data} --scene"));
    assert_eq!(args[4], format!("framegrab --data-dir {data}"));
    assert!(
        args[..3]
            .iter()
            .all(|a| a.ends_with(&format!("--data-dir {data}")))
    );
    let log = std::fs::read_to_string(crate::headless::log_path(&t.data())).unwrap();
    assert!(log.contains("全部まとめて: 始めます"), "{log}");
    assert!(log.contains("人物の同期: 人物を 0 人作り"), "{log}");
    assert!(log.contains("全部まとめて: 終わりました"), "{log}");
}

#[test]
fn run_all_without_a_window_stops_at_a_step_that_fails() {
    let (t, parts) = test_support::make("run-all-fail");
    drop(parts);
    let worker = test_support::fake_worker(&t);
    std::fs::write(t.0.join("fail-analyze"), b"").unwrap();
    let got = crate::headless::run_all(&t.data(), &worker).unwrap();
    let label = JobKind::Analyze.label();
    assert_eq!(
        got,
        crate::headless::RunAll::Stopped(format!("{label}で止まりました（失敗しました）"))
    );
    assert_eq!(got.exit_code(), 1);
    assert_eq!(test_support::fake_ran(&t), ["scan", "analyze"]);
    // no such data_dir: it cannot start
    assert!(crate::headless::run_all(&t.0.join("none"), &worker).is_err());
    // nor with settings the app would refuse
    let toml = t.data().join("pmm.toml");
    let text = std::fs::read_to_string(&toml).unwrap();
    std::fs::write(&toml, format!("{text}\n[analysis]\nio_treads = 4\n")).unwrap();
    let why = crate::headless::run_all(&t.data(), &worker).unwrap_err();
    assert!(why.contains("io_treads"), "{why}");
    assert_eq!(test_support::fake_ran(&t), ["scan", "analyze"]);
}

/// The fake worker's scan ends well, but Pre did not answer.
fn pre_does_not_answer(t: &Temp) {
    let line =
        r#"{"v":1,"t":"result","ts":"2026-12-16T10:00:00.000","new":0,"unreachable":["Pre"]}"#;
    std::fs::write(t.0.join("result-scan"), format!("{line}\r\n")).unwrap();
}

#[test]
fn a_scan_that_did_not_reach_a_root_stops_the_rest() {
    let (t, parts) = test_support::make("run-all-unreached");
    drop(parts);
    let worker = test_support::fake_worker(&t);
    pre_does_not_answer(&t);
    let got = crate::headless::run_all(&t.data(), &worker).unwrap();
    let why = "走査で止まりました（NAS に届きません: Pre）";
    assert_eq!(got, crate::headless::RunAll::Unreached(why.into()));
    assert_eq!(got.exit_code(), 3);
    assert_eq!(test_support::fake_ran(&t), ["scan"]);
    let log = std::fs::read_to_string(crate::headless::log_path(&t.data())).unwrap();
    assert!(log.contains(why), "{log}");

    // from the window as well
    let mut app = TestApp::new();
    let (t, s, mut win) = process_on_fake(&mut app, "all-unreached");
    pre_does_not_answer(&t);
    win.simulate_keystrokes("a");
    until(&mut app, "the chain stops", |app| {
        app.read(|cx| !s.read(cx).chain.as_ref().unwrap().running())
    });
    assert_eq!(test_support::fake_ran(&t), ["scan"]);
    let state = app.read(|cx| s.read(cx).chain.clone().unwrap().state);
    assert_eq!(state, ChainState::Stopped(why.into()));
}

#[test]
fn a_night_that_can_write_or_analyse_nothing_stops_and_says_so() {
    let (t, parts) = test_support::make("run-all-full");
    drop(parts);
    let worker = test_support::fake_worker(&t);
    let log = || std::fs::read_to_string(crate::headless::log_path(&t.data())).unwrap();
    std::fs::write(t.0.join("full-analyze"), "").unwrap();
    let got = crate::headless::run_all(&t.data(), &worker).unwrap();
    let why = "解析で止まりました（ディスクに書けません。空きを確かめてください）";
    assert_eq!(got, crate::headless::RunAll::CannotWrite(why.into()));
    assert_eq!((got.exit_code(), log().contains(why)), (7, true));
    std::fs::remove_file(t.0.join("full-analyze")).unwrap();

    // the night of 2026-12-25: every file put off, and the reasons were nowhere
    let say = |retried: u32| {
        let ts = "2026-12-16T10:00:00.000";
        let item = |id: u32, m: &str| {
            format!(
                r#"{{"v":1,"t":"item","ts":"{ts}","level":"warn","file_id":{id},"path":"x","message":"{m}","retry":true}}"#
            )
        };
        let lines = [
            item(1, "write failed: full"),
            item(2, "read failed"),
            item(3, "write failed: full"),
            format!(
                r#"{{"v":1,"t":"result","ts":"{ts}","done":0,"errors":1,"retried":{retried}}}"#
            ),
        ];
        std::fs::write(t.0.join("result-analyze"), lines.join("\r\n") + "\r\n").unwrap();
    };
    say(9469);
    let got = crate::headless::run_all(&t.data(), &worker).unwrap();
    let why = "解析で止まりました（9469 件とも解析できず、次に持ち越しました）";
    assert_eq!(got, crate::headless::RunAll::Stopped(why.into()));
    let text = log();
    let at = |line: &str| text.find(line).unwrap_or_else(|| panic!("{line}: {text}"));
    assert!(at("write failed: full × 2") < at("read failed × 1"));
    // a few files that could not be read do not hold the rest up
    say(3);
    let got = crate::headless::run_all(&t.data(), &worker).unwrap();
    assert_eq!(got, crate::headless::RunAll::Done);

    // from the window as well
    let mut app = TestApp::new();
    let (t, s, mut win) = process_on_fake(&mut app, "all-full");
    std::fs::write(t.0.join("full-analyze"), "").unwrap();
    win.simulate_keystrokes("a");
    until(&mut app, "the chain stops", |app| {
        app.read(|cx| !s.read(cx).chain.as_ref().unwrap().running())
    });
    let state = app.read(|cx| s.read(cx).chain.clone().unwrap().state);
    let ChainState::Stopped(why) = state else {
        panic!("{state:?}")
    };
    assert!(why.contains("空きを確かめてください"), "{why}");
}

#[test]
fn nothing_moves_while_another_process_scans() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "other-scan");
    let shoot = t.nas().join("Pre").join("撮影");
    app.update(theme::init);
    let mut win = watch(&mut app, &s, &t);
    let other = pmm_worker_client::FileLock::take(&t.data())
        .unwrap()
        .unwrap();
    // an operation of the other app, still going
    let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    c.execute(
        "INSERT INTO move_log (batch, seq, action, src, dst, state, reason, created_at, updated_at) \
         VALUES (900, 1, 'move', 'C:\\no\\a', 'C:\\no\\b', 'planned', 'sort', 't', 't')",
        [],
    )
    .unwrap();
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(shoot.join("a.jpg").is_file());
    app.read(|cx| {
        let s = s.read(cx);
        assert!(!s.busy);
        let note = s.note.as_ref().unwrap();
        assert!(note.error && note.text.starts_with("ほかで"), "{note:?}");
    });
    // opening leaves its steps alone
    assert_eq!(
        crate::session::open(&t.data(), false, None).unwrap().unsure,
        1
    );
    let state = |c: &rusqlite::Connection| -> String {
        c.query_row("SELECT state FROM move_log WHERE batch = 900", [], |r| {
            r.get(0)
        })
        .unwrap()
    };
    assert_eq!(state(&c), "planned");

    drop(other);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(!shoot.join("a.jpg").exists());
}

#[test]
fn nothing_moves_while_a_scan_runs_or_waits() {
    let mut app = TestApp::new();
    let (t, mut parts) = test_support::make("scan-blocks");
    // a stand-in that waits and says nothing (`rem` swallows the scan's arguments); the scan only has to
    // be in the queue
    parts.worker = Some(WorkerCommand {
        program: "cmd.exe".into(),
        args: vec!["/c".into(), "ping -n 30 127.0.0.1 >nul & rem".into()],
    });
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let mut win = watch(&mut app, &s, &t);
    app.update(|cx| s.update(cx, |s, cx| s.start_scan(cx)));
    let why = app.read(|cx| s.read(cx).moves_blocked());
    assert!(
        why.unwrap().starts_with("走査の"),
        "the scan holds the file slot"
    );

    win.simulate_keystrokes("1");
    app.run_until_parked();
    let shoot = t.nas().join("Pre").join("撮影");
    assert!(shoot.join("a.jpg").is_file() && shoot.join("b.jpg").is_file());
    assert!(
        app.read(|cx| s.read(cx).note.is_none()),
        "the key does nothing"
    );

    // a second scan is not queued
    app.update(|cx| s.update(cx, |s, cx| s.start_scan(cx)));
    assert_eq!(app.read(|cx| s.read(cx).jobs.len()), 1);
    app.update(|cx| s.update(cx, |s, cx| s.cancel_job(cx)));
}

#[test]
fn the_watch_window_takes_the_keys_when_it_comes_to_the_front() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "watch_front");
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let mut w = WatchWindow::new(s2, None, cx);
        w.focus_when_active(window, cx);
        w
    });
    let folder = t.nas().join("Pre").join("撮影").display().to_string();
    win.update(|w, window, cx| {
        assert!(w.focus_handle(cx).is_focused(window), "focused when opened");
        w.set_reading(
            Some(Reading {
                folder: Some(folder),
                ..Reading::default()
            }),
            cx,
        );
        // as after the owner worked in another window
        window.blur(cx);
    });
    let mut other = app.open_window(|_, cx| RecordScreen::new(s.clone(), cx));
    other.update(|_, window, _| window.activate_window());
    app.run_until_parked();

    win.update(|_, window, _| window.activate_window());
    app.run_until_parked();
    win.update(|w, window, cx| assert!(w.focus_handle(cx).is_focused(window)));
    win.draw();
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("人物別").join("山田").join("a.jpg").is_file());
}

#[test]
fn outside_the_sorting_places_nothing_moves() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "outside");
    let mut win = watch(&mut app, &s, &t);
    let person = t.nas().join("人物別").join("山田").display().to_string();
    win.update(|w, _, cx| {
        w.set_reading(
            Some(Reading {
                folder: Some(person),
                ..Reading::default()
            }),
            cx,
        )
    });
    win.read(|w, _| assert_eq!(w.view().title, "振り分ける場所の外"));
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("Pre").join("撮影").join("a.jpg").is_file());
    // N asks Explorer for the folder with a candidate
    win.simulate_keystrokes("n");
    let shoot = t.nas().join("Pre").join("撮影").display().to_string();
    win.read(|w, _| assert_eq!(w.navigated.as_deref(), Some(shoot.as_str())));
}

#[test]
fn a_move_that_left_a_file_behind_is_not_told_as_a_success() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "part-failed");
    let mut win = watch(&mut app, &s, &t);
    std::fs::remove_file(t.nas().join("Pre").join("撮影").join("b.jpg")).unwrap();
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("人物別").join("山田").join("a.jpg").is_file());
    app.read(|cx| {
        let n = s.read(cx).note.clone().unwrap();
        assert!(n.text.contains("1 件は動かせませんでした"), "{}", n.text);
        assert!(n.error, "in the colour of what went wrong");
        assert!(n.batch.is_some(), "what did move can be taken back");
    });
}

#[test]
fn dry_moves_only_plan() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "dry");
    app.update(|cx| s.update(cx, |s, _| s.dry_moves = true));
    let mut win = watch(&mut app, &s, &t);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("Pre").join("撮影").join("a.jpg").is_file());
    app.read(|cx| {
        let s = s.read(cx);
        let n = s.note.as_ref().unwrap();
        assert!(n.text.contains("2 件を移す予定"), "{}", n.text);
        assert_eq!(n.batch, None);
        let ro = s.ro();
        assert!(
            pmm_db::reads::batches(&ro.lock().unwrap(), 10)
                .unwrap()
                .is_empty(),
            "nothing in move_log"
        );
    });
}

#[test]
fn a_database_the_migration_made_moves_files_as_any_other() {
    let mut app = TestApp::new();
    app.update(theme::init);
    let (t, parts) = test_support::make("migrated");
    parts
        .db
        .execute_batch(
            "INSERT INTO meta (key, value) VALUES ('migrated_from_v25', '{}'), ('real_moves_confirmed', '1');",
        )
        .unwrap();
    drop(parts);
    let dry = crate::session::open(&t.data(), true, None).unwrap();
    assert!(dry.dry_moves);
    drop(dry);
    let parts = crate::session::open(&t.data(), false, None).unwrap();
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let mut win = watch(&mut app, &s, &t);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("人物別").join("山田").join("a.jpg").is_file());
}

#[test]
fn the_record_lists_operations_and_undoes_the_chosen_one() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "record");
    let mut w = watch(&mut app, &s, &t);
    w.simulate_keystrokes("1");
    app.run_until_parked();

    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let r = RecordScreen::new(s2, cx);
        window.focus(&r.focus_handle(cx), cx);
        r
    });
    win.draw();
    app.run_until_parked();
    win.read(|r, cx| {
        assert_eq!(r.batches().len(), 1);
        let b = r.selected_batch().unwrap();
        assert_eq!(
            (b.reason.as_str(), b.n_done),
            ("sort", b.n_steps - b.n_failed)
        );
        assert!(r.blockers().is_empty());
        assert!(r.can_undo(cx).is_ok());
    });
    // a later operation that moved a.jpg on: the first one waits for it (as if made by another screen)
    let later_dst = t.0.join("elsewhere.jpg").display().to_string();
    let a_now = t
        .nas()
        .join("人物別")
        .join("山田")
        .join("a.jpg")
        .display()
        .to_string();
    {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute(
            "INSERT INTO move_log (batch, seq, action, file_id, src, dst, state, reason, created_at, updated_at) \
             VALUES (2, 1, 'move', 1, ?1, ?2, 'done', 'manual', 't', 't')",
            [&a_now, &later_dst],
        )
        .unwrap();
    }
    win.update(|r, _, cx| r.reload(cx));
    app.run_until_parked();
    win.simulate_keystrokes("home down");
    app.run_until_parked();
    win.read(|r, cx| {
        assert_eq!(r.selected_batch().unwrap().batch, 1);
        assert_eq!(r.blockers(), [2]);
        assert!(
            r.can_undo(cx)
                .unwrap_err()
                .contains("先に操作 2 を戻してください")
        );
    });
    win.simulate_keystrokes("u");
    app.run_until_parked();
    assert!(
        !t.nas().join("Pre").join("撮影").join("b.jpg").exists(),
        "refused as a whole"
    );
    {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute("DELETE FROM move_log WHERE batch = 2", [])
            .unwrap();
    }
    win.update(|r, _, cx| r.reload(cx));
    app.run_until_parked();
    win.simulate_keystrokes("u");
    app.run_until_parked();
    assert!(t.nas().join("Pre").join("撮影").join("b.jpg").is_file());
    win.read(|r, cx| {
        let b = r.selected_batch().unwrap();
        assert_eq!(b.n_done + b.n_undo_failed, 0, "{b:?}");
        assert_eq!(r.can_undo(cx).unwrap_err(), "戻すものがありません");
    });
}

#[test]
fn ctrl_z_on_the_record_goes_on_past_a_folder_that_had_to_stay() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "record-ctrl-z");
    let mut w = watch(&mut app, &s, &t);
    w.simulate_keystrokes("1");
    app.run_until_parked();
    let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    c.execute(
        "INSERT INTO move_log (batch, seq, action, src, dst, state, error, reason, created_at, updated_at) \
         VALUES (2, 1, 'mkdir', 'x', 'x', 'undo_failed', 'not empty', 'sort', 't', 't')",
        [],
    )
    .unwrap();
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let r = RecordScreen::new(s2, cx);
        window.focus(&r.focus_handle(cx), cx);
        r
    });
    app.run_until_parked();
    win.draw();
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(t.nas().join("Pre").join("撮影").join("a.jpg").is_file());
}

#[test]
fn the_open_screens_read_again_when_another_connection_writes() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "reread");
    let w = watch(&mut app, &s, &t);
    let s2 = s.clone();
    let record = app.open_window(move |_, cx| RecordScreen::new(s2, cx));
    record.read(|r, _| assert!(r.batches().is_empty()));
    w.read(|w, cx| {
        assert_eq!(w.view().files, [1, 2]);
        assert_eq!(
            s.read(cx).stale_candidates(),
            None,
            "no match-people run yet"
        );
    });

    // another process: candidates made at data_version 0, then a new file and an operation, each raising it
    {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute_batch(
            "INSERT INTO worker_runs (command, args_json, started_at, status, data_version) \
                 VALUES ('match-people', '{}', 't', 'done', 0);
             INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES (4, 'Pre', '撮影\\c.jpg', 'image', 'done');
             INSERT INTO move_log (batch, seq, action, src, dst, state, reason, created_at, updated_at) \
                 VALUES (1, 1, 'mkdir', 'x', 'y', 'done', 'manual', 't', 't');",
        )
        .unwrap();
        pmm_db::bump_data_version(&c).unwrap();
        pmm_db::bump_data_version(&c).unwrap();
    }
    app.advance_clock(crate::session::DATA_POLL);
    app.run_until_parked();

    record.read(|r, _| assert_eq!(r.batches().len(), 1));
    w.read(|w, cx| {
        assert_eq!(w.view().files, [1, 2, 4]);
        assert_eq!(
            s.read(cx).stale_candidates().as_deref(),
            Some("候補が古い（2 回変わったあと）")
        );
    });
}

/// Runs the app (its timers too) until `f` holds, at most 30 s: the workers are real processes.
fn until(app: &mut TestApp, what: &str, mut f: impl FnMut(&mut TestApp) -> bool) {
    let end = std::time::Instant::now() + std::time::Duration::from_secs(30);
    loop {
        app.advance_clock(std::time::Duration::from_millis(100));
        app.run_until_parked();
        if f(app) {
            return;
        }
        assert!(
            std::time::Instant::now() < end,
            "timed out waiting for {what}"
        );
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
}

/// A session on the fake worker, with a person folder that has no person yet, and the 「処理」 screen.
fn process_on_fake(
    app: &mut TestApp,
    name: &str,
) -> (Temp, Entity<Session>, TestAppWindow<ProcessScreen>) {
    let (t, mut parts) = test_support::make(name);
    parts.worker = Some(test_support::fake_worker(&t));
    parts
        .db
        .execute_batch(
            "INSERT INTO folders (root, rel_dir, role, present) VALUES ('人物別', '鈴木', 'person', 1);",
        )
        .unwrap();
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let p = ProcessScreen::new(s2, cx);
        window.focus(&p.focus_handle(cx), cx);
        p
    });
    win.draw();
    (t, s, win)
}

#[test]
fn all_at_once_runs_every_step_in_turn() {
    let mut app = TestApp::new();
    let (t, s, mut win) = process_on_fake(&mut app, "all-done");
    win.simulate_keystrokes("a");
    until(&mut app, "the chain ends", |app| {
        app.read(|cx| !s.read(cx).chain.as_ref().unwrap().running())
    });
    assert_eq!(
        test_support::fake_ran(&t),
        [
            "scan",
            "analyze",
            "folder-stats",
            "match-people",
            "framegrab"
        ]
    );
    let args = test_support::fake_args(&t);
    let scene: Vec<bool> = args.iter().map(|a| a.ends_with(" --scene")).collect();
    assert_eq!(scene, [false, false, false, true, false], "{args:?}");
    assert!(!args[4].contains("--limit"), "the whole search: {args:?}");
    let chain = app.read(|cx| s.read(cx).chain.clone().unwrap());
    assert_eq!(chain.state, ChainState::Done);
    assert_eq!(chain.persons_made, Some(1), "鈴木 got a person");
    let (line, bad) = chain_line(&chain);
    assert!(!bad && line.ends_with("終わりました"), "{line}");
    // every job is over and listed, newest first
    let kinds: Vec<JobKind> = app.read(|cx| s.read(cx).jobs.iter().map(|j| j.kind).collect());
    assert_eq!(
        kinds,
        [
            JobKind::Framegrab,
            JobKind::MatchPeople,
            JobKind::FolderStats,
            JobKind::Analyze,
            JobKind::Scan
        ]
    );
}

#[test]
fn a_night_passed_over_is_told_until_a_scan_or_the_owner_closes_it() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "nightly");
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| MainWindow::new(s2, window, cx));
    let notice = |app: &TestApp| app.read(|cx| s.read(cx).nightly_notice());
    assert_eq!(notice(&app), None, "no nightly run at all");

    // the app is open when the night comes
    let night = |app: &mut TestApp, day: u32, status: &str| {
        let path = crate::nightly::path(&t.data());
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let text = format!(
            r#"{{"at": "2026-12-{day}T03:00:05", "status": "{status}", "exit_code": 0, "note": "x"}}"#
        );
        std::fs::write(path, text).unwrap();
        app.advance_clock(crate::session::DATA_POLL);
        app.run_until_parked();
    };
    night(&mut app, 21, "skipped");
    let line = notice(&app).unwrap();
    assert!(line.starts_with("12-21 03:00") && line.contains("飛ばしました"));
    win.draw();
    app.update(|cx| s.update(cx, |s, cx| s.close_notice(cx)));
    assert_eq!(notice(&app), None);

    // closed for that night only; a scan since then ends it, one before does not
    night(&mut app, 22, "skipped");
    let scan = |app: &mut TestApp, at: &str| {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute(
            "INSERT INTO worker_runs (command, args_json, started_at, status) VALUES ('scan', '{}', ?1, 'done')",
            [at],
        )
        .unwrap();
        app.update(|cx| s.update(cx, |s, cx| s.reload(cx)));
        app.run_until_parked();
    };
    scan(&mut app, "2026-12-21T20:00:00.000");
    assert!(notice(&app).is_some());
    scan(&mut app, "2026-12-22T08:00:00.000");
    assert_eq!(notice(&app), None);

    night(&mut app, 23, "ok");
    assert_eq!(notice(&app), None);
}

#[test]
fn a_night_the_app_was_open_is_made_up_for_once_nobody_is_there() {
    use std::time::Duration;
    let night = |app: &mut TestApp, t: &Temp, s: &Entity<Session>, ago: &str| {
        let at: String = app.read(|cx| {
            let ro = s.read(cx).ro();
            let sql = "SELECT strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime', ?1)";
            ro.lock()
                .unwrap()
                .query_row(sql, [ago], |r| r.get(0))
                .unwrap()
        });
        let path = crate::nightly::path(&t.data());
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let text = format!(r#"{{"at": "{at}", "status": "skipped", "exit_code": 0, "note": "x"}}"#);
        std::fs::write(path, text).unwrap();
        app.advance_clock(crate::session::DATA_POLL);
        app.run_until_parked();
    };
    let chain = |app: &TestApp, s: &Entity<Session>| app.read(|cx| s.read(cx).chain.clone());
    let wait = |app: &mut TestApp| {
        for _ in 0..3 {
            app.advance_clock(crate::session::DATA_POLL);
            app.run_until_parked();
        }
    };

    let mut app = TestApp::new();
    let (t, s, _win) = process_on_fake(&mut app, "night-open");
    app.update(|cx| s.update(cx, |s, _| s.idle = || Duration::from_secs(60)));
    night(&mut app, &t, &s, "-1 minutes");
    let line = app.read(|cx| s.read(cx).notice()).unwrap();
    assert!(line.contains("10 分間だれもさわらなければ"), "{line}");
    wait(&mut app);
    assert!(chain(&app, &s).is_none(), "someone is there");

    app.update(|cx| s.update(cx, |s, _| s.idle = || Duration::from_secs(700)));
    std::fs::write(t.0.join("fail-analyze"), "").unwrap();
    until(&mut app, "the night's steps stop", |app| {
        chain(app, &s).is_some_and(|c| !c.running())
    });
    assert_eq!(test_support::fake_ran(&t), ["scan", "analyze"]);
    let line = app.read(|cx| s.read(cx).notice()).unwrap();
    assert!(
        line.starts_with(crate::session::NIGHT) && line.contains("解析で止まりました"),
        "{line}"
    );
    // once a night only, and closed is closed
    wait(&mut app);
    app.update(|cx| s.update(cx, |s, cx| s.close_notice(cx)));
    assert_eq!(app.read(|cx| s.read(cx).notice()), None);
    assert_eq!(test_support::fake_ran(&t).len(), 2);

    // not hours later (the owner needs the PC), nor when the owner closed the notice
    let (t, s, _win) = process_on_fake(&mut app, "night-late");
    app.update(|cx| s.update(cx, |s, _| s.idle = || Duration::from_secs(700)));
    night(&mut app, &t, &s, "-4 hours");
    wait(&mut app);
    assert!(chain(&app, &s).is_none());
    app.update(|cx| s.update(cx, |s, _| s.idle = || Duration::ZERO));
    night(&mut app, &t, &s, "-1 minutes");
    app.update(|cx| {
        s.update(cx, |s, cx| {
            s.close_notice(cx);
            s.idle = || Duration::from_secs(700);
        })
    });
    wait(&mut app);
    assert!(chain(&app, &s).is_none() && test_support::fake_ran(&t).is_empty());
}

#[test]
fn a_last_scan_long_ago_is_told_until_a_new_one_or_the_owner_closes_it() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "late");
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| MainWindow::new(s2, window, cx));
    let notice = |app: &TestApp| app.read(|cx| s.read(cx).notice());
    assert_eq!(notice(&app), None, "never scanned: a new data_dir");
    let scan = |app: &mut TestApp, ago: &str| {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute(
            "INSERT INTO worker_runs (command, args_json, started_at, status)
                 VALUES ('scan', '{}', strftime('%Y-%m-%dT%H:%M:%f', 'now', 'localtime', ?1), 'done')",
            [ago],
        )
        .unwrap();
        app.update(|cx| s.update(cx, |s, cx| s.reload(cx)));
        app.run_until_parked();
    };
    scan(&mut app, "-50 hours");
    assert!(notice(&app).unwrap().ends_with("2 日以上たっています"));
    win.draw();
    scan(&mut app, "-20 hours");
    assert_eq!(notice(&app), None);

    // closed: not said again of the same scan
    scan(&mut app, "-30 hours");
    assert!(notice(&app).is_some());
    app.update(|cx| s.update(cx, |s, cx| s.close_notice(cx)));
    app.advance_clock(crate::session::DATA_POLL);
    app.run_until_parked();
    assert_eq!(notice(&app), None);
}

#[test]
fn all_at_once_stops_where_a_step_failed() {
    let mut app = TestApp::new();
    let (t, s, mut win) = process_on_fake(&mut app, "all-failed");
    std::fs::write(t.0.join("fail-analyze"), "").unwrap();
    win.simulate_keystrokes("a");
    until(&mut app, "the chain stops", |app| {
        app.read(|cx| !s.read(cx).chain.as_ref().unwrap().running())
    });
    // let a wrongly started next step show up
    app.advance_clock(std::time::Duration::from_secs(1));
    std::thread::sleep(std::time::Duration::from_millis(300));
    app.run_until_parked();
    assert_eq!(test_support::fake_ran(&t), ["scan", "analyze"]);
    let chain = app.read(|cx| s.read(cx).chain.clone().unwrap());
    assert_eq!(chain.at, 1);
    assert_eq!(chain.persons_made, None, "the sync did not run");
    let (line, bad) = chain_line(&chain);
    assert!(bad, "{line}");
    assert!(
        line.contains("解析で止まりました（失敗しました）") && line.contains("解析（止まった）"),
        "{line}"
    );
}

#[test]
fn the_process_screen_runs_one_job_and_shows_it() {
    let mut app = TestApp::new();
    let (t, s, _win) = process_on_fake(&mut app, "one-job");
    app.update(|cx| s.update(cx, |s, cx| s.start(JobKind::FolderStats, cx)));
    until(&mut app, "the job ends", |app| {
        app.read(|cx| s.read(cx).jobs.iter().all(|j| j.over()))
    });
    assert_eq!(test_support::fake_ran(&t), ["folder-stats"]);
    let lines = app.read(|cx| crate::process::job_lines(s.read(cx).shown_job().unwrap()));
    assert_eq!(lines[0], "推定");
    assert!(lines.contains(&"終わりました".to_owned()), "{lines:?}");
}

/// The 「フォルダの役割」 screen on a session whose database got `sql` first.
fn roles(
    app: &mut TestApp,
    name: &str,
    sql: &str,
) -> (Temp, Entity<Session>, TestAppWindow<RolesScreen>) {
    let (t, parts) = test_support::make(name);
    parts.db.execute_batch(sql).unwrap();
    let (s, win) = open_roles(app, parts);
    (t, s, win)
}

fn open_roles(
    app: &mut TestApp,
    parts: crate::session::Parts,
) -> (Entity<Session>, TestAppWindow<RolesScreen>) {
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let r = RolesScreen::new(s2, cx);
        window.focus(&r.focus_handle(cx), cx);
        r
    });
    app.run_until_parked();
    win.draw();
    (s, win)
}

/// (name, detail) of the selected row.
fn roles_selected(win: &TestAppWindow<RolesScreen>) -> (String, String) {
    win.read(|r, cx| {
        let t = r.tree.read(cx);
        let n = t.node(t.selected_node());
        (
            n.name.to_string(),
            n.detail.as_ref().map(|d| d.to_string()).unwrap_or_default(),
        )
    })
}

/// (role, role_source, needs_check, person_id) of the folder at `rel_dir` of 人物別.
fn folder_row(
    s: &Entity<Session>,
    app: &TestApp,
    rel_dir: &str,
) -> (String, String, i64, Option<i64>) {
    let ro = app.read(|cx| s.read(cx).ro());
    ro.lock()
        .unwrap()
        .query_row(
            "SELECT role, role_source, needs_check, person_id FROM folders WHERE root = '人物別' AND rel_dir = ?1",
            [rel_dir],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap()
}

#[test]
fn keys_choose_a_folders_role_and_the_owners_choice_is_written() {
    let mut app = TestApp::new();
    let (_t, s, mut win) = roles(
        &mut app,
        "roles-keys",
        "INSERT INTO folders (root, rel_dir, role, needs_check, n_tree, top_face_ids) VALUES
             ('人物別', '', 'category', 0, 7, '[]'),
             ('人物別', '箱', 'sort', 1, 5, '[]'),
             ('人物別', '箱\\x', 'person', 0, 2, '[]');
         -- before the analysis: no statistics yet
         INSERT INTO folders (root, rel_dir) VALUES ('人物別', '撮影元');",
    );
    win.read(|r, _| assert_eq!(r.folders().len(), 5));

    // 「確かめる」: only 箱, under its root
    win.simulate_keystrokes("t");
    let shown = win.read(|r, cx| r.tree.read(cx).visible().len());
    assert_eq!(shown, 3, "the top, 人物別 and 箱");
    win.simulate_keystrokes("down down");
    assert_eq!(
        roles_selected(&win),
        ("箱".into(), "振り分け · 5 件 · 確かめる".into())
    );

    win.simulate_keystrokes("g");
    app.run_until_parked();
    assert_eq!(
        folder_row(&s, &app, "箱"),
        ("group".into(), "owner".into(), 0, None)
    );
    assert_eq!(
        folder_row(&s, &app, "箱\\x").0,
        "content",
        "below a group is its content"
    );
    // still shown while 「確かめる」 is on, with its new mark
    assert_eq!(
        roles_selected(&win),
        ("箱".into(), "グループ（決めた） · 5 件".into())
    );
    let note = app.read(|cx| s.read(cx).note.clone().unwrap());
    assert!(
        !note.error && note.text.starts_with("箱 を「グループ」にしました"),
        "{}",
        note.text
    );

    // every folder again; the selection stays on 箱 (siblings by name: 山田, 撮影元, 箱)
    win.simulate_keystrokes("t");
    assert_eq!(roles_selected(&win).0, "箱");
    win.simulate_keystrokes("up");
    assert_eq!(roles_selected(&win), ("撮影元".into(), "未定".into()));

    // `P` before the analysis: a person is made at once
    win.simulate_keystrokes("p");
    app.run_until_parked();
    let (role, source, _, person) = folder_row(&s, &app, "撮影元");
    assert_eq!((role.as_str(), source.as_str()), ("person", "owner"));
    assert!(person.is_some(), "the persons were brought in line");
    assert!(app.read(|cx| {
        s.read(cx)
            .note
            .clone()
            .unwrap()
            .text
            .contains("人物を 1 人作りました")
    }));

    // `G` (#26: a folder of one source): kept as a group, and it lets go of the person
    win.simulate_keystrokes("g");
    app.run_until_parked();
    assert_eq!(
        folder_row(&s, &app, "撮影元"),
        ("group".into(), "owner".into(), 0, None)
    );
    assert_eq!(
        roles_selected(&win),
        ("撮影元".into(), "グループ（決めた）".into())
    );
}

#[test]
fn ten_thousand_folders_do_not_hold_the_screen_up() {
    let mut sql = String::from(
        "BEGIN; INSERT INTO folders (root, rel_dir, role, n_tree, top_face_ids) VALUES ('人物別', '', 'category', 0, '[]');",
    );
    for c in 0..100 {
        sql.push_str(&format!(
            "INSERT INTO folders (root, rel_dir, role, n_tree, top_face_ids) VALUES ('人物別', '分類{c:03}', 'category', 0, '[]');"
        ));
        for p in 0..100 {
            sql.push_str(&format!(
                "INSERT INTO folders (root, rel_dir, role, needs_check, n_tree, top_face_ids) \
                 VALUES ('人物別', '分類{c:03}\\人{p:03}', 'person', {}, 10, '[]');",
                (p % 10 == 0) as i32
            ));
        }
    }
    sql.push_str("COMMIT;");
    let mut app = TestApp::new();
    let (_t, parts) = test_support::make("roles-10k");
    parts.db.execute_batch(&sql).unwrap();
    let start = std::time::Instant::now(); // the screen, not the making of its database
    let (_s, mut win) = open_roles(&mut app, parts);
    let opened = start.elapsed();
    win.read(|r, _| assert_eq!(r.folders().len(), 10_102, "with 山田"));

    let start = std::time::Instant::now();
    win.simulate_keystrokes("* end");
    win.draw();
    let opened_all = start.elapsed();
    assert_eq!(win.read(|r, cx| r.tree.read(cx).visible().len()), 10_103);
    assert_eq!(roles_selected(&win).0, "山田");

    let start = std::time::Instant::now();
    win.simulate_keystrokes("t");
    win.draw();
    let checked = start.elapsed();
    // 1000 folders to check, their 100 categories, the root and the top
    assert_eq!(win.read(|r, cx| r.tree.read(cx).visible().len()), 1_102);
    eprintln!("10k folders: open {opened:?}, open all {opened_all:?}, 確かめる {checked:?}");
    // generous for a debug build; a freeze would take far longer
    for t in [opened, opened_all, checked] {
        assert!(t < std::time::Duration::from_secs(3), "{t:?}");
    }
}

/// The 振り分け screen on the made-up data_dir, with two more folders in Pre: 別 (d.jpg, a candidate of 山田)
/// and 残り (c.jpg, analysed, no candidate).
fn sort_screen(
    app: &mut TestApp,
    name: &str,
) -> (Temp, Entity<Session>, TestAppWindow<SortScreen>) {
    sort_screen_with(app, name, |_, _| {})
}

/// [`sort_screen`], with `setup` changing the parts first.
fn sort_screen_with(
    app: &mut TestApp,
    name: &str,
    setup: impl FnOnce(&Temp, &mut crate::session::Parts),
) -> (Temp, Entity<Session>, TestAppWindow<SortScreen>) {
    let (t, mut parts) = test_support::make(name);
    setup(&t, &mut parts);
    for (dir, f) in [("別", "d.jpg"), ("残り", "c.jpg")] {
        let d = t.nas().join("Pre").join(dir);
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join(f), f).unwrap();
    }
    std::fs::create_dir_all(t.nas().join("人物別").join("女優")).unwrap();
    parts
        .db
        .execute_batch(
            "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                 (4, 'Pre', '別\\d.jpg', 'image', 'done'),
                 (5, 'Pre', '残り\\c.jpg', 'image', 'done');
             INSERT INTO match_candidates VALUES (4, 1, 1, 0.8, 'face', NULL, NULL, 1);
             INSERT INTO folders (root, rel_dir, role) VALUES ('人物別', '', 'category'), ('人物別', '女優', 'category');",
        )
        .unwrap();
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| {
        let r = SortScreen::new(s2, cx);
        window.focus(&r.focus_handle(cx), cx);
        r
    });
    app.run_until_parked();
    win.draw();
    (t, s, win)
}

fn sort_folder(win: &TestAppWindow<SortScreen>) -> Option<String> {
    win.read(|w, _| w.folder().map(|k| k.1.clone()))
}

#[test]
fn the_sort_screen_moves_steps_passes_over_and_shows_the_rest() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen(&mut app, "sort");
    // the top, Pre, 別, 撮影, 残り; nothing chosen yet
    assert_eq!(win.read(|w, cx| w.tree.read(cx).visible().len()), 5);
    assert_eq!(sort_folder(&win), None);

    // J / K: the folders with a candidate, round
    win.simulate_keystrokes("j");
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));
    win.read(|w, _| assert_eq!(w.view().files, [4]));
    win.simulate_keystrokes("j");
    assert_eq!(sort_folder(&win).as_deref(), Some("撮影"));
    win.simulate_keystrokes("j");
    assert_eq!(
        sort_folder(&win).as_deref(),
        Some("別"),
        "残り has none: round"
    );
    win.simulate_keystrokes("k");
    assert_eq!(sort_folder(&win).as_deref(), Some("撮影"));
    win.read(|w, cx| {
        assert_eq!(w.view().files, [1, 2]);
        assert_eq!(w.grid.read(cx).items(), [1, 2]);
        assert_eq!(
            s.read(cx)
                .index
                .person(w.view().cands[0].person)
                .unwrap()
                .name,
            "山田"
        );
    });

    // 1: the folder's files go to 山田; the screen goes on to the next folder with a candidate
    win.simulate_keystrokes("1");
    app.run_until_parked();
    let dest = t.nas().join("人物別").join("山田");
    assert!(
        dest.join("a.jpg").is_file()
            && dest.join("a.jpg.xmp").is_file()
            && dest.join("b.jpg").is_file()
    );
    assert!(app.read(|cx| {
        s.read(cx)
            .note
            .as_ref()
            .unwrap()
            .text
            .contains("2 件移しました")
    }));
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));

    // S: 別 is passed over; it no longer has a candidate, and J finds none
    win.simulate_keystrokes("s");
    app.run_until_parked();
    let skips: i64 = app.read(|cx| {
        s.read(cx)
            .ro()
            .lock()
            .unwrap()
            .query_row(
                "SELECT COUNT(*) FROM verdicts WHERE kind = 'skip' AND file_id = 4",
                [],
                |r| r.get(0),
            )
            .unwrap()
    });
    assert_eq!(skips, 1);
    win.read(|w, _| assert!(!w.view().has_candidate && !w.view().cands.is_empty()));
    assert_eq!(
        app.read(|cx| s.read(cx).index.step_folder(None, true)),
        None
    );

    // 「残り」: only what has no candidate (別 passed over, 残り)
    win.simulate_keystrokes("l");
    win.read(|w, cx| {
        assert!(w.rest());
        assert_eq!(w.tree.read(cx).visible().len(), 4, "the top, Pre, 別, 残り");
        assert_eq!(w.shown(), [4]);
    });
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));

    // S again takes it back: 別 has a candidate again and leaves 「残り」
    win.simulate_keystrokes("s");
    app.run_until_parked();
    win.read(|w, cx| assert_eq!(w.tree.read(cx).visible().len(), 3, "the top, Pre, 残り"));
    assert!(app.read(|cx| s.read(cx).index.step_folder(None, true).is_some()));
}

/// The key as Windows repeats it while it is held down.
fn hold<V: gpui::Render>(win: &mut TestAppWindow<V>, key: &'static str) {
    win.simulate_event(KeyDownEvent {
        keystroke: Keystroke::parse(key).unwrap(),
        is_held: true,
        prefer_character_input: false,
    });
}

/// [`sort_screen`], with 混在 in Pre: two files of 山田 (6, 7), one of 佐藤 (8) and one without a face (9).
fn mixed_folder(
    app: &mut TestApp,
    name: &str,
) -> (Temp, Entity<Session>, TestAppWindow<SortScreen>) {
    let (t, s, mut win) = sort_screen_with(app, name, |t, parts| {
        for d in ["人物別\\佐藤", "Pre\\混在"] {
            std::fs::create_dir_all(t.nas().join(d)).unwrap();
        }
        for f in ["p.jpg", "q.jpg", "r.jpg", "s.jpg"] {
            std::fs::write(t.nas().join("Pre\\混在").join(f), f).unwrap();
        }
        parts
            .db
            .execute_batch(
                "INSERT INTO persons (id, name, created_at) VALUES (2, '佐藤', 't');
                 INSERT INTO folders (root, rel_dir, role, person_id, is_primary)
                     VALUES ('人物別', '佐藤', 'person', 2, 1);
                 INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                     (6, 'Pre', '混在\\p.jpg', 'image', 'done'), (7, 'Pre', '混在\\q.jpg', 'image', 'done'),
                     (8, 'Pre', '混在\\r.jpg', 'image', 'done'), (9, 'Pre', '混在\\s.jpg', 'image', 'done');
                 INSERT INTO match_candidates VALUES (6, 1, 1, 0.8, 'face', NULL, NULL, 1),
                     (7, 1, 1, 0.8, 'face', NULL, NULL, 1), (8, 1, 2, 0.8, 'face', NULL, NULL, 1);",
            )
            .unwrap();
    });
    win.update(|w, _, cx| w.open_folder(&("Pre".into(), "混在".into()), cx));
    app.run_until_parked();
    win.draw();
    win.read(|w, _| {
        let c = w.view().cands.iter().map(|c| (c.person, c.n_files));
        assert_eq!(c.collect::<Vec<_>>(), [(1, 2), (2, 1)]);
    });
    (t, s, win)
}

/// What is in a folder of the made-up NAS.
fn names_in(t: &Temp, dir: &str) -> Vec<String> {
    let Ok(all) = std::fs::read_dir(t.nas().join(dir)) else {
        return Vec::new();
    };
    let mut names: Vec<String> = all
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    names.sort();
    names
}

#[test]
fn one_moves_all_of_a_mixed_folder_and_says_so_first() {
    let mut app = TestApp::new();
    let (t, _s, mut win) = mixed_folder(&mut app, "sort-mixed");
    let said = win.read(|w, cx| w.mixed(1, cx).unwrap());
    assert_eq!(said, ("移すのは 4 件（別の人 1・不明 1）".to_owned(), true));
    win.simulate_keystrokes("f");
    let said = win.read(|w, cx| w.mixed(1, cx).unwrap().0);
    assert_eq!(said, "移すのは 3 件（別の人 1）");
    win.simulate_keystrokes("f 1");
    app.run_until_parked();
    assert_eq!(
        names_in(&t, "人物別\\山田"),
        ["p.jpg", "q.jpg", "r.jpg", "s.jpg"]
    );
    assert!(!t.nas().join("Pre\\混在").exists());
}

#[test]
fn t_moves_only_the_files_of_that_person() {
    let mut app = TestApp::new();
    let (t, s, mut win) = mixed_folder(&mut app, "sort-only");
    win.simulate_keystrokes("t");
    win.draw();
    win.read(|w, cx| {
        assert!(w.only_theirs());
        assert_eq!(w.files_for(1, cx), [6, 7]);
        assert_eq!((w.files_for(2, cx), w.mixed(1, cx)), (vec![8], None));
    });
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\山田"), ["p.jpg", "q.jpg"]);
    // the folder stays, and `1` is 佐藤 now: not by the same press again
    assert_eq!(sort_folder(&win).as_deref(), Some("混在"));
    win.read(|w, _| assert_eq!(w.view().cands[0].person, 2));
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(note(&app, &s).starts_with("フォルダが替わった"));
    std::thread::sleep(crate::session::WENT_ON_HELD);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\佐藤"), ["r.jpg"]);
    assert_eq!(names_in(&t, "Pre\\混在"), ["s.jpg"]);
    // the chosen files go whoever they look like
    win.update(|w, _, cx| w.grid.update(cx, |g, cx| g.click(0, false, cx)));
    assert_eq!(win.read(|w, cx| w.files_for(1, cx)), [9]);
}

#[test]
fn b_moves_the_marked_folders_of_one_person_at_once() {
    let mut app = TestApp::new();
    let (t, s, mut win) = mixed_folder(&mut app, "by-person");
    let seen = |win: &TestAppWindow<SortScreen>| {
        win.read(|w, cx| {
            let b = w.by_person()?.read(cx);
            let at = b.current().map(|f| f.title.clone());
            Some((b.listed(), at, b.marked()))
        })
    };
    // 山田 leads in 別 (d.jpg), 混在 (two of four) and 撮影 (a.jpg, b.jpg); 佐藤 in none
    win.simulate_keystrokes("b");
    win.draw();
    let got = seen(&win).unwrap();
    assert_eq!(got, (vec![(1, 3)], Some("別".into()), vec![]));
    // nothing is marked: Enter moves nothing, and 1 is not heard by the screen below
    win.simulate_keystrokes("enter 1");
    app.run_until_parked();
    assert!(note(&app, &s).starts_with("移すフォルダに Space で印"));
    assert_eq!(names_in(&t, "人物別\\山田"), [""; 0]);

    // A: not 混在, which has a file that looks like 佐藤
    win.simulate_keystrokes("a");
    assert_eq!(seen(&win).unwrap().2, ["別", "撮影"]);
    win.simulate_keystrokes("a");
    assert_eq!(seen(&win).unwrap().2, [""; 0]);
    win.simulate_keystrokes("a down down space");
    win.draw();
    let got = seen(&win).unwrap();
    assert_eq!((got.1.as_deref(), got.2.len()), (Some("混在"), 3));
    // a click on a folder's title goes there and takes its mark off, and another puts it on again
    let title = |win: &mut TestAppWindow<SortScreen>, n: usize| {
        win.update(|w, _, cx| {
            let grid = w.by_person().unwrap().read(cx).grid.clone();
            grid.update(cx, |_, cx| cx.emit(GridEvent::TitleClicked(n)));
        });
        let got = seen(win).unwrap();
        (got.1, got.2.len())
    };
    assert_eq!(title(&mut win, 0), (Some("別".into()), 2));
    assert_eq!(title(&mut win, 0), (Some("別".into()), 3));
    win.simulate_keystrokes("down down space enter");
    app.run_until_parked();
    assert_eq!(
        names_in(&t, "人物別\\山田"),
        ["a.jpg", "a.jpg.xmp", "b.jpg", "d.jpg"]
    );
    // the box stays for the rest, unmarked
    let got = seen(&win).unwrap();
    assert_eq!(got, (vec![(1, 1)], Some("混在".into()), vec![]));

    // both folders come back with one Ctrl+Z
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\山田"), [""; 0]);
    assert!(t.nas().join("Pre\\別\\d.jpg").is_file());
    assert_eq!(seen(&win).unwrap().0, [(1, 3)]);

    // only his files of the mixed one: with T it has nobody else's any more
    win.simulate_keystrokes("t a");
    assert_eq!(seen(&win).unwrap().2.len(), 3);
    win.simulate_keystrokes("enter");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\山田").len(), 6);
    assert_eq!(names_in(&t, "Pre\\混在"), ["r.jpg", "s.jpg"]);
    // 佐藤's turn; Esc gives the keys back to the tree
    assert_eq!(seen(&win).unwrap().0, [(2, 1)]);
    win.simulate_keystrokes("escape");
    assert!(seen(&win).is_none());
    win.simulate_keystrokes("j");
    assert_eq!(sort_folder(&win).as_deref(), Some("混在"));
}

#[test]
fn a_click_on_a_folder_of_the_tree_shows_its_files() {
    let mut app = TestApp::new();
    let (_t, _s, mut win) = mixed_folder(&mut app, "sort-click");
    win.draw();
    let (at, name) = win.read(|w, cx| {
        let t = w.tree.read(cx);
        // 混在 is the one shown; the row above it is another folder of Pre
        let row = t.selected_row() - 1;
        (t.row_at(row), t.node(t.visible()[row]).name.to_string())
    });
    assert_ne!(sort_folder(&win), Some(name.clone()));
    win.simulate_click(at, MouseButton::Left);
    app.run_until_parked();
    assert_eq!(sort_folder(&win), Some(name));
}

#[test]
fn e_chooses_files_with_the_keys() {
    let mut app = TestApp::new();
    let (t, _s, mut win) = mixed_folder(&mut app, "sort-choose");
    let chosen = |win: &TestAppWindow<SortScreen>| win.read(|w, cx| w.files_to_move(cx));
    win.simulate_keystrokes("e enter right right enter");
    win.draw();
    assert_eq!(chosen(&win), [6, 8]);
    win.read(|w, _| assert!(w.choosing()));
    // the folder is still the one shown; a held Enter chooses nothing more
    hold(&mut win, "enter");
    assert_eq!(chosen(&win), [6, 8]);
    assert_eq!(sort_folder(&win).as_deref(), Some("混在"));
    // large: the same key
    win.simulate_keystrokes("space enter left enter space");
    assert_eq!(chosen(&win), [6, 7]);
    win.simulate_keystrokes("escape");
    win.read(|w, _| assert!(!w.choosing()));
    win.simulate_keystrokes("2");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\佐藤"), ["p.jpg", "q.jpg"]);
}

#[test]
fn a_held_or_hasty_key_does_not_move_the_next_folder_too() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen(&mut app, "sort-held");
    let shoot = t.nas().join("Pre").join("撮影");
    let next = t.nas().join("Pre").join("別").join("d.jpg");
    win.simulate_keystrokes("k");
    hold(&mut win, "k");
    hold(&mut win, "k");
    assert_eq!(sort_folder(&win).as_deref(), Some("撮影"), "J and K repeat");
    hold(&mut win, "1");
    app.run_until_parked();
    assert!(shoot.join("a.jpg").is_file());

    // the next folder comes up while the key is still down, or is pressed again at once
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(!shoot.exists());
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));
    hold(&mut win, "1");
    app.run_until_parked();
    assert!(next.is_file());
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(next.is_file());
    let said = note(&app, &s);
    assert!(said.starts_with("フォルダが替わった"), "{said}");

    // looked at: it moves
    std::thread::sleep(crate::session::WENT_ON_HELD);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(!next.exists());
    // a held Ctrl+Z takes one operation back, not all of them
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    hold(&mut win, "ctrl-z");
    app.run_until_parked();
    assert!(next.is_file() && !shoot.exists());
}

#[test]
fn a_folder_the_owner_goes_to_takes_the_key_at_once() {
    let mut app = TestApp::new();
    let (t, _s, mut win) = sort_screen(&mut app, "sort-chosen");
    win.simulate_keystrokes("k 1");
    app.run_until_parked();
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));
    win.update(|w, _, cx| w.tree.update(cx, |t, cx| t.reveal(1, cx)));
    app.run_until_parked();
    win.simulate_keystrokes("j 1");
    app.run_until_parked();
    assert!(!t.nas().join("Pre").join("別").exists());
}

#[test]
fn ctrl_z_after_s_takes_the_passing_over_back_not_the_move_before_it() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen(&mut app, "sort-skip-undo");
    let moved = t.nas().join("人物別").join("山田").join("a.jpg");
    win.simulate_keystrokes("k 1");
    app.run_until_parked();
    assert!(moved.is_file());
    let skipped = |app: &TestApp| app.read(|cx| s.read(cx).index.is_skipped(4));
    win.simulate_keystrokes("s");
    app.run_until_parked();
    assert!(skipped(&app));
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(!skipped(&app) && moved.is_file());
    assert_eq!(note(&app, &s), "別 の 1 件の見送りを戻しました");

    // S twice, then Ctrl+Z: passed over again; and at the end the move
    win.simulate_keystrokes("s");
    app.run_until_parked();
    win.simulate_keystrokes("s");
    app.run_until_parked();
    assert!(!skipped(&app));
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(skipped(&app));
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(!skipped(&app) && moved.is_file());
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(!moved.exists());
}

#[test]
fn a_move_that_moved_nothing_is_not_what_ctrl_z_takes_back() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen(&mut app, "sort-nothing");
    let shoot = t.nas().join("Pre").join("撮影");
    win.simulate_keystrokes("k 1");
    app.run_until_parked();
    std::fs::remove_file(t.nas().join("Pre").join("別").join("d.jpg")).unwrap();
    std::thread::sleep(crate::session::WENT_ON_HELD);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    app.read(|cx| {
        let n = s.read(cx).note.clone().unwrap();
        assert!(n.error && n.batch.is_none(), "{n:?}");
    });
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert!(shoot.join("a.jpg").is_file() && shoot.join("b.jpg").is_file());
}

#[test]
fn the_watch_window_asks_before_it_moves_the_folders_below_and_does_nothing_when_unsure() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "watch-below");
    let mut win = watch(&mut app, &s, &t);
    let kept = t.nas().join("Pre").join("撮影").join("a.jpg");
    let read = |win: &mut TestAppWindow<WatchWindow>, unsure| {
        let folder = Some(t.nas().join("Pre").display().to_string());
        win.update(|w, _, cx| {
            let r = Reading {
                folder,
                unsure,
                ..Reading::default()
            };
            w.set_reading(Some(r), cx)
        });
        win.draw();
    };
    for u in [Unsure::Tab, Unsure::TooMany(501)] {
        read(&mut win, Some(u));
        std::thread::sleep(crate::session::WENT_ON_HELD);
        win.simulate_keystrokes("1 1");
        app.run_until_parked();
        assert!(kept.is_file());
    }
    win.read(|w, _| {
        let title = &w.view().title;
        assert!(title.starts_with("501 件を選んでいます"), "{title}");
    });

    // Explorer went to the folder above: not at once, and then asked once more
    read(&mut win, None);
    win.read(|w, _| assert_eq!((w.view().files.len(), w.view().n_below), (2, 2)));
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(note(&app, &s).starts_with("フォルダが替わった"));
    std::thread::sleep(crate::session::WENT_ON_HELD);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    let said = note(&app, &s);
    assert!(
        said.starts_with("下のフォルダの 2 件も含めて、2 件"),
        "{said}"
    );
    hold(&mut win, "1");
    app.run_until_parked();
    assert!(kept.is_file());
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(!kept.exists());
}

#[test]
fn d_says_the_files_are_not_a_candidates_and_ctrl_z_takes_it_back() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen_with(&mut app, "sort-deny", |t, parts| {
        std::fs::create_dir_all(t.nas().join("人物別").join("佐藤")).unwrap();
        parts
            .db
            .execute_batch(
                "INSERT INTO persons (id, name, created_at) VALUES (2, '佐藤', 't');
                 INSERT INTO match_candidates VALUES (1, 2, 2, 0.7, 'face', NULL, NULL, 1);",
            )
            .unwrap();
    });
    let shoot = t.nas().join("Pre").join("撮影");
    let cands = |win: &TestAppWindow<SortScreen>| -> Vec<(i64, usize)> {
        win.read(|w, _| {
            let c = w.view().cands.iter();
            c.map(|c| (c.person, c.n_files)).collect()
        })
    };
    let said = |app: &TestApp| -> Vec<(i64, i64)> {
        app.read(|cx| {
            let ro = s.read(cx).ro();
            let said = pmm_db::verdicts::members(&ro.lock().unwrap()).unwrap();
            let mut v: Vec<(i64, i64)> = said.into_keys().collect();
            v.sort_unstable();
            v
        })
    };
    win.simulate_keystrokes("j j");
    assert_eq!(sort_folder(&win).as_deref(), Some("撮影"));
    assert_eq!(cands(&win)[0].0, 1);

    // Esc lets it be; a folder read again meanwhile does not turn the next 1 into a move
    win.simulate_keystrokes("d");
    assert!(win.read(|w, _| w.denying()));
    win.draw();
    win.simulate_keystrokes("escape");
    assert!(!win.read(|w, _| w.denying()));
    win.simulate_keystrokes("d");
    app.update(|cx| s.update(cx, |s, cx| s.reload(cx)));
    app.run_until_parked();
    assert!(win.read(|w, _| w.denying()));
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(shoot.join("a.jpg").is_file() && shoot.join("b.jpg").is_file());
    assert_eq!(said(&app), [(1, 1), (2, 1)]);
    let note = app.read(|cx| s.read(cx).note.clone().unwrap().text);
    assert!(note.contains("2 件を「山田 ではない」"), "{note}");
    // gone at once, before match-people runs again; the files still have their faces
    assert_eq!(cands(&win), [(2, 1)]);
    win.read(|w, _| assert_eq!((w.view().n_face, w.view().n_faceless), (2, 0)));
    assert!(!win.read(|w, _| w.denying()));

    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert_eq!(said(&app), []);
    assert_eq!(cands(&win)[0].0, 1);

    // only the chosen file; another folder ends the asking
    win.update(|w, _, cx| w.grid.update(cx, |g, cx| g.click(0, false, cx)));
    win.simulate_keystrokes("d 1");
    app.run_until_parked();
    assert_eq!(said(&app), [(1, 1)]);
    win.simulate_keystrokes("d j");
    assert!(!win.read(|w, _| w.denying()));
}

#[test]
fn files_go_to_a_group_found_by_name_and_come_back() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen_with(&mut app, "sort-group", |t, parts| {
        std::fs::create_dir_all(t.nas().join("人物別\\女優\\二人組")).unwrap();
        parts
            .db
            .execute_batch(
                "INSERT INTO folders (root, rel_dir, role, role_source) VALUES ('人物別', '女優\\二人組', 'group', 'owner');",
            )
            .unwrap();
    });
    win.simulate_keystrokes("j /");
    assert_eq!(
        picker_labels(&win).unwrap(),
        ["山田", "二人組（グループ　人物別\\女優）"]
    );
    win.simulate_input("二人");
    win.simulate_keystrokes("enter");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\女優\\二人組"), ["d.jpg"]);
    let said = note(&app, &s);
    assert!(
        said.starts_with("グループ「二人組」 へ 1 件移しました"),
        "{said}"
    );
    // it stays a group, is nobody's, and nothing of it is left to sort
    assert_eq!(
        folder_row(&s, &app, "女優\\二人組"),
        ("group".into(), "owner".into(), 0, None)
    );
    assert_eq!(
        app.read(|cx| s.read(cx).index.rel_path(4).map(str::to_owned)),
        None
    );
    win.simulate_keystrokes("ctrl-z");
    app.run_until_parked();
    assert_eq!(names_in(&t, "人物別\\女優\\二人組"), [""; 0]);
    assert_eq!(names_in(&t, "Pre\\別"), ["d.jpg"]);

    // renamed in Explorer meanwhile: not made again under the old name
    std::fs::rename(
        t.nas().join("人物別\\女優\\二人組"),
        t.nas().join("人物別\\女優\\三人組"),
    )
    .unwrap();
    win.update(|w, _, cx| w.open_folder(&("Pre".into(), "別".into()), cx));
    win.simulate_keystrokes("/ down enter");
    app.run_until_parked();
    assert!(note(&app, &s).contains("見つかりません"));
    assert_eq!(names_in(&t, "Pre\\別"), ["d.jpg"]);
}

#[test]
fn a_file_that_could_not_be_analysed_says_why_and_can_be_analysed_again() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen_with(&mut app, "sort-failed", |t, parts| {
        parts.worker = Some(test_support::fake_worker(t));
        parts
            .db
            .execute_batch(
                "INSERT INTO files (id, root, rel_path, kind, analysis_state, analysis_error) VALUES
                     (6, 'Pre', '別\\e.jpg', 'image', 'error', 'empty file');",
            )
            .unwrap();
    });
    win.simulate_keystrokes("j");
    win.draw();
    win.read(|w, cx| {
        let v = w.view();
        assert_eq!((v.files.len(), v.n_failed, v.n_unanalysed), (2, 1, 0));
        let lines = w.failed_lines(cx);
        assert_eq!(lines[0], "解析できないファイル 1 件");
        assert_eq!(lines[1], "e.jpg: 中身が空です（0 バイト）");
    });
    let s2 = s.clone();
    let mut process = app.open_window(move |_, cx| ProcessScreen::new(s2, cx));
    process.draw();
    assert_eq!(process.read(|p, _| p.failed_files), 1);
    app.update(|cx| s.update(cx, |s, cx| s.start(JobKind::RetryErrors, cx)));
    until(&mut app, "the job ends", |app| {
        app.read(|cx| {
            s.read(cx)
                .jobs
                .iter()
                .any(|j| j.kind == JobKind::RetryErrors && j.over())
        })
    });
    let args = test_support::fake_args(&t);
    let retried = args.iter().find(|a| a.starts_with("analyze ")).unwrap();
    assert!(retried.ends_with(" --retry-errors"), "{args:?}");
}

#[test]
fn r_makes_the_candidates_again_and_a_key_pressed_as_they_change_moves_nothing() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen_with(&mut app, "sort-remake", |t, parts| {
        std::fs::create_dir_all(t.nas().join("人物別").join("佐藤")).unwrap();
        parts.worker = Some(test_support::fake_worker(t));
        parts
            .db
            .execute_batch(
                "INSERT INTO persons (id, name, created_at) VALUES (2, '佐藤', 't');
                 INSERT INTO folders (root, rel_dir, role, person_id, is_primary)
                     VALUES ('人物別', '佐藤', 'person', 2, 1);",
            )
            .unwrap();
    });
    let folder = t.nas().join("Pre").join("撮影");
    let mut small = watch(&mut app, &s, &t);
    win.simulate_keystrokes("j j");
    assert_eq!(sort_folder(&win).as_deref(), Some("撮影"));

    // what the run finds: 佐藤, where 山田 was
    let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    c.execute_batch(
        "INSERT INTO worker_runs (id, command, args_json, started_at, status) VALUES (2, 'match-people', '{}', 't', 'done');
         UPDATE match_candidates SET person_id = 2, run_id = 2;",
    )
    .unwrap();
    win.simulate_keystrokes("r r");
    until(&mut app, "the candidates are read again", |app| {
        app.read(|cx| s.read(cx).index.candidates_run() == Some(2))
    });
    assert_eq!(
        test_support::fake_ran(&t),
        ["match-people"],
        "one at a time"
    );
    assert!(test_support::fake_args(&t)[0].ends_with(" --scene"));
    assert_eq!(win.read(|w, _| w.view().cands[0].person), 2);

    // meant for 山田: neither window moves anything
    for press in [true, false] {
        app.update(|cx| s.update(cx, |s, _| s.note = None));
        if press {
            win.simulate_keystrokes("1");
        } else {
            small.simulate_keystrokes("1");
        }
        app.run_until_parked();
        assert!(folder.join("a.jpg").is_file() && folder.join("b.jpg").is_file());
        let note = app.read(|cx| s.read(cx).note.clone().unwrap().text);
        assert!(note.starts_with("候補が新しくなりました"), "{note}");
    }
    // looked at again
    std::thread::sleep(crate::session::SWAP_HELD);
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("人物別").join("佐藤").join("a.jpg").is_file());
}

#[test]
fn the_rest_shows_every_file_of_a_folder_without_a_decisive_candidate() {
    let mut app = TestApp::new();
    let (_t, _s, mut win) = sort_screen_with(&mut app, "rest-split", |t, parts| {
        // 割れ: e.jpg points at 山田, f.jpg at 佐藤; neither decides the folder (決め手なし)
        let d = t.nas().join("Pre").join("割れ");
        std::fs::create_dir_all(&d).unwrap();
        std::fs::create_dir_all(t.nas().join("人物別").join("佐藤")).unwrap();
        for f in ["e.jpg", "f.jpg"] {
            std::fs::write(d.join(f), f).unwrap();
        }
        parts
            .db
            .execute_batch(
                "INSERT INTO persons (id, name, created_at) VALUES (2, '佐藤', 't');
                 INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                     (6, 'Pre', '割れ\\e.jpg', 'image', 'done'),
                     (7, 'Pre', '割れ\\f.jpg', 'image', 'done');
                 INSERT INTO match_candidates VALUES (6, 1, 1, 0.8, 'face', NULL, NULL, 1);
                 INSERT INTO match_candidates VALUES (7, 1, 2, 0.8, 'face', NULL, NULL, 1);",
            )
            .unwrap();
    });
    win.simulate_keystrokes("l");
    // open_folder leaves 「残り」 when the folder is not listed there
    win.update(|w, _, cx| w.open_folder(&("Pre".to_owned(), "割れ".to_owned()), cx));
    app.run_until_parked();
    win.read(|w, _| {
        assert!(w.rest(), "割れ is listed in 「残り」");
        assert_eq!(w.folder().map(|k| k.1.as_str()), Some("割れ"));
        assert!(
            !w.view().has_candidate && !w.view().cands.is_empty(),
            "決め手なし"
        );
        assert_eq!(w.shown(), [6, 7], "both files, though each has a candidate");
    });
}

#[test]
fn a_scene_candidate_is_marked_shown_with_its_pictures_and_never_counted() {
    let mut app = TestApp::new();
    let scene = |t: &Temp, parts: &mut crate::session::Parts| {
        // c.jpg (5, no face; a.jpg's picture stands for its own, which is not written yet) looks like 山田's (8)
        parts
            .db
            .execute_batch(
                "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                     (8, '人物別', '山田\\place.jpg', 'image', 'done');
                 INSERT INTO frames (id, file_id, idx) VALUES (500, 1, 0), (800, 8, 0);
                 INSERT INTO match_candidates VALUES (5, 1, 1, 0.95, 'scene', 500, 800, 1);",
            )
            .unwrap();
        for id in [1, 8] {
            let thumb = pmm_media::face::thumb_path(&t.data(), id);
            std::fs::create_dir_all(thumb.parent().unwrap()).unwrap();
            image::RgbImage::from_pixel(64, 48, image::Rgb([200, 30, 30]))
                .save_with_format(&thumb, image::ImageFormat::Jpeg)
                .unwrap();
        }
    };
    let (t, s, mut win) = sort_screen_with(&mut app, "scene", scene);
    // J still goes round the folders with a face only
    for want in ["別", "撮影", "別"] {
        win.simulate_keystrokes("j");
        assert_eq!(sort_folder(&win).as_deref(), Some(want));
    }
    // 「残り」 keeps it, as it has no real candidate
    win.simulate_keystrokes("l");
    win.update(|w, _, cx| w.open_folder(&("Pre".to_owned(), "残り".to_owned()), cx));
    app.run_until_parked();
    win.draw();
    win.read(|w, cx| {
        assert!(w.rest());
        assert_eq!(w.shown(), [5]);
        let v = w.view();
        assert!(!v.has_candidate && v.cands.len() == 1);
        assert_eq!(v.cands[0].level.label(), "場面");
        let faces = w.faces().read(cx);
        assert!(faces.frame(500).is_some() && faces.frame(800).is_some());
    });
    // the pictures of what is shown stay in memory, the others only up to the limit
    win.update(|w, window, cx| {
        let cands = w.view().cands.clone();
        w.faces().clone().update(cx, |f, _| {
            f.trim_of(&cands, 0, window);
            assert_eq!(f.frames_kept(), 2);
            f.trim_of(&[], 1, window);
            assert_eq!((f.frames_kept(), f.frame(500).is_some()), (1, false));
        });
    });
    // and it can be moved there by its number
    win.simulate_keystrokes("1");
    app.run_until_parked();
    assert!(t.nas().join("人物別").join("山田").join("c.jpg").is_file());
    let text = app.read(|cx| s.read(cx).note.as_ref().unwrap().text.clone());
    assert!(text.contains("1 件移しました"), "{text}");
}

fn labels(p: &Entity<Picker>, cx: &gpui::App) -> Vec<String> {
    let labels = p.read(cx).labels();
    labels.into_iter().map(str::to_owned).collect()
}

fn picker_labels(win: &TestAppWindow<SortScreen>) -> Option<Vec<String>> {
    win.read(|w, cx| w.picker().map(|a| labels(&a.picker, cx)))
}

#[test]
fn the_sort_screen_finds_a_person_makes_a_new_one_chooses_all_and_shows_large() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen(&mut app, "sort2");
    win.simulate_keystrokes("j");
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));

    // Space: 別's file large; ← → go round its files; Esc back (the tree keeps its row)
    win.simulate_keystrokes("space");
    win.read(|w, _| assert!(w.large()));
    win.simulate_keystrokes("right left escape");
    win.read(|w, _| assert!(!w.large()));
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));

    // /: the typing goes to the input, not to the screen's keys; Esc closes it
    win.simulate_keystrokes("/");
    assert_eq!(picker_labels(&win), Some(vec!["山田".to_owned()]));
    win.simulate_keystrokes("j");
    win.read(|w, cx| {
        assert_eq!(
            w.picker().unwrap().picker.read(cx).input.read(cx).text(),
            "j"
        )
    });
    assert_eq!(picker_labels(&win), Some(vec![]), "no name holds j");
    assert_eq!(sort_folder(&win).as_deref(), Some("別"));
    win.simulate_keystrokes("escape");
    assert_eq!(picker_labels(&win), None);

    // / 山 Enter: 別's file goes to 山田, and the screen goes on to 撮影
    win.simulate_keystrokes("/");
    win.simulate_input("山");
    win.simulate_keystrokes("enter");
    app.run_until_parked();
    assert!(t.nas().join("人物別").join("山田").join("d.jpg").is_file());
    assert_eq!(sort_folder(&win).as_deref(), Some("撮影"));

    // A: every file chosen (and again: none); a click chooses one
    win.simulate_keystrokes("a");
    win.read(|w, cx| assert_eq!(w.files_to_move(cx), [1, 2]));
    win.simulate_keystrokes("a");
    win.read(|w, cx| assert!(w.grid.read(cx).selected_items().is_empty()));
    win.update(|w, _, cx| w.grid.update(cx, |g, cx| g.click(1, false, cx)));
    win.read(|w, cx| assert_eq!(w.files_to_move(cx), [2]));
    win.simulate_keystrokes("a");

    // N: a name (refused when Windows does not take it), then the category folder; the folder is made, the
    // files go in, and it becomes a person's folder with its person
    win.simulate_keystrokes("n");
    win.simulate_input("a:b");
    win.simulate_keystrokes("enter");
    win.read(|w, cx| {
        let p = w.picker().unwrap();
        assert_eq!(p.step, crate::sort::Step::Name);
        assert!(p.picker.read(cx).input.read(cx).error().is_some());
    });
    win.update(|w, window, cx| {
        let input = w.picker().unwrap().picker.read(cx).input.clone();
        input.update(cx, |i, cx| i.set_text("新人", window, cx));
    });
    win.simulate_keystrokes("enter");
    assert_eq!(
        picker_labels(&win),
        Some(vec!["人物別".to_owned(), "人物別\\女優".to_owned()])
    );
    win.simulate_input("女");
    assert_eq!(picker_labels(&win), Some(vec!["人物別\\女優".to_owned()]));
    win.simulate_keystrokes("enter");
    app.run_until_parked();
    let new = t.nas().join("人物別").join("女優").join("新人");
    assert!(
        new.join("a.jpg").is_file()
            && new.join("a.jpg.xmp").is_file()
            && new.join("b.jpg").is_file()
    );
    let (role, source, person): (String, String, String) = app.read(|cx| {
        s.read(cx)
            .ro()
            .lock()
            .unwrap()
            .query_row(
                "SELECT f.role, f.role_source, p.name FROM folders f JOIN persons p ON p.id = f.person_id
                 WHERE f.rel_dir = '女優\\新人' AND f.present = 1 AND f.is_primary = 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap()
    });
    assert_eq!(
        (role.as_str(), source.as_str(), person.as_str()),
        ("person", "owner", "新人")
    );
    let note = app.read(|cx| s.read(cx).note.as_ref().unwrap().text.clone());
    assert!(
        note.contains("新しい人物「新人」 へ 2 件移しました"),
        "{note}"
    );
    assert_eq!(
        app.read(|cx| s.read(cx).index.persons_matching("新人").len()),
        1
    );

    let batch = app.read(|cx| s.read(cx).undo_offer()).expect("元に戻す");

    // a name already there is refused, and nothing moves
    for _ in 0..4 {
        if sort_folder(&win).as_deref() == Some("残り") {
            break;
        }
        win.simulate_keystrokes("down");
    }
    assert_eq!(sort_folder(&win).as_deref(), Some("残り"));
    win.simulate_keystrokes("n");
    win.simulate_input("新人");
    win.simulate_keystrokes("enter");
    win.simulate_input("女");
    win.simulate_keystrokes("enter");
    app.run_until_parked();
    assert!(app.read(|cx| {
        s.read(cx)
            .note
            .as_ref()
            .unwrap()
            .text
            .contains("もうあります")
    }));
    assert!(t.nas().join("Pre").join("残り").join("c.jpg").is_file());

    // the new person's move is taken back like any other: the files return and the folder made goes
    app.update(|cx| s.update(cx, |s, cx| s.undo(batch, cx)));
    app.run_until_parked();
    assert!(t.nas().join("Pre").join("撮影").join("a.jpg").is_file());
    assert!(!new.exists());
}

#[test]
fn the_strip_says_what_is_left_on_each_screen() {
    let mut app = TestApp::new();
    let (_t, s, mut win) = outliers(&mut app, "left-odd");
    let left = |win: &TestAppWindow<MainWindow>| {
        let all = [
            Screen::Sort,
            Screen::People,
            Screen::Roles,
            Screen::Pairs,
            Screen::Outliers,
            Screen::Grabs,
        ];
        win.read(|m, cx| all.map(|x| m.left(x, cx).unwrap_or_default()))
    };
    let shown: usize = odd(&win).0.iter().map(|(_, n)| n).sum();
    let files = |n: usize| format!("{n} 件");
    assert_eq!(left(&win), ["1 か所", "", "", "", &files(shown), ""]);
    // passed over: one fewer, and back with Ctrl+Z
    press(&mut app, &mut win, "a s");
    let passed = app.read(|cx| s.read(cx).passed.len());
    assert!(passed > 0);
    assert_eq!(left(&win)[4], files(shown - passed));
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(left(&win)[4], files(shown));

    let (_t, _s, mut win) = pairs(&mut app, "left-pairs");
    let n = two(&win).0.len();
    assert!(n > 1);
    assert_eq!(left(&win)[3], format!("{n} 組"));
    press(&mut app, &mut win, "n");
    assert_eq!(left(&win)[3], format!("{} 組", n - 1));

    let (_t, _s, win) = grabs(&mut app, "left-grabs", false);
    assert_eq!(left(&win)[5], "2 組");
}

#[test]
fn the_main_window_switches_screens_with_ctrl_and_a_number() {
    let mut app = TestApp::new();
    let (_t, s) = session(&mut app, "main");
    let mut win = app.open_window(move |window, cx| MainWindow::new(s, window, cx));
    win.draw();
    win.read(|m, _| assert_eq!(m.screen, Screen::Process));
    win.simulate_keystrokes("ctrl-8");
    win.read(|m, _| assert_eq!(m.screen, Screen::Record));
    win.simulate_keystrokes("ctrl-7");
    win.read(|m, _| assert_eq!(m.screen, Screen::Search));
    win.simulate_keystrokes("ctrl-6");
    win.read(|m, _| assert_eq!(m.screen, Screen::Grabs));
    win.simulate_keystrokes("ctrl-4");
    win.read(|m, _| assert_eq!(m.screen, Screen::Pairs));
    win.simulate_keystrokes("ctrl-1");
    win.read(|m, _| assert_eq!(m.screen, Screen::Sort));
    win.simulate_keystrokes("ctrl-9");
    win.read(|m, _| assert_eq!(m.screen, Screen::Process));
    win.simulate_keystrokes("ctrl-3");
    win.read(|m, _| assert_eq!(m.screen, Screen::Roles));
    win.simulate_keystrokes("ctrl-2");
    win.read(|m, _| assert_eq!(m.screen, Screen::People));
    win.simulate_keystrokes("ctrl-5");
    win.read(|m, _| assert_eq!(m.screen, Screen::Outliers));
}

/// The reads of 切り抜き and 役割 grow with the library, and every decision made elsewhere asked for them.
#[test]
fn a_hidden_screen_is_read_again_only_when_it_is_shown() {
    let mut app = TestApp::new();
    let (t, s, mut win) = grabs(&mut app, "hidden", false);
    let read = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| {
            let folders = m.roles.read(cx).folders().len();
            (m.grabs.read(cx).matches().len(), folders)
        })
    };
    let (matches, folders) = read(&win);
    assert_eq!(matches, 2);
    assert!(folders > 0);
    press(&mut app, &mut win, "ctrl-1");
    let db = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    db.execute_batch(
        "DELETE FROM framegrab_matches WHERE id = (SELECT max(id) FROM framegrab_matches);
         INSERT INTO folders (root, rel_dir, role) SELECT root, '新しい', 'unset' FROM folders LIMIT 1;",
    )
    .unwrap();
    pmm_db::bump_data_version(&db).unwrap();
    app.advance_clock(crate::session::DATA_POLL);
    app.run_until_parked();
    app.read(|cx| assert_eq!(s.read(cx).left.grabs, 1, "the change was seen"));
    assert_eq!(read(&win), (matches, folders));
    press(&mut app, &mut win, "ctrl-3");
    assert_eq!(read(&win), (matches, folders + 1));
    press(&mut app, &mut win, "ctrl-6");
    assert_eq!(read(&win), (matches - 1, folders + 1));
}

#[test]
fn ctrl_0_asks_for_the_watch_window_and_keeps_the_screen() {
    let mut app = TestApp::new();
    let (_t, s) = session(&mut app, "toggle-watch");
    let asked = std::rc::Rc::new(std::cell::Cell::new(0));
    let n = asked.clone();
    app.update(|cx| {
        cx.subscribe(&s, move |_, ev: &crate::session::SessionEvent, _| {
            if *ev == crate::session::SessionEvent::ToggleWatch {
                n.set(n.get() + 1);
            }
        })
        .detach()
    });
    let mut win = app.open_window(move |window, cx| MainWindow::new(s, window, cx));
    win.draw();
    win.simulate_keystrokes("ctrl-0");
    app.run_until_parked();
    assert_eq!(asked.get(), 1);
    win.read(|m, _| assert_eq!(m.screen, Screen::Process));
}

/// The main window on its 人物 screen (`ctrl-2`), on a database that got `sql` first.
fn people(
    app: &mut TestApp,
    name: &str,
    sql: &str,
) -> (Temp, Entity<Session>, TestAppWindow<MainWindow>) {
    let (t, parts) = test_support::make(name);
    parts.db.execute_batch(sql).unwrap();
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| MainWindow::new(s2, window, cx));
    win.draw();
    win.simulate_keystrokes("ctrl-2");
    app.run_until_parked();
    win.draw();
    (t, s, win)
}

/// The names listed, and the chosen one.
pub(crate) fn listed(win: &TestAppWindow<MainWindow>) -> (Vec<String>, Option<String>) {
    win.read(|m, cx| {
        let p = m.people.read(cx);
        (
            p.listed().map(|p| p.name.clone()).collect(),
            p.person().map(|p| p.name.clone()),
        )
    })
}

/// The rows of the 人物 screen's grid, as drawn last: titles and file ids.
fn people_rows(win: &TestAppWindow<MainWindow>) -> Vec<(Option<String>, Vec<u32>)> {
    win.read(|m, cx| {
        let rows = m.people.read(cx).grid.read(cx).shown_rows();
        rows.into_iter()
            .map(|(t, ids)| (t.map(|t| t.to_string()), ids))
            .collect()
    })
}

#[test]
fn the_people_screen_lists_persons_and_cuts_their_files_into_folders() {
    let mut app = TestApp::new();
    let (t, s, mut win) = people(
        &mut app,
        "people",
        "INSERT INTO persons (id, name, created_at) VALUES (2, 'Sato', 't'), (3, '鈴木', 't');
         INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES
             ('人物別', '女優', 'category', NULL, 0), ('人物別', '女優\\Sato', 'person', 2, 1),
             ('人物別', '女優\\鈴木', 'person', 3, 1), ('人物別', '山田\\旅行', 'content', NULL, 0);
         INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
             (10, '人物別', '山田\\a.jpg', 'image', 'done'), (11, '人物別', '山田\\b.jpg', 'image', 'done'),
             (12, '人物別', '山田\\旅行\\c.jpg', 'image', 'done'), (13, '人物別', '女優\\Sato\\d.jpg', 'image', 'done');
         INSERT INTO member_outliers VALUES (12, 1, 0.21, 2, 0.64, 'other_person', 1);",
    );
    let all = ["Sato", "山田", "鈴木"].map(String::from).to_vec();
    assert_eq!(listed(&win), (all.clone(), Some("Sato".into())));
    // no subfolder: no title either
    assert_eq!(people_rows(&win), [(None, vec![13])]);

    win.simulate_keystrokes("down");
    win.draw();
    let rows = [
        (Some("フォルダの直下".into()), vec![]),
        (None, vec![10, 11]),
        (Some("旅行".into()), vec![]),
        (None, vec![12]),
    ];
    assert_eq!(people_rows(&win), rows);
    win.read(|m, cx| {
        let p = m.people.read(cx);
        let y = p.person().unwrap();
        assert_eq!((y.category.as_str(), y.n_outliers), ("人物別", 1));
        assert_eq!(p.file_line(cx), None, "nothing is clicked yet");
    });
    win.update(|m, _, cx| {
        let grid = m.people.read(cx).grid.clone();
        grid.update(cx, |g, cx| g.click(2, false, cx));
    });
    win.read(|m, cx| {
        let (path, why) = m.people.read(cx).file_line(cx).unwrap();
        assert_eq!(path, "人物別\\山田\\旅行\\c.jpg");
        let why = why.unwrap();
        assert!(why.contains("Sato のほうが似ています（0.64"), "{why}");
    });

    // the list is narrowed by name: the chosen one goes, so the first one left is chosen
    win.simulate_keystrokes("/");
    win.simulate_input("sa");
    assert_eq!(listed(&win), (vec!["Sato".into()], Some("Sato".into())));
    win.simulate_input("x");
    assert_eq!(listed(&win), (vec![], None));
    win.draw();
    assert!(people_rows(&win).is_empty());
    win.simulate_keystrokes("escape");
    assert_eq!(listed(&win), (all.clone(), Some("Sato".into())));
    win.simulate_keystrokes("end");
    assert_eq!(
        listed(&win).1.as_deref(),
        Some("鈴木"),
        "the list has the keys again"
    );
    win.simulate_keystrokes("up");

    // another screen is shown: nothing is read until this one is again, and the choice stays
    win.simulate_keystrokes("ctrl-9");
    {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute("UPDATE files SET present = 0 WHERE id = 11", [])
            .unwrap();
    }
    app.update(|cx| s.update(cx, |s, cx| s.reload(cx)));
    app.run_until_parked();
    let n_files = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| m.people.read(cx).person().unwrap().files.len())
    };
    assert_eq!(n_files(&win), 3);
    win.simulate_keystrokes("ctrl-2");
    app.run_until_parked();
    assert_eq!((n_files(&win), listed(&win).1), (2, Some("山田".into())));
}

/// The 人物 screen with 山田 (a.jpg with a sidecar, b.jpg, 旅行\\c.jpg) and Sato (女優, d.jpg), all really there, and
/// one more category folder (歌手).
fn people_to_change(
    app: &mut TestApp,
    name: &str,
) -> (Temp, Entity<Session>, TestAppWindow<MainWindow>) {
    let (t, s, mut win) = people(
        app,
        name,
        "INSERT INTO persons (id, name, created_at) VALUES (2, 'Sato', 't');
         INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES
             ('人物別', '', 'category', NULL, 0), ('人物別', '女優', 'category', NULL, 0),
             ('人物別', '歌手', 'category', NULL, 0), ('人物別', '女優\\Sato', 'person', 2, 1),
             ('人物別', '山田\\旅行', 'content', NULL, 0);
         INSERT INTO files (id, root, rel_path, kind, analysis_state, parent_id) VALUES
             (10, '人物別', '山田\\a.jpg', 'image', 'done', NULL), (11, '人物別', '山田\\b.jpg', 'image', 'done', NULL),
             (12, '人物別', '山田\\旅行\\c.jpg', 'image', 'done', NULL), (13, '人物別', '女優\\Sato\\d.jpg', 'image', 'done', NULL),
             (14, '人物別', '山田\\a.jpg.xmp', 'sidecar', 'pending', 10);",
    );
    let base = t.nas().join("人物別");
    for f in [
        "山田\\a.jpg",
        "山田\\a.jpg.xmp",
        "山田\\b.jpg",
        "山田\\旅行\\c.jpg",
        "女優\\Sato\\d.jpg",
        "歌手\\.keep",
    ] {
        let f = base.join(f);
        std::fs::create_dir_all(f.parent().unwrap()).unwrap();
        std::fs::write(&f, "x").unwrap();
    }
    win.simulate_keystrokes("down");
    assert_eq!(listed(&win).1.as_deref(), Some("山田"));
    (t, s, win)
}

/// Presses `keys` on the main window and lets the work end.
pub(crate) fn press(app: &mut TestApp, win: &mut TestAppWindow<MainWindow>, keys: &str) {
    win.simulate_keystrokes(keys);
    app.run_until_parked();
    win.draw();
}

pub(crate) fn click_files(win: &mut TestAppWindow<MainWindow>, cells: &[usize]) {
    win.update(|m, _, cx| {
        let grid = m.people.read(cx).grid.clone();
        grid.update(cx, |g, cx| {
            for (n, i) in cells.iter().enumerate() {
                g.click(*i, n > 0, cx);
            }
        });
    });
}

fn people_picker(win: &TestAppWindow<MainWindow>) -> Option<Vec<String>> {
    win.read(|m, cx| m.people.read(cx).picker().map(|p| labels(p, cx)))
}

pub(crate) fn note(app: &TestApp, s: &Entity<Session>) -> String {
    app.read(|cx| s.read(cx).note.as_ref().map(|n| n.text.clone()))
        .unwrap_or_default()
}

#[test]
fn f2_and_g_change_a_persons_name_and_category_and_ctrl_z_takes_them_back() {
    let mut app = TestApp::new();
    let (t, s, mut win) = people_to_change(&mut app, "people-rename");
    let base = t.nas().join("人物別");

    // the box is narrowed, and the new name does not hold its text: the person stays chosen and listed
    press(&mut app, &mut win, "/");
    win.simulate_input("山");
    press(&mut app, &mut win, "enter");
    click_files(&mut win, &[1]);
    press(&mut app, &mut win, "f2");
    win.read(|m, cx| {
        let p = m.people.read(cx).picker().unwrap().read(cx);
        assert_eq!(p.title(), "「山田」の新しい名前");
        assert_eq!(p.input.read(cx).text(), "山田");
    });
    win.simulate_input("川田 花子");
    press(&mut app, &mut win, "enter");
    assert!(base.join("川田 花子\\旅行\\c.jpg").is_file() && !base.join("山田").exists());
    assert_eq!(note(&app, &s), "山田 の名前を「川田 花子」に変えました");
    assert_eq!(
        listed(&win),
        (vec!["川田 花子".into()], Some("川田 花子".into()))
    );
    win.read(|m, cx| {
        let g = m.people.read(cx).grid.read(cx);
        assert_eq!(g.selected_items(), [11], "the chosen file stays chosen");
    });
    press(&mut app, &mut win, "ctrl-z");
    assert!(base.join("山田\\旅行\\c.jpg").is_file() && !base.join("川田 花子").exists());
    assert_eq!(listed(&win).1.as_deref(), Some("山田"));

    // the same name, or Esc: nothing happens, and the list has the keys again
    let before = note(&app, &s);
    press(&mut app, &mut win, "f2 enter f2 escape");
    assert_eq!((people_picker(&win), note(&app, &s)), (None, before));

    // G: not where they are already
    press(&mut app, &mut win, "g");
    assert_eq!(
        people_picker(&win).unwrap(),
        ["人物別\\女優", "人物別\\歌手"]
    );
    press(&mut app, &mut win, "down enter");
    assert!(base.join("歌手\\山田\\a.jpg").is_file() && !base.join("山田").exists());
    assert_eq!(note(&app, &s), "山田 の分類を 人物別\\歌手 に変えました");
    win.read(|m, cx| {
        let p = m.people.read(cx);
        assert_eq!(p.person().unwrap().category, "歌手");
    });
    press(&mut app, &mut win, "ctrl-z");
    assert!(base.join("山田\\a.jpg").is_file() && !base.join("歌手\\山田").exists());
    assert_eq!(folder_row(&s, &app, "山田").3, Some(1));
}

#[test]
fn m_merges_the_person_with_one_found_by_name_and_goes_to_them() {
    let mut app = TestApp::new();
    let (t, s, mut win) = pairs(&mut app, "people-merge");
    let base = t.nas().join("人物別");
    {
        let c = rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
        c.execute_batch(
            "INSERT INTO worker_runs (command, args_json, started_at, status, data_version)
                 SELECT 'match-people', '{}', 't', 'done', value FROM meta WHERE key = 'data_version'",
        )
        .unwrap();
    }
    let stale = |app: &TestApp| app.read(|cx| s.read(cx).stale_candidates());
    let merging = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| {
            let (keep, away) = m.people.read(cx).merging()?.read(cx).chosen();
            Some((keep.name.clone(), away.name.clone()))
        })
    };
    // the list is narrowed to Eve, so 山田 is not in it. Those alike come first, then the others
    press(&mut app, &mut win, "ctrl-2 /");
    win.simulate_input("eve");
    press(&mut app, &mut win, "enter m");
    assert_eq!(
        people_picker(&win).unwrap(),
        ["Sato　（女優）　似ている度合い 0.40", "山田　（人物別）"]
    );
    win.simulate_input("山");
    press(&mut app, &mut win, "enter");
    assert_eq!(merging(&win), Some(("山田".into(), "Eve".into())));
    press(&mut app, &mut win, "escape");
    assert_eq!(merging(&win), None);
    assert_eq!(listed(&win).1.as_deref(), Some("Eve"));

    // merged: the one who stays is chosen, with the files of both, and the candidates are old
    press(&mut app, &mut win, "m down enter enter");
    assert!(base.join("山田\\a (2).jpg").is_file() && !base.join("歌手\\Eve").exists());
    assert_eq!(note(&app, &s), "「Eve」を「山田」に統合し、1 件移しました");
    assert_eq!(listed(&win), (vec!["山田".into()], Some("山田".into())));
    let n_files = win.read(|m, cx| m.people.read(cx).grid.read(cx).items().len());
    assert_eq!(n_files, 4);
    assert!(stale(&app).is_some());

    press(&mut app, &mut win, "ctrl-z");
    assert!(base.join("歌手\\Eve\\a.jpg").is_file());
    press(&mut app, &mut win, "/ escape");
    assert_eq!(listed(&win).0, ["Eve", "Sato", "山田"]);
}

#[test]
fn x_takes_the_chosen_files_out_and_ctrl_z_brings_them_back() {
    let mut app = TestApp::new();
    let (t, s, mut win) = people_to_change(&mut app, "people-out");
    let base = t.nas().join("人物別");
    let home = base.join("山田");
    press(&mut app, &mut win, "x");
    assert_eq!(people_picker(&win), None);
    assert!(note(&app, &s).starts_with("外へ出すファイルを選んでください"));

    // to the folder for files whose person is not known, with the sidecar
    click_files(&mut win, &[0, 2]);
    press(&mut app, &mut win, "x");
    assert_eq!(
        people_picker(&win).unwrap(),
        [
            "Pre\\外した（誰か分からない）",
            "新しい人物…",
            "Sato　（女優）"
        ]
    );
    press(&mut app, &mut win, "enter");
    let out = t.nas().join("Pre").join("外した");
    assert!(out.join("a.jpg").is_file() && out.join("a.jpg.xmp").is_file());
    assert!(out.join("c.jpg").is_file() && home.join("b.jpg").is_file());
    let said = note(&app, &s);
    assert!(said.starts_with("Pre\\外した へ 2 件移しました"), "{said}");
    let files =
        |win: &TestAppWindow<MainWindow>| win.read(|m, cx| m.people.read(cx).grid.read(cx).items());
    assert_eq!(listed(&win).1.as_deref(), Some("山田"));
    assert_eq!(files(&win), [11]);
    press(&mut app, &mut win, "ctrl-z");
    assert!(home.join("a.jpg.xmp").is_file() && home.join("旅行\\c.jpg").is_file());
    assert_eq!(files(&win), [10, 11, 12]);

    // to another person, found by name
    click_files(&mut win, &[1]);
    press(&mut app, &mut win, "x");
    win.simulate_input("sa");
    press(&mut app, &mut win, "enter");
    assert!(base.join("女優\\Sato\\b.jpg").is_file());
    assert_eq!(files(&win), [10, 12]);
    press(&mut app, &mut win, "ctrl-z");

    // to a new person: a name, then the category folder; they are listed at once
    click_files(&mut win, &[1]);
    press(&mut app, &mut win, "x down enter");
    win.simulate_input("新人");
    press(&mut app, &mut win, "enter");
    win.simulate_input("歌");
    press(&mut app, &mut win, "enter");
    assert!(base.join("歌手\\新人\\b.jpg").is_file());
    let (role, source, _, person) = folder_row(&s, &app, "歌手\\新人");
    assert_eq!((role.as_str(), source.as_str()), ("person", "owner"));
    assert!(person.is_some());
    assert_eq!(
        listed(&win),
        (
            ["Sato", "山田", "新人"].map(String::from).to_vec(),
            Some("山田".into())
        )
    );
    press(&mut app, &mut win, "ctrl-z");
    assert!(home.join("b.jpg").is_file() && !base.join("歌手\\新人").exists());
    assert_eq!(listed(&win).0, ["Sato", "山田"]);

    // right in the root, which is a category here
    click_files(&mut win, &[1]);
    press(&mut app, &mut win, "x down enter");
    win.simulate_input("新人");
    press(&mut app, &mut win, "enter enter");
    assert!(base.join("新人\\b.jpg").is_file());
    assert_eq!(folder_row(&s, &app, "新人").0, "person");
    assert_eq!(listed(&win).0, ["Sato", "山田", "新人"]);
}

#[test]
fn dry_moves_only_plan_on_the_people_screen_and_enter_opens_explorer() {
    let mut app = TestApp::new();
    let (t, s, mut win) = people_to_change(&mut app, "people-dry");
    app.update(|cx| s.update(cx, |s, _| s.dry_moves = true));
    let home = t.nas().join("人物別").join("山田");
    press(&mut app, &mut win, "f2");
    win.simulate_input("別名");
    press(&mut app, &mut win, "enter");
    assert_eq!(
        note(&app, &s),
        "山田 の名前を「別名」に変える予定です（動かしていません）"
    );
    press(&mut app, &mut win, "g enter");
    assert!(note(&app, &s).contains("変える予定です"));
    click_files(&mut win, &[0]);
    press(&mut app, &mut win, "x enter");
    assert!(note(&app, &s).contains("1 件を移す予定です"));
    assert!(home.join("a.jpg").is_file() && !t.nas().join("Pre").join("外した").exists());
    let ro = app.read(|cx| s.read(cx).ro());
    let logged = pmm_db::reads::batches(&ro.lock().unwrap(), 10).unwrap();
    assert!(logged.is_empty(), "nothing in move_log");

    // Enter: the clicked file, or the person's folder when none is chosen
    let opened =
        |win: &TestAppWindow<MainWindow>| win.read(|m, cx| m.people.read(cx).opened.clone());
    press(&mut app, &mut win, "enter");
    assert_eq!(opened(&win), Some(home.join("a.jpg")));
    press(&mut app, &mut win, "up enter");
    assert_eq!(
        opened(&win),
        Some(t.nas().join("人物別").join("女優").join("Sato"))
    );
}

/// [`people_to_change`] on the 混入候補 screen: three files of 山田's (c.jpg and a.jpg look more like Sato, b.jpg like
/// nobody) and one of Sato's.
fn outliers(app: &mut TestApp, name: &str) -> (Temp, Entity<Session>, TestAppWindow<MainWindow>) {
    let (t, s, mut win) = people_to_change(app, name);
    rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME))
        .unwrap()
        .execute_batch(
            "INSERT INTO member_outliers VALUES
                 (10, 1, 0.21, 2, 0.64, 'other_person', 1), (11, 1, 0.1, NULL, NULL, 'minority', 1),
                 (12, 1, 0.3, 2, 0.7, 'other_person', 1), (13, 2, 0.2, 1, 0.5, 'other_person', 1);",
        )
        .unwrap();
    app.update(|cx| s.update(cx, |s, cx| s.reload(cx)));
    app.run_until_parked();
    press(app, &mut win, "ctrl-5");
    (t, s, win)
}

/// The persons listed with how many files, the files shown, and the chosen ones.
pub(crate) fn odd(win: &TestAppWindow<MainWindow>) -> (Vec<(String, usize)>, Vec<u32>, Vec<i64>) {
    win.read(|m, cx| {
        let o = m.outliers.read(cx);
        (o.listed(), o.grid.read(cx).items(), o.chosen(cx))
    })
}

fn members(app: &TestApp, s: &Entity<Session>) -> Vec<(i64, i64)> {
    let ro = app.read(|cx| s.read(cx).ro());
    let got = pmm_db::verdicts::members(&ro.lock().unwrap()).unwrap();
    let mut got: Vec<_> = got.into_keys().collect();
    got.sort();
    got
}

#[test]
fn k_and_s_decide_about_outliers_and_ctrl_z_takes_them_back_in_turn() {
    let mut app = TestApp::new();
    let (_t, s, mut win) = outliers(&mut app, "odd-keep");
    let name = |n: &str, c| (n.to_owned(), c);
    assert_eq!(
        odd(&win),
        (
            vec![name("山田", 3), name("Sato", 1)],
            vec![12, 10, 11],
            vec![]
        )
    );
    let rows = win.read(|m, cx| m.outliers.read(cx).grid.read(cx).shown_rows());
    let titles: Vec<String> = rows
        .iter()
        .filter_map(|r| r.0.as_ref().map(|t| t.to_string()))
        .collect();
    assert_eq!(
        titles,
        [
            "Sato のほうが似ている",
            "この人らしくない（似ている人は分からない）"
        ]
    );
    press(&mut app, &mut win, "k");
    assert!(note(&app, &s).starts_with("ファイルを選んでください"));

    // K: not shown again, and → chooses the one now in its place
    press(&mut app, &mut win, "right right");
    assert_eq!(odd(&win).2, [10]);
    press(&mut app, &mut win, "k");
    assert_eq!(members(&app, &s), [(10, 1)]);
    assert_eq!(
        note(&app, &s),
        "1 件を「山田 で合っている」にしました（Ctrl+Z で戻せます）"
    );
    assert_eq!(odd(&win).1, [12, 11]);
    press(&mut app, &mut win, "right");
    assert_eq!(odd(&win).2, [11]);

    // S: gone from the list, but not written; V shows it, and S there takes it back
    press(&mut app, &mut win, "s");
    assert_eq!(odd(&win).1, [12]);
    press(&mut app, &mut win, "v");
    assert_eq!(odd(&win).1, [12, 11]);
    press(&mut app, &mut win, "right right s v");
    assert_eq!(odd(&win).1, [12, 11]);
    assert_eq!(note(&app, &s), "1 件の見送りを戻しました");

    // the person goes with their last file, and the next one is chosen
    press(&mut app, &mut win, "a s");
    assert_eq!(odd(&win), (vec![name("Sato", 1)], vec![13], vec![]));
    // Ctrl+Z: S first, then K, and then there is nothing
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(odd(&win).0, [name("Sato", 1), name("山田", 2)]);
    press(&mut app, &mut win, "ctrl-z");
    assert!(members(&app, &s).is_empty());
    assert_eq!(
        note(&app, &s),
        "1 件の「山田 で合っている」を取り消しました"
    );
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(note(&app, &s), "戻すものがありません");
    // opened again: those with the most come first again
    press(&mut app, &mut win, "ctrl-2 ctrl-5");
    assert_eq!(odd(&win).0, [name("山田", 3), name("Sato", 1)]);
}

#[test]
fn x_takes_outliers_out_to_the_one_they_look_more_like_first() {
    let mut app = TestApp::new();
    let (t, s, mut win) = outliers(&mut app, "odd-out");
    let base = t.nas().join("人物別");
    let picker = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| m.outliers.read(cx).picker().map(|p| labels(p, cx)))
    };
    press(&mut app, &mut win, "a x");
    assert_eq!(
        picker(&win).unwrap(),
        [
            "Sato　（女優）　もっと似ている人物",
            "Pre\\外した（誰か分からない）",
            "新しい人物…"
        ]
    );
    press(&mut app, &mut win, "escape");
    assert_eq!(picker(&win), None);

    // large: X and K are about the file shown, whatever was chosen before; the next one comes up
    press(&mut app, &mut win, "space");
    assert_eq!(odd(&win).2, [12]);
    press(&mut app, &mut win, "x enter");
    assert!(base.join("女優\\Sato\\c.jpg").is_file());
    assert!(base.join("山田\\a.jpg").is_file());
    assert_eq!((odd(&win).1, odd(&win).2), (vec![10, 11], vec![10]));
    press(&mut app, &mut win, "k");
    assert_eq!((members(&app, &s), odd(&win).2), (vec![(10, 1)], vec![11]));

    // the newest first: K, then the move
    press(&mut app, &mut win, "ctrl-z");
    assert!(members(&app, &s).is_empty() && base.join("女優\\Sato\\c.jpg").is_file());
    press(&mut app, &mut win, "ctrl-z");
    assert!(base.join("山田\\旅行\\c.jpg").is_file());
    assert_eq!(odd(&win).1, [12, 10, 11]);

    // a decision older than a move is not taken back before it
    press(&mut app, &mut win, "k x enter");
    assert!(!base.join("山田\\旅行\\c.jpg").exists() || !base.join("山田\\a.jpg").exists());
    let kept = members(&app, &s);
    assert_eq!(kept.len(), 1);
    press(&mut app, &mut win, "ctrl-z");
    assert!(base.join("山田\\旅行\\c.jpg").is_file() && base.join("山田\\a.jpg").is_file());
    assert_eq!(members(&app, &s), kept);
    press(&mut app, &mut win, "ctrl-z");
    assert!(members(&app, &s).is_empty());

    // Enter: the file shown
    press(&mut app, &mut win, "home space space enter");
    let opened = win.read(|m, cx| m.outliers.read(cx).opened.clone());
    assert!(opened.is_some_and(|p| p.starts_with(base.join("山田"))));
}

/// [`people_to_change`] with Eve (歌手, e.jpg) on the 統合候補 screen: 山田 and Sato (0.6), and Sato and Eve (0.4).
fn pairs(app: &mut TestApp, name: &str) -> (Temp, Entity<Session>, TestAppWindow<MainWindow>) {
    let (t, s, mut win) = people_to_change(app, name);
    let eve = t.nas().join("人物別").join("歌手").join("Eve");
    std::fs::create_dir_all(&eve).unwrap();
    std::fs::write(eve.join("a.jpg"), "e").unwrap();
    rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME))
        .unwrap()
        .execute_batch(
            "INSERT INTO persons (id, name, created_at) VALUES (3, 'Eve', 't');
             INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES ('人物別', '歌手\\Eve', 'person', 3, 1);
             INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES
                 (15, '人物別', '歌手\\Eve\\a.jpg', 'image', 'done');
             INSERT INTO person_pairs VALUES (1, 2, 0.6, 3, 4, NULL, NULL, 1), (2, 3, 0.4, 1, 4, NULL, NULL, 1);",
        )
        .unwrap();
    app.update(|cx| s.update(cx, |s, cx| s.reload(cx)));
    app.run_until_parked();
    press(app, &mut win, "ctrl-4");
    (t, s, win)
}

/// The pairs listed, and the place of the one shown.
pub(crate) fn two(win: &TestAppWindow<MainWindow>) -> (Vec<String>, Option<usize>) {
    win.read(|m, cx| {
        let p = m.pairs.read(cx);
        let names = p.listed().into_iter().map(|(a, b)| format!("{a}-{b}"));
        (names.collect(), p.at())
    })
}

#[test]
fn n_and_s_decide_about_pairs_and_ctrl_z_takes_them_back_in_turn() {
    let mut app = TestApp::new();
    let (t, s, mut win) = pairs(&mut app, "pairs-n");
    let both = ["山田-Sato", "Sato-Eve"].map(String::from).to_vec();
    assert_eq!(two(&win), (both.clone(), Some(0)), "more files first");
    press(&mut app, &mut win, "right right");
    assert_eq!(two(&win).1, Some(1));
    press(&mut app, &mut win, "left enter");
    let opened = win.read(|m, cx| m.pairs.read(cx).opened.clone());
    let base = t.nas().join("人物別");
    assert_eq!(opened, [base.join("山田"), base.join("女優").join("Sato")]);

    // S: the next one is shown; V shows it again, and S there takes it back
    press(&mut app, &mut win, "s");
    assert_eq!(two(&win), (vec!["Sato-Eve".into()], Some(0)));
    press(&mut app, &mut win, "v home s v");
    assert_eq!(two(&win).0, both, "where it was");

    // N: written as match-people reads it, so it is no pair again
    let different = |app: &TestApp| {
        let ro = app.read(|cx| s.read(cx).ro());
        let got = pmm_db::verdicts::different(&ro.lock().unwrap()).unwrap();
        got.into_iter().collect::<Vec<_>>()
    };
    press(&mut app, &mut win, "home n");
    assert_eq!(different(&app), [(1, 2)]);
    assert_eq!(
        note(&app, &s),
        "「山田」と「Sato」を別人にしました（Ctrl+Z で戻せます）"
    );
    assert_eq!(two(&win), (vec!["Sato-Eve".into()], Some(0)));
    press(&mut app, &mut win, "s");
    assert_eq!(two(&win), (vec![], None));
    press(&mut app, &mut win, "y n s enter");

    press(&mut app, &mut win, "ctrl-z");
    assert_eq!((two(&win).0.len(), different(&app).len()), (1, 1));
    press(&mut app, &mut win, "ctrl-z");
    assert!(different(&app).is_empty());
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(note(&app, &s), "戻すものがありません");
    assert_eq!(two(&win).0, both);
}

#[test]
fn y_merges_two_persons_and_ctrl_z_makes_them_two_again() {
    let mut app = TestApp::new();
    let (t, s, mut win) = pairs(&mut app, "pairs-y");
    let base = t.nas().join("人物別");
    let asking = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| {
            let b = m.pairs.read(cx).asking()?.read(cx);
            let (keep, away) = b.chosen();
            Some((keep.name.clone(), away.name.clone()))
        })
    };
    // the one with more files stays; Esc does nothing, and the screen has the keys again
    press(&mut app, &mut win, "y");
    assert_eq!(asking(&win), Some(("山田".into(), "Sato".into())));
    press(&mut app, &mut win, "right n escape right");
    assert_eq!((asking(&win), two(&win)), (None, (two(&win).0, Some(1))));

    // the other one stays: the files go there with their subfolders, and the pair with Eve is 山田's too
    press(&mut app, &mut win, "left y down");
    assert_eq!(asking(&win), Some(("Sato".into(), "山田".into())));
    press(&mut app, &mut win, "enter");
    let sato = base.join("女優").join("Sato");
    assert!(sato.join("a.jpg.xmp").is_file() && sato.join("旅行").join("c.jpg").is_file());
    assert!(!base.join("山田").exists());
    assert_eq!(note(&app, &s), "「山田」を「Sato」に統合し、3 件移しました");
    assert_eq!(two(&win), (vec!["Sato-Eve".into()], Some(0)));
    press(&mut app, &mut win, "ctrl-z");
    assert!(base.join("山田\\旅行\\c.jpg").is_file() && !sato.join("a.jpg").exists());
    assert!(note(&app, &s).contains("元どおり別々に"));
    press(&mut app, &mut win, "ctrl-2 ctrl-4");
    assert_eq!(two(&win).0, ["山田-Sato", "Sato-Eve"]);

    // --dry-moves: nothing is moved or written
    app.update(|cx| s.update(cx, |s, _| s.dry_moves = true));
    press(&mut app, &mut win, "y enter");
    assert!(note(&app, &s).contains("予定です（動かしていません）"));
    assert_eq!(two(&win).0.len(), 2);
    assert!(sato.join("d.jpg").is_file());
}

#[test]
fn a_merge_that_could_not_move_waits_at_the_head() {
    let mut app = TestApp::new();
    let (t, s, mut win) = pairs(&mut app, "pairs-wait");
    let base = t.nas().join("人物別");
    let sato = base.join("女優").join("Sato");
    // 山田's folder is not there for now (as when the two are on different datasets, nothing can go to it)
    std::fs::rename(base.join("山田"), base.join("別の所")).unwrap();
    std::fs::write(base.join("山田"), "in the way").unwrap();
    press(&mut app, &mut win, "y enter");
    let said = note(&app, &s);
    assert!(said.contains("1 件はまだ移せていません"), "{said}");
    assert!(sato.join("d.jpg").is_file());
    let waits = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| {
            m.pairs
                .read(cx)
                .pair()
                .is_some_and(|p| p.likeness.is_none())
        })
    };
    let merged = |app: &TestApp| {
        let ro = app.read(|cx| s.read(cx).ro());
        let got = pmm_db::verdicts::merged(&ro.lock().unwrap()).unwrap();
        got.into_iter().collect::<Vec<_>>()
    };
    assert_eq!((waits(&win), merged(&app)), (true, vec![(2, 1)]));
    press(&mut app, &mut win, "ctrl-2 ctrl-4 home");
    assert_eq!(two(&win).0, ["山田-Sato", "山田-Eve"]);

    // Ctrl+Z takes the decision back, though nothing moved
    press(&mut app, &mut win, "ctrl-z");
    assert!(merged(&app).is_empty() && !waits(&win));
    // N on one that waits does the same, and Ctrl+Z then merges them again
    press(&mut app, &mut win, "ctrl-2 ctrl-4 home y enter n");
    assert_eq!(
        (merged(&app), note(&app, &s)),
        (vec![], "「Sato」と「山田」の統合をやめました".into())
    );
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(merged(&app), [(2, 1)]);

    // Y again once the folder is back: what waited goes, and one Ctrl+Z undoes it with the decision
    std::fs::remove_file(base.join("山田")).unwrap();
    std::fs::rename(base.join("別の所"), base.join("山田")).unwrap();
    press(&mut app, &mut win, "ctrl-2 ctrl-4 home y");
    win.read(|m, cx| assert!(m.pairs.read(cx).asking().is_none()));
    assert!(base.join("山田\\d.jpg").is_file() && !sato.exists());
    assert_eq!(
        note(&app, &s),
        "「Sato」の残りから 1 件を「山田」へ移しました"
    );
    press(&mut app, &mut win, "ctrl-z");
    assert!(sato.join("d.jpg").is_file() && merged(&app).is_empty());
}

#[test]
fn three_thousand_persons_do_not_hold_the_people_screen_up() {
    let (_t, mut parts) = test_support::make("people-3k");
    // row by row with prepared statements: one long SQL text takes minutes
    let tx = parts.db.transaction().unwrap();
    tx.execute_batch(
        "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES (100, 'Pre', 'x.jpg', 'image', 'done');
         INSERT INTO frames (id, file_id, idx) VALUES (1, 100, 0);",
    )
    .unwrap();
    let run = |sql: &str, p: &[&dyn rusqlite::ToSql]| {
        tx.prepare_cached(sql).unwrap().execute(p).unwrap();
    };
    let mut file = 1000;
    for p in 10..3_010 {
        let name = format!("人{p:04}");
        let dir = format!("分類{:02}\\{name}", p % 40);
        run(
            "INSERT INTO persons (id, name, created_at) VALUES (?1, ?2, 't')",
            &[&p, &name],
        );
        run(
            "INSERT INTO folders (root, rel_dir, role, person_id, is_primary) VALUES ('人物別', ?1, 'person', ?2, 1)",
            &[&dir, &p],
        );
        run(
            "INSERT INTO faces (id, file_id, frame_id, x1, y1, x2, y2) VALUES (?1, 100, 1, 0, 0, 1, 1)",
            &[&p],
        );
        run("INSERT INTO person_reps VALUES (?1, 1, ?1, 1)", &[&p]);
        // the first has many files, in many folders
        let n = if p == 10 { 10_000 } else { 30 };
        for i in 0..n {
            file += 1;
            run(
                "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES (?1, '人物別', ?2, 'image', 'done')",
                &[&file, &format!("{dir}\\{:03}\\{i:05}.jpg", i / 20)],
            );
        }
    }
    tx.commit().unwrap();
    let mut app = TestApp::new();
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let mut win = app.open_window(move |window, cx| MainWindow::new(s, window, cx));
    win.draw();
    let start = std::time::Instant::now();
    win.simulate_keystrokes("ctrl-2");
    app.run_until_parked();
    win.draw();
    let opened = start.elapsed();
    win.read(|m, cx| {
        let p = m.people.read(cx);
        assert_eq!(p.listed().count(), 3_001, "with 山田");
        assert_eq!(p.person().unwrap().files.len(), 10_000);
        assert!(
            p.grid.read(cx).shown_rows().len() < 40,
            "only the rows in view"
        );
    });

    // to the end of the 10,000 files: the last file is in view, the first is not
    let start = std::time::Instant::now();
    win.update(|m, window, cx| {
        let f = m.people.read(cx).grid.focus_handle(cx);
        window.focus(&f, cx);
    });
    win.simulate_keystrokes("end");
    win.draw();
    let end_of_files = start.elapsed();
    let rows = people_rows(&win);
    assert_eq!(rows.last().unwrap().1.last(), Some(&11_000));
    assert!(rows.iter().all(|r| !r.1.contains(&1_001)));

    // through the people, a page at a time: the faces kept stay within the limit
    let start = std::time::Instant::now();
    for _ in 0..300 {
        win.simulate_keystrokes("pagedown");
        win.draw();
        app.run_until_parked();
    }
    let paged = start.elapsed();
    assert_eq!(listed(&win).1.as_deref(), Some("山田"));
    let kept = win.read(|m, cx| m.people.read(cx).faces.read(cx).kept());
    assert!(kept <= crate::everyone::FACES_KEPT + 50, "{kept} faces");

    let start = std::time::Instant::now();
    win.simulate_keystrokes("/");
    win.simulate_input("人0");
    win.draw();
    let narrowed = start.elapsed();
    assert_eq!(listed(&win).0.len(), 990);
    eprintln!(
        "3,000 persons: open {opened:?}, end of 10,000 files {end_of_files:?}, 300 pages {paged:?}, narrow {narrowed:?}"
    );
    // generous for a debug build; a freeze would take far longer
    for t in [opened, end_of_files, paged / 100, narrowed] {
        assert!(t < std::time::Duration::from_secs(3), "{t:?}");
    }
}

/// The main window on its 切り抜き screen (`ctrl-6`): a.jpg (with a.jpg.xmp) cut out of 撮影\v.mp4 at 75.4 s
/// (match 1, its frame drawn), b.jpg at 10 s and larger than the frame (match 2, no frame drawn), and a retreat
/// folder outside the roots.
fn grabs(
    app: &mut TestApp,
    name: &str,
    dry_moves: bool,
) -> (Temp, Entity<Session>, TestAppWindow<MainWindow>) {
    let (t, parts) = test_support::make(name);
    parts
        .db
        .execute_batch(
            "INSERT INTO files (id, root, rel_path, kind, width, height, size, duration, present) VALUES
                 (20, 'Pre', '撮影\\v.mp4', 'video', 1280, 720, 5000000, 90.0, 1);
             INSERT INTO framegrab_matches
                 (id, image_id, video_id, pts, coarse_sim, ncc, inliers, scale, not_grab, frame_thumb, status) VALUES
                 (1, 1, 20, 75.4, 0.91, 0.953, 40, 1.0, 0, 'thumbs/framegrab/1.jpg', 'open'),
                 (2, 2, 20, 10.0, 0.62, 0.711, 12, 1.8, 1, NULL, 'open');",
        )
        .unwrap();
    drop(parts);
    std::fs::write(t.nas().join("Pre").join("撮影").join("v.mp4"), "v").unwrap();
    test_support::write_jpeg(&t.data().join("thumbs/framegrab/1.jpg"), 32);
    let retreat = t.0.join("retreat");
    std::fs::create_dir_all(&retreat).unwrap();
    let toml = t.data().join("pmm.toml");
    let text = std::fs::read_to_string(&toml).unwrap()
        + &format!(
            "\n[move]\nretreat_dir = '{}'\nretreat_framegrab_dirname = '_grabs'\n",
            retreat.display()
        );
    std::fs::write(&toml, text).unwrap();
    let parts = crate::session::open(&t.data(), dry_moves, None).unwrap();
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| MainWindow::new(s2, window, cx));
    win.draw();
    press(app, &mut win, "ctrl-6");
    (t, s, win)
}

/// The matches listed, and the one shown.
fn grabs_listed(win: &TestAppWindow<MainWindow>) -> (Vec<i64>, Option<i64>) {
    win.read(|m, cx| {
        let g = m.grabs.read(cx);
        let ids = g.matches().iter().map(|m| m.id).collect();
        (ids, g.shown().map(|m| m.id))
    })
}

fn grab_status(app: &TestApp, s: &Entity<Session>) -> Vec<String> {
    let ro = app.read(|cx| s.read(cx).ro());
    let conn = ro.lock().unwrap();
    let mut stmt = conn
        .prepare("SELECT status FROM framegrab_matches ORDER BY id")
        .unwrap();
    stmt.query_map([], |r| r.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap()
}

#[test]
fn r_retreats_a_frame_grab_d_says_it_is_none_and_ctrl_z_takes_them_back_in_turn() {
    let mut app = TestApp::new();
    let (t, s, mut win) = grabs(&mut app, "grabs", false);
    let shoot = t.nas().join("Pre").join("撮影");
    let away = t.0.join("retreat").join("_grabs").join("Pre").join("撮影");
    assert_eq!(
        grabs_listed(&win),
        (vec![2, 1], Some(2)),
        "in the video's order"
    );
    let warned = win.read(|m, cx| m.grabs.read(cx).shown().map(|m| m.not_grab));
    assert_eq!(warned, Some(true));
    press(&mut app, &mut win, "right right");
    assert_eq!(grabs_listed(&win).1, Some(1));
    press(&mut app, &mut win, "home");
    assert_eq!(grabs_listed(&win).1, Some(2));
    // a held key goes from match to match, but decides nothing
    hold(&mut win, "d");
    hold(&mut win, "r");
    app.run_until_parked();
    assert_eq!(grab_status(&app, &s), ["open", "open"]);

    // O: the video, and where the frame is
    press(&mut app, &mut win, "o");
    let opened = win.read(|m, cx| m.grabs.read(cx).opened.clone());
    assert_eq!(opened, Some(shoot.join("v.mp4")));
    assert_eq!(note(&app, &s), "動画を開きました。0:10 のところです");

    // D: written, and the next one takes its place
    press(&mut app, &mut win, "d");
    assert_eq!(grab_status(&app, &s), ["open", "dismissed"]);
    assert_eq!(
        note(&app, &s),
        "「切り抜きではない」にしました（Ctrl+Z で戻せます）"
    );
    assert_eq!(grabs_listed(&win), (vec![1], Some(1)));

    // R: the image goes with its sidecar; the video stays
    press(&mut app, &mut win, "r");
    assert!(away.join("a.jpg").is_file() && away.join("a.jpg.xmp").is_file());
    assert!(!shoot.join("a.jpg").exists() && shoot.join("v.mp4").is_file());
    assert_eq!(grab_status(&app, &s), ["retreated", "dismissed"]);
    assert_eq!(note(&app, &s), "切り抜きの退避先 へ 1 件移しました");
    assert_eq!(grabs_listed(&win), (vec![], None));

    // Ctrl+Z: the retreat first, then D, and then there is nothing
    press(&mut app, &mut win, "ctrl-z");
    assert!(shoot.join("a.jpg").is_file() && shoot.join("a.jpg.xmp").is_file());
    assert_eq!(grab_status(&app, &s), ["open", "dismissed"]);
    assert_eq!(grabs_listed(&win).0, [1]);
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(grab_status(&app, &s), ["open", "open"]);
    assert_eq!(note(&app, &s), "「切り抜きではない」を取り消しました");
    assert_eq!(grabs_listed(&win).0, [2, 1]);
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(note(&app, &s), "戻すものがありません");
}

#[test]
fn a_shows_the_grabs_of_one_video_together_and_r_retreats_the_chosen_ones() {
    let mut app = TestApp::new();
    let (t, s, mut win) = grabs(&mut app, "grabs-together", false);
    let shoot = t.nas().join("Pre").join("撮影");
    let seen = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| {
            let g = m.grabs.read(cx);
            let all: Vec<i64> = g.together().iter().map(|m| m.id).collect();
            (all, g.chosen(cx))
        })
    };
    // 2 (b.jpg) is probably no frame grab: shown, not chosen
    press(&mut app, &mut win, "a");
    assert_eq!(seen(&win), (vec![2, 1], vec![1]));
    // the cursor is at the pair that was shown; Esc goes back to the one it is on then
    press(&mut app, &mut win, "right escape");
    assert_eq!((seen(&win).0, grabs_listed(&win).1), (vec![], Some(1)));
    press(&mut app, &mut win, "a left space");
    assert_eq!(seen(&win).1, [2, 1]);
    hold(&mut win, "r");
    app.run_until_parked();
    assert!(shoot.join("a.jpg").is_file());

    // none: nothing moves
    press(&mut app, &mut win, "a r");
    assert_eq!(seen(&win).1, [0; 0]);
    assert!(shoot.join("a.jpg").is_file());
    // one stays: it is still shown, and not chosen
    press(&mut app, &mut win, "right space r");
    assert_eq!(note(&app, &s), "切り抜きの退避先 へ 1 件移しました");
    assert!(!shoot.join("a.jpg").exists() && shoot.join("b.jpg").is_file());
    assert_eq!(seen(&win), (vec![2], vec![]));
    press(&mut app, &mut win, "ctrl-z");
    assert!(shoot.join("a.jpg").is_file());

    // both at once: back to the pairs (none is left), and both back with one Ctrl+Z
    press(&mut app, &mut win, "a r");
    assert_eq!(note(&app, &s), "切り抜きの退避先 へ 2 件移しました");
    assert_eq!((seen(&win).0, grabs_listed(&win)), (vec![], (vec![], None)));
    press(&mut app, &mut win, "ctrl-z");
    assert!(shoot.join("a.jpg").is_file() && shoot.join("b.jpg").is_file());
    assert_eq!(grabs_listed(&win).0, [2, 1]);
}

#[test]
fn dry_moves_only_plan_the_retreat_of_a_frame_grab() {
    let mut app = TestApp::new();
    let (t, s, mut win) = grabs(&mut app, "grabs-dry", true);
    press(&mut app, &mut win, "right r");
    assert_eq!(
        note(&app, &s),
        "切り抜きの退避先 へ 1 件を移す予定です（動かしていません）"
    );
    assert!(t.nas().join("Pre").join("撮影").join("a.jpg").is_file());
    assert_eq!(grab_status(&app, &s), ["open", "open"]);
    assert_eq!(grabs_listed(&win), (vec![2, 1], Some(1)));
}

#[test]
fn the_record_reads_afresh_when_shown_again() {
    let mut app = TestApp::new();
    let (t, s) = session(&mut app, "record-again");
    let mut w = watch(&mut app, &s, &t);
    w.simulate_keystrokes("1");
    app.run_until_parked();
    // a later operation on a.jpg, written without raising data_version
    let a_now = t.nas().join("人物別").join("山田").join("a.jpg");
    let db = || rusqlite::Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    db().execute(
        "INSERT INTO move_log (batch, seq, action, file_id, src, dst, state, reason, created_at, updated_at) \
         VALUES (2, 1, 'move', 1, ?1, 'x', 'done', 'manual', 't', 't')",
        [a_now.display().to_string()],
    )
    .unwrap();
    let mut win = app.open_window(move |window, cx| MainWindow::new(s, window, cx));
    win.draw();
    win.simulate_keystrokes("ctrl-8");
    app.run_until_parked();
    win.simulate_keystrokes("down");
    app.run_until_parked();
    win.read(|m, cx| {
        let r = m.record.read(cx);
        assert_eq!(r.selected_batch().unwrap().batch, 1);
        assert!(r.can_undo(cx).unwrap_err().contains("先に操作 2"));
    });
    db().execute("DELETE FROM move_log WHERE batch = 2", [])
        .unwrap();
    win.simulate_keystrokes("ctrl-9");
    win.simulate_keystrokes("ctrl-8");
    app.run_until_parked();
    win.read(|m, cx| {
        let r = m.record.read(cx);
        assert_eq!(r.batches().len(), 1);
        assert_eq!(r.selected_batch().unwrap().batch, 1, "the choice is kept");
        assert!(r.blockers().is_empty());
        assert!(r.can_undo(cx).is_ok(), "the old warning is gone");
        assert_eq!(r.error(), None);
    });
}

#[test]
fn the_name_box_of_the_people_screen_is_framed_while_it_has_the_focus() {
    let mut app = TestApp::new();
    let (_t, _s, mut win) = people(&mut app, "frames", "");
    let framed = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| m.people.read(cx).filter.read(cx).framed())
    };
    assert!(!framed(&win));
    win.simulate_keystrokes("/");
    win.draw();
    assert!(framed(&win));
    win.simulate_keystrokes("enter");
    win.draw();
    assert!(!framed(&win));
}

#[test]
fn m_in_the_watch_window_shows_the_same_folder_on_the_main_sort_screen() {
    let mut app = TestApp::new();
    let (t, parts) = test_support::make("open-in-main");
    parts
        .db
        .execute_batch(
            "INSERT INTO folders (root, rel_dir, role, needs_check) VALUES ('人物別', '未定', 'sort', 1);",
        )
        .unwrap();
    app.update(theme::init);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut main = app.open_window(move |window, cx| MainWindow::new(s2, window, cx));
    main.draw();
    // 「残り」 hides 撮影 (it has a candidate): opening it turns that off
    main.update(|m, _, cx| m.sort.update(cx, |s, cx| s.toggle_rest(cx)));
    let mut win = watch(&mut app, &s, &t);

    win.simulate_keystrokes("m");
    app.run_until_parked();
    let pre_shoot = ("Pre".to_owned(), "撮影".to_owned());
    main.read(|m, cx| {
        assert_eq!(m.screen, Screen::Sort);
        let sort = m.sort.read(cx);
        assert!(!sort.rest());
        assert_eq!(sort.folder(), Some(&pre_shoot));
    });

    // the root holds no file itself: the first folder under it
    let at = |path: std::path::PathBuf| Reading {
        folder: Some(path.display().to_string()),
        ..Reading::default()
    };
    main.update(|m, window, cx| m.show(Screen::Record, window, cx));
    win.update(|w, _, cx| w.set_reading(Some(at(t.nas().join("Pre"))), cx));
    win.simulate_keystrokes("m");
    app.run_until_parked();
    main.read(|m, cx| {
        assert_eq!(m.screen, Screen::Sort);
        assert_eq!(m.sort.read(cx).folder(), Some(&pre_shoot));
    });

    // a folder whose role is not decided says so, and M does nothing
    main.update(|m, window, cx| m.show(Screen::Record, window, cx));
    win.update(|w, _, cx| w.set_reading(Some(at(t.nas().join("人物別").join("未定"))), cx));
    win.read(|w, _| {
        assert_eq!(w.view().kind, pmm_domain::sorting::ViewKind::Unchecked);
        assert_eq!(w.view().title, "人物別\\未定");
    });
    win.draw();
    win.simulate_keystrokes("m");
    app.run_until_parked();
    main.read(|m, _| assert_eq!(m.screen, Screen::Record));
    // a decided one is outside as before
    win.update(|w, _, cx| w.set_reading(Some(at(t.nas().join("人物別").join("山田"))), cx));
    win.read(|w, _| assert_eq!(w.view().kind, pmm_domain::sorting::ViewKind::Outside));
}

fn pictures(app: &TestApp, s: &Entity<Session>) -> u64 {
    app.read(|cx| s.read(cx).pictures)
}

#[test]
fn the_sort_screen_asks_thumbs_for_the_files_not_analysed_it_cannot_show() {
    let mut app = TestApp::new();
    let (t, s, mut win) = sort_screen_with(&mut app, "thumbs", |t, parts| {
        parts.worker = Some(test_support::fake_worker(t));
        let d = t.nas().join("Pre").join("別");
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("e.jpg"), "e").unwrap();
        parts
            .db
            .execute_batch(
                "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES (6, 'Pre', '別\\e.jpg', 'image', 'pending');",
            )
            .unwrap();
    });
    // 別: d.jpg (4, analysed) and e.jpg (6, not), neither with a thumbnail
    win.simulate_keystrokes("j");
    win.read(|w, _| assert_eq!(w.shown(), [4, 6]));
    until(&mut app, "thumbs ends", |app| {
        win.draw();
        pictures(app, &s) == 1
    });
    let args = test_support::fake_args(&t);
    assert_eq!(args.len(), 1, "{args:?}");
    assert!(
        args[0].starts_with("thumbs --data-dir") && args[0].ends_with("--file-ids [6]"),
        "only the file not analysed: {args:?}"
    );

    // the thumbnail is there now; the grid shows it once a thumbs job ended again, and 6 is not asked twice
    test_support::write_jpeg(&pmm_media::face::thumb_path(&t.data(), 6), 64);
    app.update(|cx| s.update(cx, |s, cx| s.ask_thumbs([99], cx)));
    until(&mut app, "the thumbnail is shown", |app| {
        win.draw();
        pictures(app, &s) == 2 && win.read(|w, cx| w.grid.read(cx).visible_loaded()) == (1, 2)
    });
    let args = test_support::fake_args(&t);
    assert_eq!(args.len(), 2, "{args:?}");
    assert!(args[1].ends_with("--file-ids [99]"), "{args:?}");
}

#[test]
fn faces_without_a_crop_are_asked_of_crops_and_read_again_once_made() {
    let mut app = TestApp::new();
    let (t, mut parts) = test_support::make("crops");
    parts.worker = Some(test_support::fake_worker(&t));
    parts
        .db
        .execute_batch(
            "UPDATE files SET width = 64, height = 64 WHERE id = 1;
             INSERT INTO frames (id, file_id, idx) VALUES (100, 1, 0);
             INSERT INTO faces (id, file_id, frame_id, x1, y1, x2, y2) VALUES (10, 1, 100, 16, 16, 48, 48);",
        )
        .unwrap();
    test_support::write_jpeg(&pmm_media::face::thumb_path(&t.data(), 1), 64);
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let faces = app.update(|cx| cx.new(|cx| FaceCache::new(s.clone(), cx)));
    // 99 is no face: nothing to ask for it
    app.update(|cx| faces.update(cx, |f, cx| f.want([10, 99, 10], cx)));
    until(&mut app, "crops ends", |app| pictures(app, &s) == 1);
    let args = test_support::fake_args(&t);
    assert_eq!(args.len(), 1, "{args:?}");
    assert!(
        args[0].starts_with("crops --data-dir") && args[0].ends_with("--face-ids [10] --size 160"),
        "{args:?}"
    );
    app.read(|cx| {
        let f = faces.read(cx);
        assert!(f.is_cut(10));
        assert!(f.get(10).is_some(), "cut from the thumbnail meanwhile");
        assert!(f.get(99).is_none());
    });

    // the crop is there now; it is read once a job of the CPU slot ended again, and 10 is not asked twice
    let crop = pmm_media::face::crop_path(&t.data(), 10, pmm_media::face::CROP_PX);
    test_support::write_jpeg(&crop, pmm_media::face::CROP_PX);
    app.update(|cx| s.update(cx, |s, cx| s.ask_thumbs([99], cx)));
    until(&mut app, "the crop is read", |app| {
        pictures(app, &s) == 2 && app.read(|cx| !faces.read(cx).is_cut(10))
    });
    assert_eq!(test_support::fake_ran(&t), ["crops", "thumbs"]);
    let kinds: Vec<JobKind> = app.read(|cx| s.read(cx).jobs.iter().map(|j| j.kind).collect());
    assert_eq!(kinds, [JobKind::Thumbs, JobKind::Crops]);
}

/// 山田 and Sato on the 検索 screen, with a stand-in for `serve`.
fn search(app: &mut TestApp, name: &str) -> (Temp, Entity<Session>, TestAppWindow<MainWindow>) {
    let (t, s, mut win) = people_to_change(app, name);
    let worker = test_support::fake_serve(&t);
    app.update(|cx| s.update(cx, |s, _| s.worker = Some(worker)));
    press(app, &mut win, "ctrl-7");
    (t, s, win)
}

/// Drops a file holding `text` on the screen; returns its path.
fn drop_file(
    app: &mut TestApp,
    win: &mut TestAppWindow<MainWindow>,
    t: &Temp,
    name: &str,
    text: &str,
) -> std::path::PathBuf {
    let path = t.0.join(name);
    std::fs::write(&path, text).unwrap();
    let position = point(px(500.), px(300.));
    let paths = ExternalPaths([path.clone()].into_iter().collect());
    win.draw();
    win.simulate_event(FileDropEvent::Entered { position, paths });
    win.draw();
    win.simulate_event(FileDropEvent::Submit { position });
    app.run_until_parked();
    win.draw();
    path
}

/// The faces found and the chosen one, the persons, the files, and what went wrong.
type SearchSeen = (
    (Option<usize>, Option<usize>),
    Vec<i64>,
    Vec<u32>,
    Option<String>,
);

fn searched(win: &TestAppWindow<MainWindow>) -> SearchSeen {
    win.read(|m, cx| {
        let s = m.search.read(cx);
        assert_eq!(s.doing(), None);
        (
            s.faces(),
            s.persons().iter().map(|p| p.person_id).collect(),
            s.grid.read(cx).items(),
            s.error().map(str::to_owned),
        )
    })
}

/// The copies left in the data_dir.
fn copies(t: &Temp) -> usize {
    std::fs::read_dir(t.data().join(crate::search::TMP_DIR)).map_or(0, |d| d.count())
}

#[test]
fn a_dropped_picture_gives_its_faces_and_the_chosen_one_persons_and_files() {
    let mut app = TestApp::new();
    let (t, s, mut win) = search(&mut app, "search");
    let floor = app.read(|cx| s.read(cx).settings.people.review_threshold);

    let given = drop_file(&mut app, &mut win, &t, "誰か.JPG", "same faces=2");
    // two faces: the owner chooses; the file of the same content is there already
    assert_eq!(searched(&win), ((Some(2), None), vec![], vec![1], None));
    assert_eq!(copies(&t), 0, "the copy is gone once it answered");
    assert_eq!(std::fs::read_to_string(&given).unwrap(), "same faces=2");

    // the first face: the same file is not listed twice, nor one no longer there
    press(&mut app, &mut win, "right");
    assert_eq!(
        searched(&win),
        ((Some(2), Some(0)), vec![2, 1], vec![1, 13, 10], None)
    );
    press(&mut app, &mut win, "right");
    assert_eq!(searched(&win), ((Some(2), Some(1)), vec![], vec![1], None));
    press(&mut app, &mut win, "left");
    let asked = test_support::served(&t);
    let file = |m: &str| (m.to_owned(), "same faces=2".to_owned());
    let face = |i: usize| ("search".to_owned(), format!("[{i}, {floor:?}]"));
    assert_eq!(
        asked,
        [
            file("same_content"),
            file("extract_faces"),
            face(0),
            face(1),
            face(0)
        ]
    );

    // O: the clicked file in Explorer
    win.update(|m, _, cx| {
        let grid = m.search.read(cx).grid.clone();
        grid.update(cx, |g, cx| g.click(1, false, cx));
    });
    press(&mut app, &mut win, "o");
    let opened = win.read(|m, cx| m.search.read(cx).opened.clone());
    let sato = t.nas().join("人物別").join("女優\\Sato\\d.jpg");
    assert_eq!(opened, Some(sato));

    // Enter: the person on 人物, also when the box there hides them
    press(&mut app, &mut win, "ctrl-2 /");
    win.simulate_input("sato");
    press(&mut app, &mut win, "enter ctrl-7 down enter");
    win.read(|m, _| assert_eq!(m.screen, Screen::People));
    assert_eq!(
        listed(&win),
        (vec!["Sato".into(), "山田".into()], Some("山田".into()))
    );
}

#[test]
fn a_pasted_picture_or_file_is_searched_with_and_one_face_is_chosen_at_once() {
    let mut app = TestApp::new();
    let (t, _s, mut win) = search(&mut app, "search-paste");
    // nothing to paste
    press(&mut app, &mut win, "ctrl-v");
    let why = searched(&win).3.unwrap();
    assert!(why.starts_with("貼り付けられる画像がありません"), "{why}");

    let image = Image::from_bytes(ImageFormat::Png, b"faces=1".to_vec());
    app.write_to_clipboard(ClipboardItem::new_image(&image));
    press(&mut app, &mut win, "ctrl-v");
    assert_eq!(
        searched(&win),
        ((Some(1), Some(0)), vec![2, 1], vec![13, 1, 10], None)
    );
    assert_eq!(copies(&t), 0);

    // a file copied in Explorer; what was found before is gone
    let path = t.0.join("none.mp4");
    std::fs::write(&path, "faces=0").unwrap();
    app.write_to_clipboard(ClipboardItem {
        entries: vec![gpui::ClipboardEntry::ExternalPaths(ExternalPaths(
            [path].into_iter().collect(),
        ))],
    });
    press(&mut app, &mut win, "ctrl-v");
    assert_eq!(searched(&win), ((Some(0), None), vec![], vec![], None));
    assert_eq!(copies(&t), 0);
}

#[test]
fn a_search_that_cannot_be_done_says_why_and_leaves_no_copy() {
    let mut app = TestApp::new();
    let (t, s, mut win) = search(&mut app, "search-fails");
    drop_file(&mut app, &mut win, &t, "x.txt", "faces=1");
    let why = |win: &TestAppWindow<MainWindow>| searched(win).3.unwrap();
    assert_eq!(why(&win), "画像か動画のファイルを落としてください");
    drop_file(&mut app, &mut win, &t, "x.jpg", "refuse");
    assert_eq!(why(&win), "作り物の誤りです");
    assert_eq!((copies(&t), test_support::served(&t).len()), (0, 2));

    // a GPU job: `serve` gives way, and is not started while it runs
    app.update(|cx| s.update(cx, |s, cx| s.start(JobKind::Analyze, cx)));
    drop_file(&mut app, &mut win, &t, "x.jpg", "faces=1");
    assert!(why(&win).starts_with("「解析」が GPU を使っています"));
    assert_eq!((copies(&t), test_support::served(&t).len()), (0, 2));
    until(&mut app, "analyze runs", |app| {
        app.read(|cx| s.read(cx).running_jobs().next().is_some())
    });
    app.update(|cx| s.update(cx, |s, cx| s.cancel_job(cx)));
    until(&mut app, "analyze ends", |app| {
        app.read(|cx| s.read(cx).jobs.iter().all(|j| j.over()))
    });
    drop_file(&mut app, &mut win, &t, "x.jpg", "faces=1");
    assert_eq!(searched(&win).1, [2, 1], "started again");

    app.update(|cx| s.update(cx, |s, _| s.worker = None));
    drop_file(&mut app, &mut win, &t, "x.jpg", "faces=1");
    assert!(why(&win).starts_with("pmm-worker が見つかりません"));
}
