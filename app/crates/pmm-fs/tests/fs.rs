//! Moving, cleaning up and undoing in a temporary folder with a made-up database (M1 plan 1.8 to 1.10). Never
//! touches a real folder or database.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use rusqlite::{Connection, params};

use pmm_core::config::Settings;
use pmm_fs::{Action, Item, Plan, Sidecar, Step, UndoError, plan_moves};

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
        // Close the database first: Windows does not delete an open file, and the fields are dropped only after this.
        self.conn = Connection::open_in_memory().unwrap();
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

impl Env {
    /// The record cannot say that row `id` is undone: an undo stops there, after the disk has changed (as when the
    /// app is killed).
    fn stop_undo_at(&self, id: i64) {
        self.conn
            .execute_batch(&format!(
                "CREATE TEMP TRIGGER stop BEFORE UPDATE ON move_log \
                 WHEN NEW.id = {id} AND NEW.state = 'undone' \
                 BEGIN SELECT RAISE(ABORT, 'stop'); END"
            ))
            .unwrap();
    }

    fn go_on(&self) {
        self.conn.execute_batch("DROP TRIGGER temp.stop").unwrap();
    }

    fn row_ids(&self, batch: i64) -> Vec<i64> {
        self.conn
            .prepare("SELECT id FROM move_log WHERE batch = ?1 ORDER BY seq")
            .unwrap()
            .query_map([batch], |r| r.get(0))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
    }
}

/// An operation with every kind of file step: `mkdir`, `move`, `retreat` and `rmdir`.
fn moved_and_cleaned(env: &mut Env) -> ([i64; 2], i64) {
    let x = env.file(r"pre\a\x.jpg", "x");
    let y = env.file(r"pre\a\y.jpg", "y");
    std::fs::write(env.p(r"pre\a\Thumbs.db"), "thumbs").unwrap();
    let batch = env
        .move_items(&[
            env.item(Some(x), r"pre\a\x.jpg", r"person\Alice"),
            env.item(Some(y), r"pre\a\y.jpg", r"person\Alice"),
        ])
        .batch
        .unwrap();
    ([x, y], batch)
}

#[test]
fn an_undo_that_stopped_at_any_step_goes_on_from_there() {
    let n = {
        let mut env = Env::new();
        let (_, batch) = moved_and_cleaned(&mut env);
        env.row_ids(batch).len()
    };
    for restarted in [true, false] {
        for at in 0..n {
            let mut env = Env::new();
            let ([x, y], batch) = moved_and_cleaned(&mut env);
            let stopped = env.row_ids(batch)[at];
            env.stop_undo_at(stopped);
            assert!(matches!(
                pmm_fs::undo(&mut env.conn, &env.settings, batch),
                Err(UndoError::Sqlite(_))
            ));
            env.go_on();
            if restarted {
                let unsure = pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap();
                assert_eq!(unsure, [], "{at}");
                // the step it stopped at is back; those before it are still to undo
                let states: Vec<String> = env.log(batch).into_iter().map(|r| r.3).collect();
                for (i, s) in states.iter().enumerate() {
                    assert_eq!(s, if i < at { "done" } else { "undone" }, "{at} {i}");
                }
            }
            if at > 0 || !restarted {
                let r = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
                assert!(r.failed.is_empty(), "{at}: {:?}", r.failed);
            }
            assert!(env.log(batch).iter().all(|r| r.3 == "undone"), "{at}");
            assert_eq!(env.read(r"pre\a\x.jpg").as_deref(), Some("x"));
            assert_eq!(env.read(r"pre\a\y.jpg").as_deref(), Some("y"));
            assert_eq!(env.read(r"pre\a\Thumbs.db").as_deref(), Some("thumbs"));
            assert!(!env.is_dir(r"person\Alice"));
            assert_eq!(env.place(x), ("Pre".into(), r"a\x.jpg".into(), 1));
            assert_eq!(env.place(y), ("Pre".into(), r"a\y.jpg".into(), 1));
        }
    }
}

