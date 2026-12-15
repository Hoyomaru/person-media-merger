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

#[test]
fn rust_makes_the_golden_tables_and_indexes() {
    let golden =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../tests/golden/schema_objects.json");
    let want: Value = serde_json::from_str(&std::fs::read_to_string(golden).unwrap()).unwrap();
    let got = schema_objects(&new_db());
    assert_eq!(got, want);
    assert_eq!(got["tables"].as_object().unwrap().len(), 15); // design doc 2.2
}

#[test]
fn new_db_has_the_version_and_passes_checks() {
    let conn = new_db();
    assert_eq!(pmm_db::SCHEMA_VERSION, "1");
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
