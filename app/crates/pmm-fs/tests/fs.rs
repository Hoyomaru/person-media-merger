//! Moving, cleaning up and undoing in a temporary folder with a made-up database (M1 plan 1.8 to 1.10). Never
//! touches a real folder or database.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use rusqlite::{Connection, params};

use pmm_core::config::Settings;
use pmm_fs::{Action, Item, Sidecar, UndoError, plan_moves};

const SCHEMA_SQL: &str = include_str!("../../../../schema/pmm.sql");

/// A temporary folder with two roots (`P`: people, `Pre`: to sort), a retreat folder and a database.
struct Env {
    dir: PathBuf,
    settings: Settings,
    conn: Connection,
}

impl Env {
    fn new() -> Env {
        static N: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "pmm-fs-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&dir);
        for d in ["person", "pre", "retreat"] {
            std::fs::create_dir_all(dir.join(d)).unwrap();
        }
        let s = dir.to_string_lossy().into_owned();
        let settings = Settings::from_toml(&format!(
            "[[roots]]\nname = 'P'\npath = '{s}\\person'\nkind = 'person'\n\n\
             [[roots]]\nname = 'Pre'\npath = '{s}\\pre'\nkind = 'unsorted'\n\n\
             [move]\nretreat_dir = '{s}\\retreat'\n"
        ))
        .unwrap();
        let mut conn = Connection::open(dir.join("pmm.sqlite")).unwrap();
        conn.execute_batch("PRAGMA foreign_keys=ON").unwrap();
        let tx = conn.transaction().unwrap();
        tx.execute_batch(SCHEMA_SQL).unwrap();
        tx.commit().unwrap();
        Env {
            dir,
            settings,
            conn,
        }
    }

    /// The absolute path of `rel` in the temporary folder.
    fn p(&self, rel: &str) -> String {
        format!("{}\\{rel}", self.dir.to_string_lossy())
    }

    /// A file on the disk with `text` in it, and its `files` row (when under a root).
    fn file(&self, rel: &str, text: &str) -> i64 {
        let path = self.p(rel);
        std::fs::create_dir_all(Path::new(&path).parent().unwrap()).unwrap();
        std::fs::write(&path, text).unwrap();
        let (root, rel) = pmm_core::paths::split(
            self.settings.roots.iter().map(|r| (&r.name, &r.path)),
            &path,
        )
        .unwrap();
        self.conn
            .execute(
                "INSERT INTO files (root, rel_path, kind) VALUES (?1, ?2, 'image')",
                params![root, rel],
            )
            .unwrap();
        self.conn.last_insert_rowid()
    }

    fn read(&self, rel: &str) -> Option<String> {
        std::fs::read_to_string(self.p(rel)).ok()
    }

    fn is_dir(&self, rel: &str) -> bool {
        Path::new(&self.p(rel)).is_dir()
    }