#[test]
fn an_undo_that_stopped_before_the_disk_changed_is_done_again() {
    let mut env = Env::new();
    let ([x, _], batch) = moved_and_cleaned(&mut env);
    // the mark was written, then the app stopped
    env.conn
        .execute(
            "UPDATE move_log SET state = 'undo_failed', error = ?2 WHERE file_id = ?1",
            params![x, pmm_fs::UNDOING],
        )
        .unwrap();
    assert_eq!(
        pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap(),
        []
    );
    assert!(env.log(batch).iter().all(|r| r.3 == "done"));
    assert_eq!(env.place(x).1, r"Alice\x.jpg");
    let r = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert!(r.failed.is_empty(), "{:?}", r.failed);
}

#[test]
fn a_stopped_undo_the_disk_cannot_settle_is_told() {
    let mut env = Env::new();
    let ([x, _], batch) = moved_and_cleaned(&mut env);
    let row = env.log(batch).iter().position(|r| r.0 == "move").unwrap();
    env.stop_undo_at(env.row_ids(batch)[row]);
    assert!(pmm_fs::undo(&mut env.conn, &env.settings, batch).is_err());
    env.go_on();
    std::fs::write(env.p(r"person\Alice\x.jpg"), "copy").unwrap();
    for _ in 0..2 {
        // told at every start until it is settled
        let unsure = pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap();
        assert_eq!(unsure.len(), 1);
        assert_eq!(unsure[0].why, "元と行き先の両方にあります");
    }
    assert_eq!(env.log(batch)[row].3, "undo_failed");
    assert_eq!(env.place(x).1, r"Alice\x.jpg");
    // nothing is overwritten by trying again
    let r = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!(r.failed[0].error, "元の場所に何かあります");
    assert_eq!(env.read(r"pre\a\x.jpg").as_deref(), Some("x"));
    assert_eq!(env.read(r"person\Alice\x.jpg").as_deref(), Some("copy"));
}

// ----- the disk goes away -----

/// A share that is not there: asking it is an error (67) that std calls `NotFound`.
const SILENT: &str = r"\\127.0.0.1\pmm-no-such-share";

impl Env {
    /// A `move_log` row of operation `batch`, as a finished or an interrupted run left it.
    fn log_row(
        &self,
        batch: i64,
        action: &str,
        id: Option<i64>,
        src: &str,
        dst: &str,
        state: &str,
    ) {
        self.conn
            .execute(
                "INSERT INTO move_log (batch, seq, action, file_id, src, dst, state, reason, created_at, updated_at) \
                 VALUES (?1, (SELECT COUNT(*) FROM move_log) + 1, ?2, ?3, ?4, ?5, ?6, 'sort', 't', 't')",
                params![batch, action, id, src, dst, state],
            )
            .unwrap();
    }

    fn states(&self, batch: i64) -> Vec<String> {
        self.log(batch).into_iter().map(|r| r.3).collect()
    }
}

#[test]
fn a_share_that_does_not_answer_is_not_an_empty_folder() {
    let env = Env::new();
    let item = Item {
        dst_dir: format!(r"{SILENT}\Alice"),
        ..env.item(None, r"pre\a\x.jpg", "unused")
    };
    let plan = plan_moves(&[item]);
    assert_eq!(plan.steps, [], "no folder is planned there");
    assert!(plan.refused[0].why.contains("読めません"), "{plan:?}");
    assert!(pmm_fs::has_name(SILENT, "Alice").is_err());
}

