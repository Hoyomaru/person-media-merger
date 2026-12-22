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
    // design doc 2.2's 15, person_reps (version 2), face_vecs and frame_vecs (version 3)
    assert_eq!(got["tables"].as_object().unwrap().len(), 18);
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
        assert_eq!(statements(&conn), statements(&new_db()));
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

/// Each table's and index's CREATE statement without comments, spaces and quotes: the CHECKs, REFERENCES and
/// WITHOUT ROWID, which the golden file does not show.
fn statements(conn: &Connection) -> Vec<String> {
    strings(
        conn,
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type, name",
    )
    .iter()
    .map(|sql| {
        sql.lines()
            .map(|l| l.split("--").next().unwrap())
            .flat_map(str::chars)
            .filter(|c| !c.is_whitespace() && *c != '"')
            .collect()
    })
    .collect()
}

fn version_4() -> Connection {
    let conn = Connection::open_in_memory().unwrap();
    pmm_db::apply_pragmas(&conn).unwrap();
    conn.execute_batch(include_str!("fixtures/schema_v4.sql"))
        .unwrap();
    conn
}

/// Version 4 with a face and a frame of each kind of vector, at `path`.
fn make_version_4(path: &Path) {
    let conn = Connection::open(path).unwrap();
    pmm_db::apply_pragmas(&conn).unwrap();
    conn.execute_batch(include_str!("fixtures/schema_v4.sql"))
        .unwrap();
    conn.execute_batch(
        "INSERT INTO worker_runs (id, command, args_json, started_at, status)
             VALUES (3, 'match-people', '{}', 't', 'done');
         INSERT INTO files (id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image'), (2, 'r', 'b.mp4', 'video');
         INSERT INTO feature_shards VALUES (1, 'dino', '00001.f16', 384, 3), (2, 'face', '00002.f16', 512, 2),
             (3, 'face_kprpe', '00003.f16', 512, 2), (4, 'siglip2', '00004.f16', 768, 2), (6, 'dinov3', '00006.f16', 768, 2);
         INSERT INTO frames (id, file_id, idx, pts, phash, dino_shard, dino_row) VALUES
             (1, 1, 0, NULL, -5, 1, 0), (2, 2, 0, 1.5, 7, 1, 2), (8, 2, 1, 6.5, NULL, NULL, NULL);
         INSERT INTO faces (id, file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll,
                            emb_shard, emb_row) VALUES
             (5, 1, 1, 1.5, 2, 3, 4, 0.9, 50, 9, 1, 2, 3, 2, 0), (9, 2, 2, 5, 6, 7, 8, 0.8, 60, 8, NULL, NULL, NULL, NULL, NULL);
         INSERT INTO face_vecs VALUES (5, 'face_kprpe', 3, 0), (9, 'face_kprpe', 3, 1);
         INSERT INTO frame_vecs VALUES (1, 'siglip2', 4, 0), (1, 'dinov3', 6, 0), (2, 'dinov3', 6, 1);
         INSERT INTO persons (id, name, cover_face_id, created_at) VALUES (7, '山田', 5, 't');
         INSERT INTO match_candidates VALUES (1, 1, 7, 0.8, 'face', 5, 9, 3);
         INSERT INTO framegrab_checked VALUES (1, 'b2:x', 't1', 1, 'dino');
         INSERT INTO meta (key, value) VALUES ('migrated_from_v25', '{}');
         UPDATE meta SET value = '12' WHERE key = 'data_version';",
    )
    .unwrap();
}

#[test]
fn a_version_4_database_loses_only_the_older_vectors_places() {
    let dir = std::env::temp_dir().join(format!("pmm-db-upgrade-v4-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(pmm_db::DB_NAME);
    make_version_4(&path);
    // every row of every table, but for the columns and the shards that go
    let read = |conn: &Connection| -> Vec<(String, Vec<String>)> {
        strings(
            conn,
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name",
        )
        .into_iter()
        .map(|t| {
            let columns: Vec<String> = strings(
                conn,
                &format!("SELECT name FROM pragma_table_info('{t}') ORDER BY cid"),
            )
            .into_iter()
            .filter(|c| !["dino_shard", "dino_row", "emb_shard", "emb_row"].contains(&c.as_str()))
            .collect();
            let only = match t.as_str() {
                "feature_shards" => "WHERE kind NOT IN ('dino', 'face')",
                "meta" => "WHERE key <> 'schema_version'",
                _ => "",
            };
            let rows = strings(
                conn,
                &format!(
                    "SELECT json_array({}) FROM {t} {only} ORDER BY 1",
                    columns.join(", ")
                ),
            );
            (t, rows)
        })
        .collect()
    };
    let before = read(&Connection::open(&path).unwrap());
    assert!(before.iter().map(|(_, rows)| rows.len()).sum::<usize>() > 20);
    {
        let conn = pmm_db::open(&path).unwrap();
        assert_eq!(read(&conn), before);
        assert_eq!(schema_objects(&conn), golden());
        assert_eq!(statements(&conn), statements(&new_db()));
        assert!(strings(&conn, "PRAGMA foreign_key_check").is_empty());
        assert_eq!(strings(&conn, "PRAGMA integrity_check"), ["ok"]);
        let kinds = strings(&conn, "SELECT kind FROM feature_shards ORDER BY id");
        assert_eq!(kinds, ["face_kprpe", "siglip2", "dinov3"]);
        // the vectors still go away with their face
        conn.execute("DELETE FROM faces WHERE id = 9", []).unwrap();
        assert_eq!(
            strings(&conn, "SELECT json_array(face_id) FROM face_vecs"),
            ["[5]"]
        );
    }
    let backups: Vec<_> = std::fs::read_dir(dir.join("backups"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(backups.len(), 1, "{backups:?}");
    let kept = Connection::open(&backups[0]).unwrap();
    assert_eq!(pmm_db::schema_version(&kept).unwrap().as_deref(), Some("4"));
    assert_eq!(read(&kept), before);
    assert_eq!(
        strings(
            &kept,
            "SELECT json_array(emb_shard, emb_row) FROM faces WHERE id = 5"
        ),
        ["[2,0]"]
    );
    drop(kept);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn a_database_of_the_older_face_model_is_refused_as_it_is() {
    let dir = std::env::temp_dir().join(format!("pmm-db-upgrade-old-face-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(pmm_db::DB_NAME);
    make_version_4(&path);
    let set = |sql: &str| Connection::open(&path).unwrap().execute_batch(sql).unwrap();
    set("UPDATE meta SET value = 'buffalo_l' WHERE key = 'face_model'");
    for _ in 0..2 {
        let e = pmm_db::open(&path).unwrap_err();
        assert!(matches!(e, pmm_db::DbError::OldFaceModel), "{e}");
    }
    let conn = Connection::open(&path).unwrap();
    assert_eq!(pmm_db::schema_version(&conn).unwrap().as_deref(), Some("4"));
    assert_eq!(
        strings(
            &conn,
            "SELECT json_array(emb_shard) FROM faces WHERE id = 5"
        ),
        ["[2]"]
    );
    drop(conn);
    assert!(!dir.join("backups").exists(), "no backup at every start");
    // nothing told apart yet: nothing is lost
    set("DELETE FROM match_candidates; DELETE FROM faces;");
    let conn = pmm_db::open(&path).unwrap();
    assert_eq!(face_model(&conn), "face_kprpe");
    drop(conn);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn a_version_2_database_keeps_its_vectors_and_candidates() {
    let dir = std::env::temp_dir().join(format!("pmm-db-upgrade-v2-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(pmm_db::DB_NAME);
    // every row of the two tables made anew, and the shard each face and frame points at
    const ROWS: [&str; 4] = [
        "SELECT json_array(id, kind, path, dim, committed_rows) FROM feature_shards ORDER BY id",
        "SELECT json_array(file_id, rank, person_id, score, via, q_face_id, ref_face_id, run_id)
             FROM match_candidates ORDER BY file_id, rank",
        "SELECT json_array(f.id, f.emb_row, s.kind, s.path) FROM faces f
             JOIN feature_shards s ON s.id = f.emb_shard ORDER BY f.id",
        "SELECT json_array(f.id, f.dino_row, s.kind, s.path) FROM frames f
             JOIN feature_shards s ON s.id = f.dino_shard ORDER BY f.id",
    ];
    let read = |conn: &Connection| ROWS.map(|sql| strings(conn, sql));
    let before = {
        let conn = Connection::open(&path).unwrap();
        pmm_db::apply_pragmas(&conn).unwrap();
        conn.execute_batch(include_str!("fixtures/schema_v2.sql"))
            .unwrap();
        conn.execute_batch(
            "INSERT INTO worker_runs (id, command, args_json, started_at, status)
                 VALUES (3, 'match-people', '{}', 't', 'done');
             INSERT INTO files (id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image'), (2, 'r', 'b.mp4', 'video');
             INSERT INTO feature_shards VALUES (1, 'dino', '00001.f16', 384, 3), (4, 'face', '00004.f16', 512, 2);
             INSERT INTO frames (id, file_id, idx, dino_shard, dino_row) VALUES (1, 1, 0, 1, 0), (2, 2, 0, 1, 2);
             INSERT INTO faces (id, file_id, frame_id, emb_shard, emb_row) VALUES (5, 1, 1, 4, 0), (9, 2, 2, 4, 1);
             INSERT INTO match_candidates VALUES
                 (1, 1, 7, 0.8, 'face', 5, 9, 3), (1, 2, 8, 0.5, 'face', 5, NULL, 3),
                 (2, 1, 7, 1.0, 'same_content', NULL, NULL, 3);",
        )
        .unwrap();
        read(&conn)
    };
    assert_eq!(before.each_ref().map(Vec::len), [2, 3, 2, 2]);
    {
        // as far as version 4: the next step takes the vectors away
        let conn = pmm_db::open_with(&path, 4, pmm_db::UPGRADES).unwrap();
        assert_eq!(read(&conn), before);
        assert_eq!(statements(&conn), statements(&version_4()));
        // its vectors are the old model's
        assert_eq!(face_model(&conn), "buffalo_l");
        assert!(strings(&conn, "PRAGMA foreign_key_check").is_empty());
        conn.execute_batch(
            "INSERT INTO feature_shards VALUES (5, 'face_kprpe', '00005.f16', 512, 1);
             INSERT INTO match_candidates VALUES (2, 2, 8, 0.4, 'scene', NULL, NULL, 3);",
        )
        .unwrap();
    }
    let backups: Vec<_> = std::fs::read_dir(dir.join("backups"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(backups.len(), 1, "{backups:?}");
    let kept = Connection::open(&backups[0]).unwrap();
    assert_eq!(pmm_db::schema_version(&kept).unwrap().as_deref(), Some("2"));
    assert_eq!(read(&kept), before);
    drop(kept);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn a_version_3_database_keeps_its_frame_grab_checks_as_the_old_pmms() {
    let dir = std::env::temp_dir().join(format!("pmm-db-upgrade-v3-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(pmm_db::DB_NAME);
    const ROWS: &str = "SELECT json_array(image_id, fp, checked_at, matched) FROM framegrab_checked
                            ORDER BY image_id";
    let before = {
        let conn = Connection::open(&path).unwrap();
        pmm_db::apply_pragmas(&conn).unwrap();
        conn.execute_batch(include_str!("fixtures/schema_v3.sql"))
            .unwrap();
        conn.execute_batch(
            "INSERT INTO files (id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image'), (2, 'r', 'b.jpg', 'image');
             INSERT INTO framegrab_checked VALUES (1, 'b2:x', 't1', 1), (2, NULL, 't2', 0);",
        )
        .unwrap();
        strings(&conn, ROWS)
    };
    assert_eq!(before.len(), 2);
    {
        let conn = pmm_db::open(&path).unwrap();
        assert_eq!(strings(&conn, ROWS), before);
        assert_eq!(
            strings(&conn, "SELECT DISTINCT kind FROM framegrab_checked"),
            ["dino"]
        );
        assert_eq!(schema_objects(&conn), golden());
        assert_eq!(statements(&conn), statements(&new_db()));
        assert!(strings(&conn, "PRAGMA foreign_key_check").is_empty());
        // the worker's checks from now on, and nothing else
        conn.execute(
            "UPDATE framegrab_checked SET kind = 'dinov3' WHERE image_id = 2",
            [],
        )
        .unwrap();
        let err = conn
            .execute(
                "UPDATE framegrab_checked SET kind = 'siglip2' WHERE image_id = 1",
                [],
            )
            .unwrap_err();
        assert!(err.to_string().contains("CHECK"), "{err}");
    }
    let backups: Vec<_> = std::fs::read_dir(dir.join("backups"))
        .unwrap()
        .map(|e| e.unwrap().path())
        .collect();
    assert_eq!(backups.len(), 1, "{backups:?}");
    let kept = Connection::open(&backups[0]).unwrap();
    assert_eq!(pmm_db::schema_version(&kept).unwrap().as_deref(), Some("3"));
    assert_eq!(strings(&kept, ROWS), before);
    drop(kept);
    std::fs::remove_dir_all(&dir).unwrap();
}

fn face_model(conn: &Connection) -> String {
    pmm_db::sorting::meta(conn, "face_model").unwrap().unwrap()
}

#[test]
fn the_new_vectors_go_away_with_their_face_and_frame() {
    let conn = new_db();
    assert_eq!(face_model(&conn), "face_kprpe");
    conn.execute_batch(
        "INSERT INTO files (id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image'), (2, 'r', 'b.jpg', 'image');
         INSERT INTO frames (id, file_id, idx) VALUES (1, 1, 0), (2, 2, 0);
         INSERT INTO faces (id, file_id, frame_id) VALUES (1, 1, 1), (2, 2, 2);
         INSERT INTO face_vecs VALUES (1, 'face_kprpe', 1, 0), (2, 'face_kprpe', 1, 1);
         INSERT INTO frame_vecs VALUES (1, 'siglip2', 2, 0), (1, 'dinov3', 3, 0), (2, 'siglip2', 2, 1);",
    )
    .unwrap();
    for (sql, why) in [
        (
            "INSERT INTO face_vecs VALUES (1, 'face_kprpe', 1, 2)",
            "UNIQUE",
        ),
        ("INSERT INTO face_vecs VALUES (1, 'siglip2', 1, 2)", "CHECK"),
        (
            "INSERT INTO frame_vecs VALUES (9, 'siglip2', 1, 2)",
            "FOREIGN KEY",
        ),
    ] {
        let err = conn.execute(sql, []).unwrap_err();
        assert!(err.to_string().contains(why), "{sql}: {err}");
    }
    conn.execute_batch(
        "DELETE FROM faces WHERE file_id = 1; DELETE FROM frames WHERE file_id = 1;",
    )
    .unwrap();
    let left = |t: &str| strings(&conn, &format!("SELECT json_array(shard, row) FROM {t}"));
    assert_eq!(left("face_vecs"), ["[1,1]"]);
    assert_eq!(left("frame_vecs"), ["[2,1]"]);
}

#[test]
fn new_db_has_the_version_and_passes_checks() {
    let conn = new_db();
    assert_eq!(pmm_db::SCHEMA_VERSION, "5");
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
