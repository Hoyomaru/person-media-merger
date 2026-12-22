//! Opening, version checks and upgrades, data_version and the screens' reads (M1 plan 1.7), on databases made
//! in a temporary folder.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use pmm_db::{DbError, Upgrade, reads};
use rusqlite::Connection;

/// A new folder under %TEMP%, removed when dropped.
struct TempDir(PathBuf);

impl TempDir {
    fn new() -> TempDir {
        static N: AtomicUsize = AtomicUsize::new(0);
        let dir = std::env::temp_dir().join(format!(
            "pmm-db-{}-{}",
            std::process::id(),
            N.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        TempDir(dir)
    }

    fn db(&self) -> PathBuf {
        self.0.join(pmm_db::DB_NAME)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// A new database as pmm-worker makes it.
fn make_db(path: &Path) {
    let mut conn = Connection::open(path).unwrap();
    pmm_db::apply_pragmas(&conn).unwrap();
    pmm_db::create_schema(&mut conn).unwrap();
}

/// A database at version 1, as the worker made it before version 2 (the steps below start from it).
fn make_v1_db(path: &Path) {
    let conn = Connection::open(path).unwrap();
    pmm_db::apply_pragmas(&conn).unwrap();
    conn.execute_batch(include_str!("fixtures/schema_v1.sql"))
        .unwrap();
}

fn set_version(path: &Path, v: &str) {
    Connection::open(path)
        .unwrap()
        .execute(
            "UPDATE meta SET value = ?1 WHERE key = 'schema_version'",
            [v],
        )
        .unwrap();
}

fn pragma(conn: &Connection, name: &str) -> String {
    conn.query_row(&format!("PRAGMA {name}"), [], |r| {
        r.get::<_, rusqlite::types::Value>(0)
    })
    .map(|v| match v {
        rusqlite::types::Value::Integer(i) => i.to_string(),
        rusqlite::types::Value::Text(t) => t,
        other => format!("{other:?}"),
    })
    .unwrap()
}

#[test]
fn open_applies_the_connection_rules() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let conn = pmm_db::open(&dir.db()).unwrap();
    assert_eq!(pragma(&conn, "journal_mode"), "wal");
    assert_eq!(pragma(&conn, "foreign_keys"), "1");
    assert_eq!(pragma(&conn, "busy_timeout"), "5000");
}

#[test]
fn a_missing_database_is_not_made() {
    let dir = TempDir::new();
    for err in [
        pmm_db::open(&dir.db()).unwrap_err(),
        pmm_db::open_read_only(&dir.db()).unwrap_err(),
    ] {
        assert!(matches!(err, DbError::Missing(_)), "{err}");
        assert!(err.to_string().contains("DB がありません"));
    }
    assert!(!dir.db().exists());
}

#[test]
fn a_database_without_our_version_is_refused() {
    let dir = TempDir::new();
    Connection::open(dir.db())
        .unwrap()
        .execute_batch("CREATE TABLE files (id INTEGER PRIMARY KEY)")
        .unwrap();
    assert!(matches!(pmm_db::open(&dir.db()), Err(DbError::NoVersion)));

    let dir = TempDir::new();
    make_db(&dir.db());
    let newer = (pmm_db::SCHEMA_VERSION.parse::<u32>().unwrap() + 1).to_string();
    for v in [newer.as_str(), "x"] {
        set_version(&dir.db(), v);
        let err = pmm_db::open(&dir.db()).unwrap_err();
        assert!(
            matches!(&err, DbError::Unsupported(got) if got == v),
            "{err}"
        );
        let err = pmm_db::open_read_only(&dir.db()).unwrap_err();
        assert!(
            matches!(&err, DbError::Unsupported(got) if got == v),
            "{err}"
        );
    }
}

const STEPS: &[Upgrade] = &[
    Upgrade {
        from: 2,
        sql: "ALTER TABLE extra ADD COLUMN b TEXT",
        check: None,
    },
    Upgrade {
        from: 1,
        sql: "CREATE TABLE extra (a INTEGER)",
        check: None,
    },
];

#[test]
fn upgrades_run_one_step_at_a_time() {
    let dir = TempDir::new();
    make_v1_db(&dir.db());
    let mut conn = Connection::open(dir.db()).unwrap();
    assert_eq!(pmm_db::upgrade_with(&mut conn, 3, STEPS).unwrap(), [1, 2]);
    assert_eq!(pmm_db::schema_version(&conn).unwrap().as_deref(), Some("3"));
    conn.execute("INSERT INTO extra (a, b) VALUES (1, 'x')", [])
        .unwrap();
    // already there: nothing runs
    assert!(
        pmm_db::upgrade_with(&mut conn, 3, STEPS)
            .unwrap()
            .is_empty()
    );
}

#[test]
fn a_missing_or_failing_step_leaves_the_version() {
    let dir = TempDir::new();
    make_v1_db(&dir.db());
    let mut conn = Connection::open(dir.db()).unwrap();
    assert!(matches!(
        pmm_db::upgrade_with(&mut conn, 3, &STEPS[..1]),
        Err(DbError::NoUpgrade(1))
    ));
    let broken = [Upgrade {
        from: 1,
        sql: "CREATE TABLE extra (a INTEGER); SELECT * FROM no_such_table",
        check: None,
    }];
    assert!(matches!(
        pmm_db::upgrade_with(&mut conn, 2, &broken),
        Err(DbError::Sqlite(_))
    ));
    assert_eq!(pmm_db::schema_version(&conn).unwrap().as_deref(), Some("1"));
    let extra: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'extra'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(extra, 0);
}

#[test]
fn the_read_only_connection_never_writes() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let ro = pmm_db::open_read_only(&dir.db()).unwrap();
    assert!(
        ro.execute("UPDATE meta SET value = '9' WHERE key = 'data_version'", [])
            .is_err()
    );
    assert_eq!(pmm_db::data_version(&ro).unwrap(), 0);
}

#[test]
fn data_version_goes_up_and_the_reader_sees_it() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let rw = pmm_db::open(&dir.db()).unwrap();
    let ro = pmm_db::open_read_only(&dir.db()).unwrap();
    assert_eq!(pmm_db::data_version(&ro).unwrap(), 0);
    assert_eq!(pmm_db::bump_data_version(&rw).unwrap(), 1);
    assert_eq!(pmm_db::bump_data_version(&rw).unwrap(), 2);
    assert_eq!(pmm_db::data_version(&ro).unwrap(), 2);
}

fn add_run(conn: &Connection, command: &str, status: &str, data_version: Option<i64>) -> i64 {
    conn.execute(
        "INSERT INTO worker_runs (command, args_json, started_at, status, data_version) \
         VALUES (?1, '{}', '2026-12-15T10:00:00', ?2, ?3)",
        rusqlite::params![command, status, data_version],
    )
    .unwrap();
    conn.last_insert_rowid()
}

#[test]
fn runs_and_how_stale_the_candidates_are() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let rw = pmm_db::open(&dir.db()).unwrap();
    let ro = pmm_db::open_read_only(&dir.db()).unwrap();
    assert_eq!(reads::candidates_behind(&ro).unwrap(), None);
    add_run(&rw, "scan", "done", None);
    let used = add_run(&rw, "match-people", "done", Some(0));
    add_run(&rw, "match-people", "failed", Some(1));
    for _ in 0..3 {
        pmm_db::bump_data_version(&rw).unwrap();
    }
    let runs = reads::runs(&ro, 10).unwrap();
    assert_eq!(
        runs.iter().map(|r| r.command.as_str()).collect::<Vec<_>>(),
        ["match-people", "match-people", "scan"]
    );
    assert_eq!(reads::runs(&ro, 1).unwrap().len(), 1);
    assert_eq!(
        reads::last_done_run(&ro, "match-people")
            .unwrap()
            .unwrap()
            .id,
        used
    );
    assert_eq!(reads::candidates_behind(&ro).unwrap(), Some(3));
}