#[test]
fn when_the_disk_goes_away_the_step_stays_planned_and_the_rest_is_not_tried() {
    let mut env = Env::new();
    let [x, y, z] = ["x", "y", "z"].map(|n| env.file(&format!(r"pre\a\{n}.jpg"), n));
    env.file(r"person\Alice\there.jpg", "there");
    let step = |id, src: &str, dst: String| Step {
        action: Action::Move,
        file_id: Some(id),
        src: env.p(src),
        dst,
        parent: None,
    };
    let plan = Plan {
        steps: vec![
            step(x, r"pre\a\x.jpg", env.p(r"person\Alice\x.jpg")),
            step(y, r"pre\a\y.jpg", format!(r"{SILENT}\y.jpg")),
            step(z, r"pre\a\z.jpg", env.p(r"person\Alice\z.jpg")),
        ],
        ..Plan::default()
    };
    let r = pmm_fs::run(&mut env.conn, &env.settings, &plan, "sort").unwrap();
    let batch = r.batch.unwrap();
    assert_eq!((r.moved, r.failed.len()), (1, 2));
    assert!(r.failed[0].error.contains("分かりません"), "{r:?}");
    assert!(r.failed[1].error.contains("動かしていません"), "{r:?}");
    assert_eq!(env.states(batch), ["done", "planned", "failed"]);
    assert_eq!(env.read(r"pre\a\z.jpg").as_deref(), Some("z"));
    assert_eq!(pmm_fs::unsettled(&env.conn).unwrap(), 1);

    // still away at the next start: told, and left as it is
    let unsure = pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap();
    assert_eq!(unsure.len(), 1);
    assert!(unsure[0].why.contains("答えません"));
    assert_eq!(env.states(batch), ["done", "planned", "failed"]);

    // it had moved after all: undoing the operation takes that back too, without a restart in between
    env.conn
        .execute(
            "UPDATE move_log SET dst = ?1 WHERE state = 'planned'",
            [env.p(r"person\Alice\y.jpg")],
        )
        .unwrap();
    std::fs::rename(env.p(r"pre\a\y.jpg"), env.p(r"person\Alice\y.jpg")).unwrap();
    let r = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!((r.undone, r.failed.len()), (2, 0));
    assert_eq!(env.read(r"pre\a\y.jpg").as_deref(), Some("y"));
    assert_eq!(env.place(y), ("Pre".into(), r"a\y.jpg".into(), 1));
    assert_eq!(env.states(batch), ["undone", "undone", "failed"]);
}

#[test]
fn folder_steps_on_a_silent_share_are_not_settled() {
    let mut env = Env::new();
    let there = format!(r"{SILENT}\a");
    env.log_row(1, "rmdir", None, &there, "", "planned");
    env.log_row(1, "mkdir", None, &there, &there, "planned");
    env.log_row(2, "mkdir", None, &there, &there, "done");
    let unsure = pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap();
    assert_eq!(unsure.len(), 2);
    assert_eq!(env.states(1), ["planned", "planned"]);
    let r = pmm_fs::undo(&mut env.conn, &env.settings, 2).unwrap();
    assert!(r.stopped && r.undone == 0, "{r:?}");
    assert_eq!(env.states(2), ["undo_failed"]);
    assert_eq!(pmm_fs::unsettled(&env.conn).unwrap(), 3);
}

#[test]
fn an_undo_stops_where_the_disk_goes_away_and_goes_on_later() {
    let mut env = Env::new();
    let [x, y] = ["x", "y"].map(|n| env.file(&format!(r"person\Alice\{n}.jpg"), n));
    std::fs::create_dir_all(env.p(r"pre\a")).unwrap();
    let at = |n: &str| {
        (
            env.p(&format!(r"pre\a\{n}.jpg")),
            env.p(&format!(r"person\Alice\{n}.jpg")),
        )
    };
    env.log_row(1, "move", Some(x), &at("x").0, &at("x").1, "done");
    env.log_row(
        1,
        "move",
        Some(y),
        &format!(r"{SILENT}\y.jpg"),
        &at("y").1,
        "done",
    );
    let back = at("y").0;
    let r = pmm_fs::undo(&mut env.conn, &env.settings, 1).unwrap();
    assert!(r.stopped);
    assert_eq!((r.undone, r.failed.len()), (0, 1));
    assert_eq!(env.states(1), ["done", "undo_failed"]);
    // it answers again
    env.conn
        .execute(
            "UPDATE move_log SET src = ?1 WHERE file_id = ?2",
            params![back, y],
        )
        .unwrap();
    let r = pmm_fs::undo(&mut env.conn, &env.settings, 1).unwrap();
    assert_eq!((r.undone, r.failed.len(), r.stopped), (2, 0, false));
    assert_eq!(env.states(1), ["undone", "undone"]);
    assert_eq!(env.place(y).1, r"a\y.jpg");
}

// ----- another process writes the database -----

