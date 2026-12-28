//! The M3 run-through (M3 plan 3.12 and chapter 5, with 切り抜き of M4 plan 4.8) on the demo `pmm-worker demo`
//! makes: the real worker makes the candidates, the keys decide about them on the main window's screens, everything
//! is undone newest first, and the folder tree and the database are as they were. Then 検索 (M4 plan 4.12): the real
//! `serve` finds the faces the demo draws. Made-up data only, in a temporary folder.
//!
//! It needs `worker\.venv` (scripts\setup_env.ps1), as scripts\check.ps1 does. No GPU and no models.
//!
//! Tests that run the real worker belong here and nowhere else: when only worker\ changed, scripts\check.ps1 runs just
//! these, by the name of this module.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::process::Command;

use gpui::{AppContext, TestApp, TestAppWindow};
use rusqlite::Connection;

use crate::main_window::{MainWindow, Screen};
use crate::record::in_effect;
use crate::screen_tests::{click_files, listed, note, odd, press, two};
use crate::session::{self, Session, WorkerCommand};
use crate::test_support::Temp;
use crate::theme;

fn worker_exe() -> PathBuf {
    let exe = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("..\\..\\..\\worker\\.venv\\Scripts\\pmm-worker.exe");
    assert!(
        exe.is_file(),
        "{} がありません。先に pwsh -File scripts\\setup_env.ps1 を実行してください",
        exe.display()
    );
    exe
}

fn worker(args: &[&str]) {
    let exe = worker_exe();
    let got = Command::new(exe).args(args).output().unwrap();
    assert!(
        got.status.success(),
        "pmm-worker {args:?}\n{}\n{}",
        String::from_utf8_lossy(&got.stdout),
        String::from_utf8_lossy(&got.stderr)
    );
}

/// Every folder (`None`) and file (its bytes) below `dir`.
fn tree(dir: &Path) -> BTreeMap<PathBuf, Option<Vec<u8>>> {
    let mut out = BTreeMap::new();
    let mut left = vec![dir.to_owned()];
    while let Some(d) = left.pop() {
        for e in std::fs::read_dir(&d).unwrap() {
            let p = e.unwrap().path();
            if p.is_dir() {
                left.push(p.clone());
                out.insert(p, None);
            } else {
                let bytes = std::fs::read(&p).unwrap();
                out.insert(p, Some(bytes));
            }
        }
    }
    out
}

fn rows(c: &Connection, sql: &str) -> Vec<String> {
    let mut st = c.prepare(sql).unwrap();
    let n = st.column_count();
    st.query_map([], |r| {
        let cells: Result<Vec<_>, _> = (0..n)
            .map(|i| r.get::<_, rusqlite::types::Value>(i))
            .collect();
        Ok(format!("{:?}", cells?))
    })
    .unwrap()
    .collect::<Result<_, _>>()
    .unwrap()
}

/// What the owner sees of the database: all but the records (move_log, worker_runs, what was revoked) and the ids
/// of the runs.
fn state(c: &Connection) -> Vec<(&'static str, Vec<String>)> {
    [
        "SELECT * FROM files ORDER BY id",
        "SELECT * FROM persons ORDER BY id",
        "SELECT id, root, rel_dir, role, role_source, needs_check, person_id, is_primary FROM folders
             WHERE present = 1 ORDER BY id",
        "SELECT kind, a_person, b_person, file_id FROM verdicts WHERE revoked_at IS NULL ORDER BY id",
        "SELECT file_id, rank, person_id, round(score, 5), via FROM match_candidates ORDER BY file_id, rank",
        "SELECT person_id, rank, face_id FROM person_reps ORDER BY person_id, rank",
        "SELECT a_person, b_person, round(score, 5) FROM person_pairs ORDER BY a_person, b_person",
        "SELECT file_id, person_id, best_other_person, reason FROM member_outliers ORDER BY file_id",
        "SELECT id, image_id, video_id, status, decided_at FROM framegrab_matches ORDER BY id",
    ]
    .into_iter()
    .map(|sql| (sql, rows(c, sql)))
    .collect()
}

