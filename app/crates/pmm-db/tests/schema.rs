//! schema/pmm.sql (M1 plan 1.1): the Rust side makes the tables and indexes of tests/golden/schema_objects.json.
//! The worker's tests/test_schema.py compares the Python side with the same file, so both make the same database.

use std::path::Path;

use rusqlite::Connection;
use serde_json::{Map, Value, json};

fn new_db() -> Connection {
    let mut conn = Connection::open_in_memory().expect("open");
    pmm_db::apply_pragmas(&conn).expect("pragmas");
    pmm_db::create_schema(&mut conn).expect("schema");
    conn
}

fn strings(conn: &Connection, sql: &str) -> Vec<String> {
    let mut stmt = conn.prepare(sql).unwrap();
    stmt.query_map([], |r| r.get(0))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap()
}

/// The same shape as pmm_worker.db.schema_objects.
fn schema_objects(conn: &Connection) -> Value {
    let mut tables = Map::new();
    let mut indexes = Map::new();
    let names = strings(
        conn,
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name",
    );
    for table in names {
        let mut stmt = conn
            .prepare(&format!("PRAGMA table_info('{table}')"))
            .unwrap();
        let columns: Vec<Value> = stmt
            .query_map([], |r| {
                Ok(json!({
                    "name": r.get::<_, String>(1)?,
                    "type": r.get::<_, String>(2)?,
                    "notnull": r.get::<_, i64>(3)? != 0,
                    "default": r.get::<_, Option<String>>(4)?,
                    "pk": r.get::<_, i64>(5)?,
                }))
            })
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        tables.insert(table.clone(), Value::Array(columns));

        let mut stmt = conn
            .prepare(&format!("PRAGMA index_list('{table}')"))
            .unwrap();
        let list: Vec<(String, bool, String, bool)> = stmt
            .query_map([], |r| {
                Ok((
                    r.get(1)?,
                    r.get::<_, i64>(2)? != 0,
                    r.get(3)?,
                    r.get::<_, i64>(4)? != 0,
                ))
            })
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        for (name, unique, origin, partial) in list {
            let mut stmt = conn
                .prepare(&format!("PRAGMA index_info('{name}')"))
                .unwrap();
            let columns: Vec<Option<String>> = stmt
                .query_map([], |r| r.get(2))
                .unwrap()
                .collect::<Result<_, _>>()
                .unwrap();
            indexes.insert(
                name,
                json!({
                    "table": table,
                    "unique": unique,
                    "origin": origin,
                    "partial": partial,
                    "columns": columns,
                }),
            );
        }
    }
    json!({ "tables": tables, "indexes": indexes })
}

fn golden() -> Value {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../tests/golden/schema_objects.json");
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

#[test]
fn rust_makes_the_golden_tables_and_indexes() {
    let got = schema_objects(&new_db());
    assert_eq!(got, golden());
    // design doc 2.2's 15, and person_reps (version 2)
    assert_eq!(got["tables"].as_object().unwrap().len(), 16);
}

#[test]
fn a_version_1_database_opens_as_the_golden_one_and_keeps_its_rows() {
    let dir = std::env::temp_dir().join(format!("pmm-db-upgrade-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(pmm_db::DB_NAME);
    {
        let conn = Connection::open(&path).unwrap();
        conn.execute_batch(include_str!("fixtures/schema_v1.sql"))
            .unwrap();
        conn.execute_batch(
            "INSERT INTO persons (id, name, created_at) VALUES (7, '山田', '2026-12-01T00:00:00');
             UPDATE meta SET value = '5' WHERE key = 'data_version';",
        )
        .unwrap();
    }
    {
        let conn = pmm_db::open(&path).unwrap();
        assert_eq!(
            pmm_db::schema_version(&conn).unwrap().as_deref(),
            Some(pmm_db::SCHEMA_VERSION)
        );
        assert_eq!(schema_objects(&conn), golden());
        let name: String = conn
            .query_row("SELECT name FROM persons WHERE id = 7", [], |r| r.get(0))
            .unwrap();
        assert_eq!(name, "山田");
        assert_eq!(pmm_db::data_version(&conn).unwrap(), 5);
        let ok: String = conn
            .query_row("PRAGMA integrity_check", [], |r| r.get(0))
            .unwrap();
        assert_eq!(ok, "ok");
    }
    // the database as it was before the upgrade is kept
    let backups: Vec<_> = std::fs::read_dir(dir.join("backups"))
        .unwrap()
        .map(|e| e.unwrap().file_name().into_string().unwrap())
        .collect();
    assert!(
        backups.len() == 1 && backups[0].starts_with("pmm-v1-"),
        "{backups:?}"
    );
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn new_db_has_the_version_and_passes_checks() {
    let conn = new_db();
    assert_eq!(pmm_db::SCHEMA_VERSION, "2");
    assert_eq!(
        pmm_db::schema_version(&conn).unwrap().as_deref(),
        Some(pmm_db::SCHEMA_VERSION)
    );
    let fk: i64 = conn
        .query_row("PRAGMA foreign_keys", [], |r| r.get(0))
        .unwrap();
    assert_eq!(fk, 1);
    let ok: String = conn
        .query_row("PRAGMA integrity_check", [], |r| r.get(0))
        .unwrap();
    assert_eq!(ok, "ok");
    assert!(strings(&conn, "PRAGMA foreign_key_check").is_empty());
}

#[test]
fn foreign_keys_are_enforced() {
    let conn = new_db();
    let err = conn
        .execute("INSERT INTO frames (file_id, idx) VALUES (999, 0)", [])
        .unwrap_err();
    assert!(err.to_string().contains("FOREIGN KEY"), "{err}");
}

#[test]
fn a_file_database_is_in_wal_mode() {
    let dir = std::env::temp_dir().join(format!("pmm-db-test-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("pmm.sqlite");
    let _ = std::fs::remove_file(&path);
    {
        let mut conn = Connection::open(&path).unwrap();
        pmm_db::apply_pragmas(&conn).unwrap();
        pmm_db::create_schema(&mut conn).unwrap();
        let mode: String = conn
            .query_row("PRAGMA journal_mode", [], |r| r.get(0))
            .unwrap();
        assert_eq!(mode, "wal");
    }
    std::fs::remove_dir_all(&dir).unwrap();
}