    fn place(&self, id: i64) -> (String, String, i64) {
        self.conn
            .query_row(
                "SELECT root, rel_path, present FROM files WHERE id = ?1",
                [id],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .unwrap()
    }

    /// (action, src relative to the folder, dst relative to it, state) of every row of `batch`.
    fn log(&self, batch: i64) -> Vec<(String, String, String, String)> {
        let base = format!("{}\\", self.dir.to_string_lossy());
        let rel = |p: String| p.strip_prefix(&base).map(str::to_owned).unwrap_or(p);
        self.conn
            .prepare("SELECT action, src, dst, state FROM move_log WHERE batch = ?1 ORDER BY seq")
            .unwrap()
            .query_map([batch], |r| {
                Ok((r.get(0)?, rel(r.get(1)?), rel(r.get(2)?), r.get(3)?))
            })
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
    }

    fn data_version(&self) -> i64 {
        self.conn
            .query_row(
                "SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'data_version'",
                [],
                |r| r.get(0),
            )
            .unwrap()
    }

    fn item(&self, id: Option<i64>, src: &str, dst_dir: &str) -> Item {
        Item {
            action: Action::Move,
            file_id: id,
            src: self.p(src),
            dst_dir: self.p(dst_dir),
            sidecars: Vec::new(),
        }
    }

    fn move_items(&mut self, items: &[Item]) -> pmm_fs::Report {
        let plan = plan_moves(items);
        assert!(plan.refused.is_empty(), "{:?}", plan.refused);
        pmm_fs::run(&mut self.conn, &self.settings, &plan, "sort").unwrap()
    }
}

impl Drop for Env {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn row(a: &str, s: &str, d: &str, st: &str) -> (String, String, String, String) {
    (a.into(), s.into(), d.into(), st.into())
}

// ----- 1.8 moving -----

#[test]
fn a_move_is_recorded_and_the_row_follows_the_file() {
    let mut env = Env::new();
    let id = env.file(r"pre\a\x.jpg", "x");
    env.file(r"pre\a\y.jpg", "y"); // keeps the folder
    let report = env.move_items(&[env.item(Some(id), r"pre\a\x.jpg", r"person\Alice")]);
    assert_eq!(report.moved, 1);
    assert!(report.failed.is_empty());
    assert_eq!(env.read(r"person\Alice\x.jpg").as_deref(), Some("x"));
    assert_eq!(env.read(r"pre\a\x.jpg"), None);
    assert_eq!(
        env.log(report.batch.unwrap()),
        vec![
            row("mkdir", r"person\Alice", r"person\Alice", "done"),
            row("move", r"pre\a\x.jpg", r"person\Alice\x.jpg", "done"),
        ]
    );
    assert_eq!(env.place(id), ("P".into(), r"Alice\x.jpg".into(), 1));
    // the folder the app made gets its row; data_version tells the screens
    let folder: i64 = env
        .conn
        .query_row(
            "SELECT COUNT(*) FROM folders WHERE root = 'P' AND rel_dir = 'Alice' AND present = 1",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(folder, 1);
    assert_eq!(env.data_version(), 1);
}

#[test]
fn a_taken_name_is_numbered_by_name_key() {
    let mut env = Env::new();
    env.file(r"person\Alice\X.JPG", "there");
    let a = env.file(r"pre\a\x.jpg", "a");
    let b = env.file(r"pre\b\x.jpg", "b");
    let report = env.move_items(&[
        env.item(Some(a), r"pre\a\x.jpg", r"person\Alice"),
        env.item(Some(b), r"pre\b\x.jpg", r"person\Alice"),
    ]);
    assert_eq!(report.moved, 2);
    assert_eq!(env.read(r"person\Alice\X.JPG").as_deref(), Some("there"));
    assert_eq!(env.read(r"person\Alice\x (2).jpg").as_deref(), Some("a"));
    assert_eq!(env.read(r"person\Alice\x (3).jpg").as_deref(), Some("b"));
    assert_eq!(env.place(b).1, r"Alice\x (3).jpg");
}

#[test]
fn a_sidecar_goes_with_its_file_and_takes_the_same_number() {
    let mut env = Env::new();
    env.file(r"person\Alice\x.jpg", "there");
    env.file(r"person\Alice\x (2).jpg.xmp", "a stray sidecar");
    let id = env.file(r"pre\a\x.jpg", "x");
    let side = env.file(r"pre\a\x.jpg.xmp", "xmp");
    let mut item = env.item(Some(id), r"pre\a\x.jpg", r"person\Alice");
    item.sidecars.push(Sidecar {
        file_id: Some(side),
        src: env.p(r"pre\a\x.jpg.xmp"),
    });
    let report = env.move_items(&[item]);
    assert_eq!(report.moved, 2);
    // (2) is free for the photo but not for its sidecar: both take (3)
    assert_eq!(env.read(r"person\Alice\x (3).jpg").as_deref(), Some("x"));
    assert_eq!(
        env.read(r"person\Alice\x (3).jpg.xmp").as_deref(),
        Some("xmp")
    );
    assert_eq!(env.place(side).1, r"Alice\x (3).jpg.xmp");
}

#[test]
fn a_taken_destination_or_a_missing_source_fails_and_the_rest_go_on() {
    let mut env = Env::new();
    let a = env.file(r"pre\a\a.jpg", "a");
    let a_side = env.file(r"pre\a\a.srt", "srt");
    let b = env.file(r"pre\a\b.jpg", "b");
    let c = env.file(r"pre\a\c.jpg", "c");
    let mut item_a = env.item(Some(a), r"pre\a\a.jpg", r"person\Alice");
    item_a.sidecars.push(Sidecar {
        file_id: Some(a_side),
        src: env.p(r"pre\a\a.srt"),
    });
    let plan = plan_moves(&[
        item_a,
        env.item(Some(b), r"pre\a\b.jpg", r"person\Alice"),
        env.item(Some(c), r"pre\a\c.jpg", r"person\Alice"),
    ]);
    // after the plan: something takes a.jpg's place, and b.jpg goes away
    std::fs::create_dir_all(env.p(r"person\Alice")).unwrap();
    std::fs::write(env.p(r"person\Alice\a.jpg"), "someone else's").unwrap();
    std::fs::remove_file(env.p(r"pre\a\b.jpg")).unwrap();
    let report = pmm_fs::run(&mut env.conn, &env.settings, &plan, "sort").unwrap();
    assert_eq!(report.moved, 1);
    let errors: Vec<(&str, &str)> = report
        .failed
        .iter()
        .map(|f| (f.src.rsplit('\\').next().unwrap(), f.error.as_str()))
        .collect();
    assert_eq!(
        errors,
        vec![
            ("a.jpg", "行き先に同じ名前があります"),
            (
                "a.srt",
                "一緒に動かすファイルが動かせなかったので、動かしていません"
            ),
            ("b.jpg", "元がありません"),
        ]
    );
    // nothing was overwritten, and what failed stayed where it was
    assert_eq!(
        env.read(r"person\Alice\a.jpg").as_deref(),
        Some("someone else's")
    );
    assert_eq!(env.read(r"pre\a\a.jpg").as_deref(), Some("a"));
    assert_eq!(env.read(r"pre\a\a.srt").as_deref(), Some("srt"));
    assert_eq!(env.read(r"person\Alice\c.jpg").as_deref(), Some("c"));
    assert_eq!(env.place(a).1, r"a\a.jpg");
    let states: Vec<String> = env
        .log(report.batch.unwrap())
        .into_iter()
        .map(|r| r.3)
        .collect();
    // mkdir failed: the folder was made in between (it is used all the same)
    assert_eq!(states, ["failed", "failed", "failed", "failed", "done"]);
}

#[test]
fn a_stale_row_at_the_destination_is_marked_gone() {
    let mut env = Env::new();
    std::fs::create_dir_all(env.p(r"person\Alice")).unwrap();
    env.conn
        .execute(
            "INSERT INTO files (root, rel_path, kind) VALUES ('P', 'Alice\\x.jpg', 'image')",
            [],
        )
        .unwrap();
    let stale = env.conn.last_insert_rowid();
    let id = env.file(r"pre\a\x.jpg", "x");
    env.file(r"pre\a\keep.jpg", "keep");
    env.move_items(&[env.item(Some(id), r"pre\a\x.jpg", r"person\Alice")]);
    assert_eq!(env.place(id), ("P".into(), r"Alice\x.jpg".into(), 1));
    assert_eq!(
        env.place(stale),
        ("P".into(), format!("Alice\\x.jpg\x00gone:{stale}"), 0)
    );
}

#[test]
fn long_paths_move() {
    let mut env = Env::new();
    let deep = format!(r"person\{}\{}", "長".repeat(150), "い".repeat(150));
    let id = env.file(r"pre\a\x.jpg", "x");
    env.file(r"pre\a\keep.jpg", "keep");
    let report = env.move_items(&[env.item(Some(id), r"pre\a\x.jpg", &deep)]);
    assert_eq!(report.moved, 1, "{:?}", report.failed);
    assert!(env.p(&deep).encode_utf16().count() > 260);
    assert_eq!(env.read(&format!(r"{deep}\x.jpg")).as_deref(), Some("x"));
}

#[test]
fn a_plan_alone_writes_nothing() {
    // --dry-moves: the plan is shown, nothing moves, nothing is recorded
    let env = Env::new();
    let id = env.file(r"pre\a\x.jpg", "x");
    let plan = plan_moves(&[env.item(Some(id), r"pre\a\x.jpg", r"person\Alice\new")]);
    assert_eq!(
        plan.steps.iter().map(|s| s.action).collect::<Vec<_>>(),
        [Action::Mkdir, Action::Mkdir, Action::Move]
    );
    assert!(!env.is_dir(r"person\Alice"));
    assert_eq!(env.read(r"pre\a\x.jpg").as_deref(), Some("x"));
    let rows: i64 = env
        .conn
        .query_row("SELECT COUNT(*) FROM move_log", [], |r| r.get(0))
        .unwrap();
    assert_eq!(rows, 0);
}

#[test]
fn planned_rows_left_by_a_crash_are_settled_at_start_up() {
    let mut env = Env::new();
    std::fs::create_dir_all(env.p(r"person\Alice")).unwrap();
    let moved = env.file(r"pre\a\moved.jpg", "1");
    let stayed = env.file(r"pre\a\stayed.jpg", "2");
    let both = env.file(r"pre\a\both.jpg", "3");
    let plan = plan_moves(&[
        env.item(Some(moved), r"pre\a\moved.jpg", r"person\Alice"),
        env.item(Some(stayed), r"pre\a\stayed.jpg", r"person\Alice"),
        env.item(Some(both), r"pre\a\both.jpg", r"person\Alice"),
    ]);
    let (batch, _) = pmm_fs::begin(&mut env.conn, &plan, "sort")
        .unwrap()
        .unwrap();
    // the app stopped after the first move; a copy of the third turned up at its destination meanwhile
    std::fs::rename(env.p(r"pre\a\moved.jpg"), env.p(r"person\Alice\moved.jpg")).unwrap();
    std::fs::write(env.p(r"person\Alice\both.jpg"), "copy").unwrap();

    let unsure = pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap();
    assert_eq!(unsure.len(), 1);
    assert!(unsure[0].src.ends_with("both.jpg"));
    assert_eq!(unsure[0].why, "元と行き先の両方にあります");
    assert_eq!(
        env.log(batch),
        vec![
            row(
                "move",
                r"pre\a\moved.jpg",
                r"person\Alice\moved.jpg",
                "done"
            ),
            row(
                "move",
                r"pre\a\stayed.jpg",
                r"person\Alice\stayed.jpg",
                "failed"
            ),
            row(
                "move",
                r"pre\a\both.jpg",
                r"person\Alice\both.jpg",
                "planned"
            ),
        ]
    );
    assert_eq!(env.place(moved).1, r"Alice\moved.jpg");
    assert_eq!(env.place(stayed).1, r"a\stayed.jpg");
    assert_eq!(env.data_version(), 1);
}

// ----- 1.9 cleaning up -----

#[test]
fn an_emptied_folder_is_removed_and_its_junk_retreated() {
    let mut env = Env::new();
    let id = env.file(r"pre\a\b\x.jpg", "x");
    std::fs::write(env.p(r"pre\a\b\Thumbs.db"), "thumbs").unwrap();
    std::fs::write(env.p(r"pre\a\DESKTOP.INI"), "ini").unwrap(); // any case
    for rel in ["a", r"a\b"] {
        env.conn
            .execute(
                "INSERT INTO folders (root, rel_dir) VALUES ('Pre', ?1)",
                [rel],
            )
            .unwrap();
    }
    let report = env.move_items(&[env.item(Some(id), r"pre\a\b\x.jpg", r"person\Alice")]);
    assert_eq!((report.removed_dirs, report.retreated_junk), (2, 2));
    assert!(
        report.cleanup_failed.is_empty(),
        "{:?}",
        report.cleanup_failed
    );
    assert!(!env.is_dir(r"pre\a"));
    assert!(env.is_dir("pre"), "a root itself stays");
    let junk = r"retreat\_ごみファイル退避\Pre";
    assert_eq!(
        env.read(&format!(r"{junk}\a\b\Thumbs.db")).as_deref(),
        Some("thumbs")
    );
    assert_eq!(
        env.read(&format!(r"{junk}\a\DESKTOP.INI")).as_deref(),
        Some("ini")
    );
    let log = env.log(report.batch.unwrap());
    let actions: Vec<&str> = log.iter().map(|r| r.0.as_str()).collect();
    assert_eq!(
        actions,
        [
            "mkdir", "move", // the move
            "mkdir", "mkdir", "mkdir", "mkdir", "retreat", "rmdir", // a\b
            "retreat", "rmdir", // a
        ]
    );
    assert!(log.iter().all(|r| r.3 == "done"));
    let present: Vec<i64> = env
        .conn
        .prepare("SELECT present FROM folders WHERE root = 'Pre' ORDER BY rel_dir")
        .unwrap()
        .query_map([], |r| r.get(0))
        .unwrap()
        .collect::<rusqlite::Result<_>>()
        .unwrap();
    assert_eq!(present, [0, 0]);
}

#[test]
fn a_folder_with_anything_else_left_stays() {
    let mut env = Env::new();
    let x = env.file(r"pre\photo\x.jpg", "x");
    env.file(r"pre\photo\y.jpg", "y");
    let z = env.file(r"pre\note\z.jpg", "z");
    std::fs::write(env.p(r"pre\note\memo.docx"), "memo").unwrap();
    std::fs::write(env.p(r"pre\note\Thumbs.db"), "thumbs").unwrap();
    let w = env.file(r"pre\sub\w.jpg", "w");
    std::fs::create_dir_all(env.p(r"pre\sub\empty")).unwrap();
    let report = env.move_items(&[
        env.item(Some(x), r"pre\photo\x.jpg", r"person\Alice"),
        env.item(Some(z), r"pre\note\z.jpg", r"person\Alice"),
        env.item(Some(w), r"pre\sub\w.jpg", r"person\Alice"),
    ]);
    assert_eq!(
        (report.moved, report.removed_dirs, report.retreated_junk),
        (3, 0, 0)
    );
    assert_eq!(env.read(r"pre\photo\y.jpg").as_deref(), Some("y"));
    assert_eq!(env.read(r"pre\note\Thumbs.db").as_deref(), Some("thumbs"));
    assert!(env.is_dir(r"pre\sub\empty"));
}

// ----- 1.10 undo -----

#[test]
fn an_operation_is_undone_with_its_cleanup() {
    let mut env = Env::new();
    let id = env.file(r"pre\a\x.jpg", "x");
    std::fs::write(env.p(r"pre\a\Thumbs.db"), "thumbs").unwrap();
    let report = env.move_items(&[env.item(Some(id), r"pre\a\x.jpg", r"person\Alice")]);
    let batch = report.batch.unwrap();
    assert!(!env.is_dir(r"pre\a"));

    let undone = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert!(undone.failed.is_empty(), "{:?}", undone.failed);
    assert_eq!(env.read(r"pre\a\x.jpg").as_deref(), Some("x"));
    assert_eq!(env.read(r"pre\a\Thumbs.db").as_deref(), Some("thumbs"));
    assert!(!env.is_dir(r"person\Alice"));
    assert!(!env.is_dir(r"retreat\_ごみファイル退避"));
    assert_eq!(env.place(id), ("Pre".into(), r"a\x.jpg".into(), 1));
    assert!(env.log(batch).iter().all(|r| r.3 == "undone"));
    assert_eq!(env.data_version(), 2);
    // nothing is left to undo
    assert!(matches!(
        pmm_fs::undo(&mut env.conn, &env.settings, batch),
        Err(UndoError::NothingToUndo(_))
    ));
}

#[test]
fn a_later_operation_on_the_same_file_must_be_undone_first() {
    let mut env = Env::new();
    let x = env.file(r"pre\a\x.jpg", "x");
    let y = env.file(r"pre\a\y.jpg", "y");
    env.file(r"pre\a\keep.jpg", "keep");
    let first = env
        .move_items(&[env.item(Some(x), r"pre\a\x.jpg", r"person\Alice")])
        .batch
        .unwrap();
    // another file into the same folder does not touch the first operation
    let second = env
        .move_items(&[env.item(Some(y), r"pre\a\y.jpg", r"person\Alice")])
        .batch
        .unwrap();
    // the same file on to another folder does
    let third = env
        .move_items(&[env.item(Some(x), r"person\Alice\x.jpg", r"person\Bob")])
        .batch
        .unwrap();
    assert_eq!(pmm_fs::blockers(&env.conn, first).unwrap(), [third]);
    assert_eq!(
        pmm_fs::blockers(&env.conn, second).unwrap(),
        Vec::<i64>::new()
    );
    match pmm_fs::undo(&mut env.conn, &env.settings, first) {
        Err(UndoError::Blocked(later)) => assert_eq!(later, [third]),
        other => panic!("not blocked: {other:?}"),
    }
    assert_eq!(
        env.read(r"person\Bob\x.jpg").as_deref(),
        Some("x"),
        "nothing moved"
    );

    pmm_fs::undo(&mut env.conn, &env.settings, third).unwrap();
    let undone = pmm_fs::undo(&mut env.conn, &env.settings, first).unwrap();
    assert_eq!(env.read(r"pre\a\x.jpg").as_deref(), Some("x"));
    // the folder the first operation made still holds the second's file: it stays
    assert_eq!(undone.failed.len(), 1);
    assert_eq!(undone.failed[0].action, Action::Mkdir);
    assert_eq!(env.read(r"person\Alice\y.jpg").as_deref(), Some("y"));
}

#[test]
fn something_at_the_old_place_is_never_overwritten() {
    let mut env = Env::new();
    let id = env.file(r"pre\a\x.jpg", "x");
    env.file(r"pre\a\keep.jpg", "keep");
    let batch = env
        .move_items(&[env.item(Some(id), r"pre\a\x.jpg", r"person\Alice")])
        .batch
        .unwrap();
    std::fs::write(env.p(r"pre\a\x.jpg"), "new").unwrap();

    let undone = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    // last step first: the move, then the folder the file is still in
    assert_eq!(undone.failed.len(), 2);
    assert_eq!(undone.failed[0].error, "元の場所に何かあります");
    assert_eq!(undone.failed[1].action, Action::Mkdir);
    assert_eq!(env.read(r"pre\a\x.jpg").as_deref(), Some("new"));
    assert_eq!(env.read(r"person\Alice\x.jpg").as_deref(), Some("x"));
    assert_eq!(env.place(id).1, r"Alice\x.jpg");
    let states: Vec<String> = env.log(batch).into_iter().map(|r| r.3).collect();
    assert_eq!(states, ["undo_failed", "undo_failed"]);
}