/// Goes down the persons of 混入候補 until the one whose only outlier is `file`.
fn go_to_outlier(app: &mut TestApp, win: &mut TestAppWindow<MainWindow>, file: i64) {
    press(app, win, "home");
    for _ in 0..odd(win).0.len() {
        if odd(win).1 == [file as u32] {
            return;
        }
        press(app, win, "down");
    }
    panic!("{file} is not among the outliers: {:?}", odd(win));
}

/// Shows the person named `name` on 人物.
fn go_to_person(app: &mut TestApp, win: &mut TestAppWindow<MainWindow>, name: &str) {
    press(app, win, "ctrl-2 / escape /"); // Esc clears what was typed before
    win.simulate_input(name);
    press(app, win, "enter");
    assert_eq!(listed(win).1.as_deref(), Some(name));
}

#[test]
fn a_data_dir_made_by_init_opens() {
    let t = Temp(std::env::temp_dir().join(format!("pmm-ui-test-init-{}", std::process::id())));
    let _ = std::fs::remove_dir_all(&t.0);
    std::fs::create_dir_all(t.data()).unwrap();
    std::fs::create_dir_all(t.nas()).unwrap();
    let (data, nas) = (
        t.data().display().to_string(),
        t.nas().display().to_string(),
    );
    worker(&["init", "--data-dir", &data, "--person-root", &nas]);
    let parts = session::open(&t.data(), false, None).unwrap();
    assert_eq!(parts.settings.roots.len(), 1);
    assert_eq!(parts.settings.data_dir.as_deref(), Some(data.as_str()));
    let mut app = TestApp::new();
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    app.read(|cx| {
        let s = s.read(cx);
        assert!(s.error.is_none() && s.index.is_empty() && s.moves_for_real());
    });
}