#[test]
fn the_last_run_given_a_switch() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let rw = pmm_db::open(&dir.db()).unwrap();
    let add = |args: &str, status: &str| {
        rw.execute(
            "INSERT INTO worker_runs (command, args_json, started_at, status) \
             VALUES ('framegrab', ?1, '2026-12-21T10:00:00', ?2)",
            [args, status],
        )
        .unwrap();
        rw.last_insert_rowid()
    };
    let last = |flag: &str| {
        reads::last_done_run_with(&rw, "framegrab", flag)
            .unwrap()
            .map(|r| r.id)
    };
    assert_eq!(last("measure"), None);
    let measured = add(r#"{"measure": true, "cpu": false}"#, "done");
    add(r#"{"measure": true}"#, "failed");
    add(r#"{"measure": false}"#, "done");
    add("not json", "done");
    assert_eq!(last("measure"), Some(measured));
    assert_eq!(last("cpu"), None);
    assert_eq!(
        reads::last_done_run(&rw, "framegrab").unwrap().unwrap().id,
        measured + 3
    );
    let without = |flag: &str| {
        reads::last_done_run_without(&rw, "framegrab", flag)
            .unwrap()
            .map(|r| r.id)
    };
    // the bad json is passed over, as is the measure
    assert_eq!(without("measure"), Some(measured + 2));
    assert_eq!(without("cpu"), Some(measured + 2), "not given at all");
    let plain = add(r#"{"limit": 200}"#, "done");
    assert_eq!(without("measure"), Some(plain));
    add(r#"{"measure": true}"#, "done");
    assert_eq!(without("measure"), Some(plain));
}

fn add_step(conn: &Connection, batch: i64, seq: i64, state: &str, reason: &str, at: &str) {
    conn.execute(
        "INSERT INTO move_log (batch, seq, action, src, dst, state, reason, created_at, updated_at) \
         VALUES (?1, ?2, 'move', ?3, ?4, ?5, ?6, ?7, ?7)",
        rusqlite::params![
            batch,
            seq,
            format!("X:\\Pre\\{batch}-{seq}.jpg"),
            format!("X:\\人物\\{batch}-{seq}.jpg"),
            state,
            reason,
            at
        ],
    )
    .unwrap();
}

#[test]
fn the_record_by_operation() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let rw = pmm_db::open(&dir.db()).unwrap();
    add_step(&rw, 1, 1, "done", "sort", "2026-12-15T10:00:00");
    add_step(&rw, 1, 2, "failed", "sort", "2026-12-15T10:00:01");
    add_step(&rw, 2, 2, "planned", "cleanup", "2026-12-15T11:00:01");
    add_step(&rw, 2, 1, "undone", "merge", "2026-12-15T11:00:00");
    let ro = pmm_db::open_read_only(&dir.db()).unwrap();

    let b = reads::batches(&ro, 10).unwrap();
    assert_eq!(b.len(), 2);
    assert_eq!(
        (b[0].batch, b[0].reason.as_str(), b[0].n_steps),
        (2, "merge", 2)
    );
    assert_eq!((b[0].n_planned, b[0].n_undone), (1, 1));
    assert_eq!(b[0].created_at, "2026-12-15T11:00:00");
    assert_eq!(b[0].updated_at, "2026-12-15T11:00:01");
    assert_eq!((b[1].n_done, b[1].n_failed, b[1].n_undo_failed), (1, 1, 0));
    assert_eq!(reads::batches(&ro, 1).unwrap().len(), 1);

    let steps = reads::steps(&ro, 2).unwrap();
    assert_eq!(steps.iter().map(|s| s.seq).collect::<Vec<_>>(), [1, 2]);
    assert_eq!(steps[1].dst, "X:\\人物\\2-2.jpg");
    let planned = reads::planned_steps(&ro).unwrap();
    assert_eq!(planned.len(), 1);
    assert_eq!((planned[0].batch, planned[0].seq), (2, 2));
}

#[test]
fn ctrl_z_passes_over_an_operation_whose_undo_was_tried() {
    let mut conn = Connection::open_in_memory().unwrap();
    pmm_db::create_schema(&mut conn).unwrap();
    assert_eq!(reads::newest_in_effect(&conn).unwrap(), None);
    add_step(&conn, 1, 1, "done", "sort", "t");
    add_step(&conn, 2, 1, "undo_failed", "sort", "t"); // the folder it made, not empty any more
    add_step(&conn, 2, 2, "undone", "sort", "t");
    add_step(&conn, 3, 1, "failed", "sort", "t");
    add_step(&conn, 4, 1, "planned", "sort", "t");
    assert_eq!(reads::newest_in_effect(&conn).unwrap(), Some(1));
    // its undo stopped there: it goes on first
    conn.execute(
        "UPDATE move_log SET error = ?1 WHERE batch = 2 AND seq = 1",
        [pmm_core::UNDOING],
    )
    .unwrap();
    assert_eq!(reads::newest_in_effect(&conn).unwrap(), Some(2));
}

// ---------------------------------------------------------------- backups (M3 plan 3.0a)

fn names_in(dir: &Path) -> Vec<String> {
    let mut v: Vec<String> = std::fs::read_dir(dir)
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    v.sort();
    v
}

fn version_in(path: &Path) -> String {
    pmm_db::schema_version(&Connection::open(path).unwrap())
        .unwrap()
        .unwrap()
}

#[test]
fn a_daily_backup_is_made_once_a_day_and_reads_as_the_database() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let conn = pmm_db::open(&dir.db()).unwrap();
    conn.execute(
        "UPDATE meta SET value = '42' WHERE key = 'data_version'",
        [],
    )
    .unwrap();
    let made = pmm_db::backup::daily_on(&conn, &dir.db(), "20261217", 7)
        .unwrap()
        .unwrap();
    assert_eq!(made, dir.0.join("backups").join("pmm-20261217.sqlite"));
    let copy = Connection::open(&made).unwrap();
    assert_eq!(pmm_db::data_version(&copy).unwrap(), 42);
    // the same day again: nothing new, the first one stays as it was
    conn.execute(
        "UPDATE meta SET value = '43' WHERE key = 'data_version'",
        [],
    )
    .unwrap();
    assert!(
        pmm_db::backup::daily_on(&conn, &dir.db(), "20261217", 7)
            .unwrap()
            .is_none()
    );
    assert_eq!(pmm_db::data_version(&copy).unwrap(), 42);
    // the real clock: today's name
    let today = pmm_db::backup::daily(&conn, &dir.db()).unwrap();
    assert!(today.is_none_or(|p| p.file_name().unwrap().len() == "pmm-20261217.sqlite".len()));
}

#[test]
fn daily_backups_keep_the_newest_seven_and_nothing_else_is_removed() {
    let dir = TempDir::new();
    make_db(&dir.db());
    let conn = pmm_db::open(&dir.db()).unwrap();
    let backups = dir.0.join("backups");
    std::fs::create_dir_all(&backups).unwrap();
    std::fs::write(backups.join("pmm-v1-20261201-120000.sqlite"), b"x").unwrap();
    std::fs::write(backups.join("memo.txt"), b"x").unwrap();
    // a copy that did not finish is replaced
    std::fs::write(backups.join("pmm-20261208.sqlite.partial"), b"broken").unwrap();
    for day in 1..=8 {
        pmm_db::backup::daily_on(&conn, &dir.db(), &format!("202612{day:02}"), 7).unwrap();
    }
    let mut want: Vec<String> = (2..=8)
        .map(|d| format!("pmm-202612{d:02}.sqlite"))
        .collect();
    want.push("memo.txt".into());
    want.push("pmm-v1-20261201-120000.sqlite".into());
    want.sort();
    assert_eq!(names_in(&backups), want);
    assert_eq!(
        version_in(&backups.join("pmm-20261208.sqlite")),
        pmm_db::SCHEMA_VERSION
    );
}

#[test]
fn opening_backs_up_before_an_upgrade_and_not_otherwise() {
    let dir = TempDir::new();
    make_v1_db(&dir.db());
    let backups = dir.0.join("backups");
    drop(pmm_db::open_with(&dir.db(), 1, STEPS).unwrap());
    assert!(!backups.exists());
    let conn = pmm_db::open_with(&dir.db(), 3, STEPS).unwrap();
    assert_eq!(pmm_db::schema_version(&conn).unwrap().as_deref(), Some("3"));
    let names = names_in(&backups);
    assert_eq!(names.len(), 1, "{names:?}");
    assert!(names[0].starts_with("pmm-v1-") && names[0].ends_with(".sqlite"));
    assert_eq!(version_in(&backups.join(&names[0])), "1");
    // a failed upgrade still leaves the backup, and the version as it was
    let dir = TempDir::new();
    make_v1_db(&dir.db());
    let broken = [Upgrade {
        from: 1,
        sql: "SELECT * FROM no_such_table",
        check: None,
    }];
    assert!(pmm_db::open_with(&dir.db(), 2, &broken).is_err());
    assert_eq!(names_in(&dir.0.join("backups")).len(), 1);
    assert_eq!(version_in(&dir.db()), "1");
}

// ----- the files to sort -----

/// The app shows the files the worker makes candidates for (tests/golden/files_to_sort.json; the worker's
/// test_match_people.py reads the same file).
#[test]
fn the_files_to_sort_are_the_workers() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../tests/golden/files_to_sort.json"
    );
    let data: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
    let mut conn = Connection::open_in_memory().unwrap();
    pmm_db::create_schema(&mut conn).unwrap();
    for f in data["folders"].as_array().unwrap() {
        conn.execute(
            "INSERT INTO folders (root, rel_dir, role, needs_check, present) VALUES ('P', ?1, ?2, ?3, ?4)",
            rusqlite::params![
                f["rel_dir"].as_str(),
                f["role"].as_str(),
                f["needs_check"].as_i64(),
                f["present"].as_i64()
            ],
        )
        .unwrap();
    }
    let mut want = Vec::new();
    for c in data["cases"].as_array().unwrap() {
        let rel = c["rel_path"].as_str().unwrap();
        conn.execute(
            "INSERT INTO files (root, rel_path, kind) VALUES ('P', ?1, 'image')",
            [rel],
        )
        .unwrap();
        if c["to_sort"].as_bool().unwrap() {
            want.push(rel.to_owned());
        }
    }
    assert!(!want.is_empty());
    let got: Vec<String> = pmm_db::sorting::files_to_sort(&conn, &[], &["P".to_owned()])
        .unwrap()
        .into_iter()
        .map(|f| f.rel_path)
        .collect();
    assert_eq!(got, want);
}