/// Another connection takes the database's write lock as soon as row `id` is `state`, and keeps it for longer than
/// this connection waits at a time.
fn hold_the_database_when(env: &Env, id: i64, state: &'static str) -> std::thread::JoinHandle<()> {
    env.conn
        .busy_timeout(std::time::Duration::from_millis(20))
        .unwrap();
    let path = env.dir.join("pmm.sqlite");
    let (ready, wait) = std::sync::mpsc::channel();
    let t = std::thread::spawn(move || {
        let c = Connection::open(path).unwrap();
        c.busy_timeout(std::time::Duration::from_secs(20)).unwrap();
        ready.send(()).unwrap();
        loop {
            c.execute_batch("BEGIN IMMEDIATE").unwrap();
            let now: Option<String> = c
                .query_row("SELECT state FROM move_log WHERE id = ?1", [id], |r| {
                    r.get(0)
                })
                .ok();
            if now.as_deref() == Some(state) {
                std::thread::sleep(std::time::Duration::from_millis(300));
                c.execute_batch("COMMIT").unwrap();
                return;
            }
            c.execute_batch("COMMIT").unwrap();
            std::thread::sleep(std::time::Duration::from_micros(200));
        }
    });
    wait.recv().unwrap();
    t
}

#[test]
fn a_move_and_its_undo_wait_for_a_database_held_by_another() {
    let mut env = Env::new();
    let items: Vec<Item> = (0..60)
        .map(|i| {
            let id = env.file(&format!(r"pre\a\{i}.jpg"), "x");
            env.item(Some(id), &format!(r"pre\a\{i}.jpg"), r"person\Alice")
        })
        .collect();
    let t = hold_the_database_when(&env, 3, "done");
    let r = env.move_items(&items);
    t.join().unwrap();
    assert_eq!((r.moved, r.failed.len()), (60, 0));
    let batch = r.batch.unwrap();
    assert!(env.states(batch).iter().all(|s| s == "done"));

    let last = *env.row_ids(batch).last().unwrap();
    let t = hold_the_database_when(&env, last, "undone");
    let r = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    t.join().unwrap();
    assert!(r.failed.is_empty(), "{:?}", r.failed);
    assert!(env.states(batch).iter().all(|s| s == "undone"));
}

// ----- M3 3.5 whole folders -----

impl Env {
    fn folder(&self, id: i64, rel: &str, role: &str, person: Option<i64>, present: i64) {
        self.conn
            .execute(
                "INSERT INTO folders (id, root, rel_dir, role, role_source, person_id, is_primary, present) \
                 VALUES (?1, 'P', ?2, ?3, 'owner', ?4, ?4 IS NOT NULL, ?5)",
                params![id, rel, role, person, present],
            )
            .unwrap();
    }

    /// Two categories, the person Alice with a subfolder in one of them, and Alice2, whose name starts the same.
    fn people(&self) -> [i64; 3] {
        self.conn
            .execute_batch(
                "INSERT INTO persons (id, name, created_at) VALUES (1, 'Alice', 't'), (2, 'Alice2', 't')",
            )
            .unwrap();
        self.folder(1, "g1", "category", None, 1);
        self.folder(2, "g2", "category", None, 1);
        self.folder(3, r"g1\Alice", "person", Some(1), 1);
        self.folder(4, r"g1\Alice\trip", "content", None, 1);
        self.folder(5, r"g1\Alice2", "person", Some(2), 1);
        std::fs::create_dir_all(self.p(r"person\g2")).unwrap();
        [
            self.file(r"person\g1\Alice\a.jpg", "a"),
            self.file(r"person\g1\Alice\trip\b.jpg", "b"),
            self.file(r"person\g1\Alice2\c.jpg", "c"),
        ]
    }

    fn dir_plan(&self, action: Action, src: &str, dst: &str) -> Plan {
        Plan {
            steps: vec![Step {
                action,
                file_id: None,
                src: self.p(src),
                dst: self.p(dst),
                parent: None,
            }],
            ..Plan::default()
        }
    }

    fn run_dir(&mut self, action: Action, src: &str, dst: &str) -> pmm_fs::Report {
        let plan = self.dir_plan(action, src, dst);
        pmm_fs::run(&mut self.conn, &self.settings, &plan, "manual").unwrap()
    }