#[test]
fn the_demo_is_decided_by_keys_and_undone_to_what_it_was() {
    let t = Temp(std::env::temp_dir().join(format!("pmm-ui-test-demo-{}", std::process::id())));
    let _ = std::fs::remove_dir_all(&t.0);
    std::fs::create_dir_all(&t.0).unwrap();
    worker(&["demo", "--to", &t.0.display().to_string()]);
    let data = t.data().display().to_string();
    let candidates = || worker(&["match-people", "--data-dir", &data, "--cpu"]);
    candidates();

    let db = Connection::open(t.data().join(pmm_db::DB_NAME)).unwrap();
    let before = (tree(&t.nas()), state(&db));
    let file = |name: &str| -> i64 {
        db.query_row(
            "SELECT id FROM files WHERE rel_path LIKE '%\\' || ?1",
            [name],
            |r| r.get(0),
        )
        .unwrap()
    };

    let mut app = TestApp::new();
    app.update(theme::init);
    let parts = session::open(&t.data(), false, None).unwrap();
    let s = app.update(|cx| cx.new(|cx| Session::new(parts, cx)));
    let s2 = s.clone();
    let mut win = app.open_window(move |window, cx| MainWindow::new(s2, window, cx));
    win.draw();
    let base = t.nas().join("人物別");

    // 混入候補: X to the one it looks more like, K on the one that is right
    press(&mut app, &mut win, "ctrl-5");
    assert_eq!(odd(&win).0.len(), 3, "{:?}", odd(&win));
    go_to_outlier(&mut app, &mut win, file("IMG_2901.jpg"));
    press(&mut app, &mut win, "right x enter");
    assert!(base.join("俳優\\高橋りお\\IMG_2901.jpg").is_file());
    go_to_outlier(&mut app, &mut win, file("IMG_4901.jpg"));
    press(&mut app, &mut win, "right k");
    assert!(note(&app, &s).contains("鈴木あや で合っている"));
    assert_eq!(odd(&win).0.len(), 1);

    // 統合候補: Y on the most alike two, N on the others
    press(&mut app, &mut win, "ctrl-4");
    assert_eq!(two(&win).0.len(), 2, "{:?}", two(&win));
    press(&mut app, &mut win, "y enter");
    assert!(note(&app, &s).contains("に統合し、3 件移しました"));
    let homes = ["アイドル\\ソロ\\小林まい", "俳優\\小林舞"].map(|h| base.join(h));
    assert_eq!(homes.iter().filter(|h| h.exists()).count(), 1);
    press(&mut app, &mut win, "n");
    assert!(note(&app, &s).contains("を別人にしました"));
    assert!(two(&win).0.is_empty());

    // 人物: a new name, then another category; and a file out to Pre\外した
    go_to_person(&mut app, &mut win, "田中ゆい");
    press(&mut app, &mut win, "f2");
    win.simulate_input("田中 結衣");
    press(&mut app, &mut win, "enter g");
    win.simulate_input("俳優");
    press(&mut app, &mut win, "enter");
    assert!(base.join("俳優\\田中 結衣\\IMG_3001.jpg").is_file());
    assert!(!base.join("アイドル\\ソロ\\田中ゆい").exists());
    go_to_person(&mut app, &mut win, "山田花子");
    click_files(&mut win, &[0]);
    press(&mut app, &mut win, "x enter");
    assert!(t.nas().join("Pre\\外した\\IMG_1001.jpg").is_file());
    assert!(
        t.nas().join("Pre\\外した\\IMG_1001.xmp").is_file(),
        "with its sidecar"
    );

    // 切り抜き: D on the one larger than the frame, R on the one cut out as it is
    let genre = t.nas().join("ジャンル別\\風景");
    let grabs = |win: &TestAppWindow<MainWindow>| -> Vec<(i64, bool)> {
        win.read(|m, cx| {
            let g = m.grabs.read(cx);
            g.matches().iter().map(|m| (m.id, m.not_grab)).collect()
        })
    };
    press(&mut app, &mut win, "ctrl-6");
    assert_eq!(grabs(&win), [(1, false), (2, true)], "in the video's order");
    press(&mut app, &mut win, "right d");
    assert_eq!(grabs(&win), [(1, false)]);
    press(&mut app, &mut win, "r");
    assert!(
        note(&app, &s).contains("へ 1 件移しました"),
        "{}",
        note(&app, &s)
    );
    assert!(!genre.join("海_0002 のコマ.jpg").exists());
    assert!(genre.join("海_0002.mp4").is_file() && genre.join("海_0003.jpg").is_file());
    assert!(grabs(&win).is_empty());

    // what was decided does not come again; the one left alone does
    candidates();
    let count = |sql: &str| -> i64 { db.query_row(sql, [], |r| r.get(0)).unwrap() };
    assert_eq!(count("SELECT count(*) FROM person_pairs"), 0);
    assert_eq!(
        rows(&db, "SELECT file_id FROM member_outliers"),
        [format!("[Integer({})]", file("IMG_1901.jpg"))]
    );
    assert_ne!(before.0, tree(&t.nas()));

    // 記録: every operation, the newest first; then the decisions that moved nothing
    press(&mut app, &mut win, "ctrl-8 home");
    let reasons: Vec<String> = win.read(|m, cx| {
        let r = m.record.read(cx);
        r.batches().iter().map(|b| b.reason.clone()).collect()
    });
    assert_eq!(
        reasons,
        ["framegrab", "split", "category", "rename", "merge", "split"]
    );
    for _ in &reasons {
        press(&mut app, &mut win, "u down");
    }
    win.read(|m, cx| {
        let left = m.record.read(cx);
        assert!(
            !left.batches().iter().any(in_effect),
            "{:?}",
            left.batches()
        );
    });
    assert!(genre.join("海_0002 のコマ.jpg").is_file());
    press(&mut app, &mut win, "ctrl-6");
    assert_eq!(grabs(&win), [(1, false)], "retreated no more");
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(grabs(&win), [(1, false), (2, true)]);
    press(&mut app, &mut win, "ctrl-4 ctrl-z");
    assert_eq!(two(&win).0.len(), 0, "the candidates are old still");
    press(&mut app, &mut win, "ctrl-z");
    assert_eq!(
        count("SELECT count(*) FROM verdicts WHERE revoked_at IS NULL"),
        0
    );
    candidates();

    let after = (tree(&t.nas()), state(&db));
    let names = |t: &BTreeMap<PathBuf, Option<Vec<u8>>>| t.keys().cloned().collect::<Vec<_>>();
    assert_eq!(names(&after.0), names(&before.0));
    assert!(after.0 == before.0, "the files' contents");
    for (b, a) in before.1.iter().zip(&after.1) {
        assert_eq!(a, b);
    }

    // 検索: the real worker from here on
    app.update(|cx| {
        s.update(cx, |s, cx| {
            s.worker = Some(WorkerCommand {
                program: worker_exe(),
                args: Vec::new(),
            });
            s.reload(cx);
        })
    });
    let give = |app: &mut TestApp, win: &mut TestAppWindow<MainWindow>, path: PathBuf| {
        win.update(|m, _, cx| m.search.update(cx, |s, cx| s.give_files(&[path], cx)));
        app.run_until_parked();
        win.draw();
    };
    let person = |name: &str| -> i64 {
        db.query_row("SELECT id FROM persons WHERE name = ?1", [name], |r| {
            r.get(0)
        })
        .unwrap()
    };
    // the faces found and the chosen one, the most alike person, and the files
    let seen = |win: &TestAppWindow<MainWindow>| {
        win.read(|m, cx| {
            let s = m.search.read(cx);
            assert_eq!((s.doing(), s.error()), (None, None));
            let first = s.persons().first().map(|p| p.person_id);
            (s.faces(), first, s.grid.read(cx).items())
        })
    };
    press(&mut app, &mut win, "ctrl-7");
    // one face, of a picture that is there twice: both come first
    give(
        &mut app,
        &mut win,
        base.join("アイドル\\グループA\\山田花子\\IMG_1001.jpg"),
    );
    let (faces, first, files) = seen(&win);
    assert_eq!(
        (faces, first),
        ((Some(1), Some(0)), Some(person("山田花子")))
    );
    let mut same = [file("IMG_1001.jpg"), file("IMG_1001 のコピー.jpg")].map(|f| f as u32);
    same.sort();
    assert_eq!(files[..2], same);
    assert!(files.len() > 4, "and others of the person: {files:?}");
    // two faces: one of each
    give(&mut app, &mut win, base.join("集合写真\\集合_0004.jpg"));
    assert_eq!(seen(&win).0, (Some(2), None));
    let mut two = Vec::new();
    for _ in 0..2 {
        press(&mut app, &mut win, "right");
        two.extend(seen(&win).1);
    }
    two.sort();
    let mut both = ["鈴木あや", "高橋りな"].map(person);
    both.sort();
    assert_eq!(two, both);
    // a video
    give(
        &mut app,
        &mut win,
        t.nas().join("Pre\\2024-05 撮影\\MOV_0107.mp4"),
    );
    assert_eq!(seen(&win).1, Some(person("山田花子")));
    press(&mut app, &mut win, "enter");
    win.read(|m, _| assert_eq!(m.screen, Screen::People));
    assert_eq!(listed(&win).1.as_deref(), Some("山田花子"));
    let left = std::fs::read_dir(t.data().join(crate::search::TMP_DIR)).unwrap();
    assert_eq!(left.count(), 0, "no copy is left");
    assert!(tree(&t.nas()) == before.0, "nothing given is changed");
}
