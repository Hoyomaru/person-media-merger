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
    for v in ["2", "x"] {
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
    },
    Upgrade {
        from: 1,
        sql: "CREATE TABLE extra (a INTEGER)",
    },
];

#[test]
fn upgrades_run_one_step_at_a_time() {
    let dir = TempDir::new();
    make_db(&dir.db());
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
    make_db(&dir.db());
    let mut conn = Connection::open(dir.db()).unwrap();
    assert!(matches!(
        pmm_db::upgrade_with(&mut conn, 3, &STEPS[..1]),
        Err(DbError::NoUpgrade(1))
    ));
    let broken = [Upgrade {
        from: 1,
        sql: "CREATE TABLE extra (a INTEGER); SELECT * FROM no_such_table",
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