    /// Every `files`, `folders` and `persons` row, as text.
    fn rows(&self) -> Vec<String> {
        self.conn
            .prepare(
                "SELECT 'file ' || id || ' ' || root, rel_path, present FROM files \
                 UNION ALL SELECT 'folder ' || id || ' ' || root || ' ' || role || ' ' || role_source || ' ' || \
                     COALESCE(person_id, '-') || ' ' || is_primary, rel_dir, present FROM folders \
                 UNION ALL SELECT 'person ' || id, name, 1 FROM persons ORDER BY 1",
            )
            .unwrap()
            .query_map([], |r| {
                Ok(format!(
                    "{} {} {}",
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, i64>(2)?
                ))
            })
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
    }

    fn folder_row(&self, id: i64) -> (String, i64) {
        self.conn
            .query_row(
                "SELECT rel_dir, present FROM folders WHERE id = ?1",
                [id],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap()
    }

    fn person(&self, id: i64) -> String {
        self.conn
            .query_row("SELECT name FROM persons WHERE id = ?1", [id], |r| r.get(0))
            .unwrap()
    }
}

#[test]
fn a_moved_folder_takes_its_rows_along_and_back() {
    let mut env = Env::new();
    let [a, b, c] = env.people();
    let before = env.rows();
    let report = env.run_dir(Action::MoveDir, r"person\g1\Alice", r"person\g2\Alice");
    assert_eq!((report.moved, report.moved_dirs), (0, 1));
    assert!(report.failed.is_empty(), "{:?}", report.failed);
    assert_eq!(
        env.read(r"person\g2\Alice\trip\b.jpg").as_deref(),
        Some("b")
    );
    assert_eq!(env.place(a), ("P".into(), r"g2\Alice\a.jpg".into(), 1));
    assert_eq!(env.place(b), ("P".into(), r"g2\Alice\trip\b.jpg".into(), 1));
    assert_eq!(env.place(c).1, r"g1\Alice2\c.jpg", "not below Alice");
    assert_eq!(env.folder_row(3), (r"g2\Alice".into(), 1));
    assert_eq!(env.folder_row(4), (r"g2\Alice\trip".into(), 1));
    assert_eq!(env.folder_row(5), (r"g1\Alice2".into(), 1));
    assert_eq!(env.person(1), "Alice");
    assert_eq!(env.data_version(), 1);

    let undone = pmm_fs::undo(&mut env.conn, &env.settings, report.batch.unwrap()).unwrap();
    assert!(undone.failed.is_empty(), "{:?}", undone.failed);
    assert_eq!(
        env.read(r"person\g1\Alice\trip\b.jpg").as_deref(),
        Some("b")
    );
    assert_eq!(env.rows(), before);
}

#[test]
fn a_renamed_person_folder_renames_the_person_and_back() {
    let mut env = Env::new();
    let [a, ..] = env.people();
    let before = env.rows();
    let batch = env
        .run_dir(Action::RenameDir, r"person\g1\Alice", r"person\g1\Bob")
        .batch
        .unwrap();
    assert_eq!(env.place(a).1, r"g1\Bob\a.jpg");
    assert_eq!(
        (env.person(1), env.person(2)),
        ("Bob".into(), "Alice2".into())
    );
    pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!(env.rows(), before);

    // only the case: the folder itself is not "already there", neither going nor coming back
    let r = env.run_dir(Action::RenameDir, r"person\g1\Alice", r"person\g1\ALICE");
    assert!(r.failed.is_empty(), "{:?}", r.failed);
    assert_eq!(env.folder_row(4).0, r"g1\ALICE\trip");
    let undone = pmm_fs::undo(&mut env.conn, &env.settings, r.batch.unwrap()).unwrap();
    assert!(undone.failed.is_empty(), "{:?}", undone.failed);
    assert_eq!(env.rows(), before);
}

#[test]
fn a_folder_undo_that_stopped_is_settled_with_its_rows() {
    for (action, dst) in [
        (Action::MoveDir, r"person\g2\Alice"),
        (Action::RenameDir, r"person\g1\Bob"),
        (Action::RenameDir, r"person\g1\ALICE"),
    ] {
        let mut env = Env::new();
        env.people();
        let before = env.rows();
        let batch = env.run_dir(action, r"person\g1\Alice", dst).batch.unwrap();
        env.stop_undo_at(env.row_ids(batch)[0]);
        assert!(pmm_fs::undo(&mut env.conn, &env.settings, batch).is_err());
        env.go_on();
        assert_eq!(
            pmm_fs::recover_planned(&mut env.conn, &env.settings).unwrap(),
            []
        );
        assert_eq!(env.log(batch)[0].3, "undone", "{dst}");
        assert_eq!(env.rows(), before, "{dst}");
    }
}

#[test]
fn a_renamed_content_folder_leaves_the_persons_name() {
    let mut env = Env::new();
    env.people();
    env.run_dir(
        Action::RenameDir,
        r"person\g1\Alice\trip",
        r"person\g1\Alice\trip 2",
    );
    assert_eq!(env.folder_row(4).0, r"g1\Alice\trip 2");
    assert_eq!(env.person(1), "Alice");
}

#[test]
fn a_folder_never_goes_where_it_may_not() {
    let mut env = Env::new();
    env.people();
    // the same name, composed in another way: Windows would take it, name_key does not
    std::fs::create_dir_all(env.p("person\\g2\\Ali\u{e9}")).unwrap();
    let before = env.rows();
    let taken = "行き先に同じ名前があります";
    let outside = "人物のルートの中のフォルダどうしでしか動かせません";
    for (dst, why) in [
        (r"person\g1\alice2", taken),
        ("person\\g2\\Alie\u{301}", taken),
        (r"pre\Alice", outside),
        (r"retreat\Alice", outside),
        ("person", outside),
        (
            r"person\g1\Alice\trip\Alice",
            "フォルダを自分の中へは動かせません",
        ),
        (r"person\none\Alice", "行き先のフォルダがありません"),
    ] {
        let r = env.run_dir(Action::MoveDir, r"person\g1\Alice", dst);
        assert_eq!(r.moved_dirs, 0, "{dst}");
        assert_eq!(r.failed[0].error, why, "{dst}");
        assert_eq!(env.log(r.batch.unwrap())[0].3, "failed");
    }
    assert_eq!(env.rows(), before);
    assert_eq!(env.read(r"person\g1\Alice\a.jpg").as_deref(), Some("a"));
    assert_eq!(env.read(r"person\g1\Alice2\c.jpg").as_deref(), Some("c"));
    assert_eq!(env.data_version(), 0);
}

#[test]
fn a_folder_does_not_go_back_onto_another() {
    let mut env = Env::new();
    let [a, ..] = env.people();
    let batch = env
        .run_dir(Action::MoveDir, r"person\g1\Alice", r"person\g2\Alice")
        .batch
        .unwrap();
    std::fs::create_dir_all(env.p(r"person\g1\Alice")).unwrap();
    let undone = pmm_fs::undo(&mut env.conn, &env.settings, batch).unwrap();
    assert_eq!(undone.failed[0].error, "元の場所に何かあります");
    assert_eq!(env.place(a).1, r"g2\Alice\a.jpg");
    assert_eq!(env.folder_row(3).0, r"g2\Alice");
}

#[test]
fn stale_rows_where_a_folder_goes_are_marked_gone() {
    let mut env = Env::new();
    let [a, b, _] = env.people();
    env.folder(8, r"g2\Alice", "person", None, 0);
    env.folder(9, r"g2\Alice\trip", "content", None, 0);
    env.conn
        .execute(
            "INSERT INTO files (id, root, rel_path, kind, present) VALUES (90, 'P', 'g2\\Alice\\a.jpg', 'image', 0)",
            [],
        )
        .unwrap();
    // a row marked gone earlier, inside the folder that moves, keeps its mark
    env.conn
        .execute(
            "INSERT INTO files (id, root, rel_path, kind, present) VALUES (91, 'P', ?1, 'image', 0)",
            ["g1\\Alice\\a.jpg\0gone:91"],
        )
        .unwrap();
    let r = env.run_dir(Action::MoveDir, r"person\g1\Alice", r"person\g2\Alice");
    assert!(r.failed.is_empty(), "{:?}", r.failed);
    assert_eq!(env.place(a).1, r"g2\Alice\a.jpg");
    assert_eq!(env.place(b).1, r"g2\Alice\trip\b.jpg");
    assert_eq!(env.place(90).1, "g2\\Alice\\a.jpg\0gone:90");
    assert_eq!(env.place(91).1, "g2\\Alice\\a.jpg\0gone:91");
    assert_eq!(env.folder_row(3), (r"g2\Alice".into(), 1));
    assert_eq!(env.folder_row(8), ("g2\\Alice\0gone:8".into(), 0));
    assert_eq!(env.folder_row(9), ("g2\\Alice\\trip\0gone:9".into(), 0));
}

#[test]
fn a_folder_emptied_by_a_folder_move_is_cleaned_up() {
    let mut env = Env::new();
    env.people();
    let trip = env.file(r"person\g2\Bob\trip2\d.jpg", "d");
    env.folder(6, r"g2\Bob", "person", None, 1);
    env.folder(7, r"g2\Bob\trip2", "content", None, 1);
    std::fs::write(env.p(r"person\g2\keep.txt"), "keep").unwrap();
    let before = env.rows();
    let r = env.run_dir(
        Action::MoveDir,
        r"person\g2\Bob\trip2",
        r"person\g1\Alice\trip2",
    );
    assert_eq!((r.moved_dirs, r.removed_dirs), (1, 1));
    assert_eq!(env.folder_row(6), (r"g2\Bob".into(), 0));
    assert_eq!(env.place(trip).1, r"g1\Alice\trip2\d.jpg");
    pmm_fs::undo(&mut env.conn, &env.settings, r.batch.unwrap()).unwrap();
    assert_eq!(env.rows(), before);
    assert_eq!(env.read(r"person\g2\Bob\trip2\d.jpg").as_deref(), Some("d"));
}

#[test]
fn operations_inside_a_moved_folder_are_undone_in_order() {
    let mut env = Env::new();
    let x = env.file(r"pre\a\x.jpg", "x");
    env.file(r"pre\a\keep.jpg", "keep");
    env.people();
    let into = env
        .move_items(&[env.item(Some(x), r"pre\a\x.jpg", r"person\g1\Alice")])
        .batch
        .unwrap();
    let rename = env
        .run_dir(Action::RenameDir, r"person\g1\Alice", r"person\g1\Bob")
        .batch
        .unwrap();
    assert_eq!(env.place(x).1, r"g1\Bob\x.jpg");
    assert_eq!(pmm_fs::blockers(&env.conn, into).unwrap(), [rename]);
    pmm_fs::undo(&mut env.conn, &env.settings, rename).unwrap();
    pmm_fs::undo(&mut env.conn, &env.settings, into).unwrap();
    assert_eq!(env.place(x), ("Pre".into(), r"a\x.jpg".into(), 1));
}

#[test]
fn a_folder_step_left_planned_is_settled_with_its_rows() {
    let mut env = Env::new();
    let [a, ..] = env.people();
    for (dst, happened) in [("ALICE", false), ("ALICE", true), ("Bob", true)] {
        let src = env.folder_row(3).0;
        let (src, dst) = (format!(r"person\{src}"), format!(r"person\g1\{dst}"));
        let plan = env.dir_plan(Action::RenameDir, &src, &dst);
        let (batch, _) = pmm_fs::begin(&mut env.conn, &plan, "rename")
            .unwrap()
            .unwrap();
        if happened {
            std::fs::rename(env.p(&src), env.p(&dst)).unwrap();
        }
        assert!(
            pmm_fs::recover_planned(&mut env.conn, &env.settings)
                .unwrap()
                .is_empty()
        );
        let (state, at) = if happened {
            ("done", &dst)
        } else {
            ("failed", &src)
        };
        assert_eq!(env.log(batch)[0].3, state);
        assert_eq!(
            format!(r"person\{}", env.place(a).1),
            format!(r"{at}\a.jpg")
        );
    }
    assert_eq!(env.person(1), "Bob");
}
