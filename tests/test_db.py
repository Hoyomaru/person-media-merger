import sqlite3

import pytest

from pmm.db import SCHEMA_VERSION, backup_db, nav_version, open_db

TABLES = {
    "meta", "files", "frames", "faces", "feature_shards", "dup_groups",
    "dup_members", "framegrab_matches", "batches", "move_ops", "created_dirs", "video_pair_checks",
}


def test_open_sets_wal_and_full_sync(tmp_path):
    conn = open_db(tmp_path / "sub" / "pmm.sqlite")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.row_factory is sqlite3.Row
    conn.close()


def test_schema_tables_exist_and_idempotent(tmp_path):
    p = tmp_path / "pmm.sqlite"
    open_db(p).close()
    conn = open_db(p)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    rows = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchall()
    assert [r["value"] for r in rows] == [SCHEMA_VERSION]
    conn.close()


def test_kind_check_constraint(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO files(root, rel_path, kind) VALUES ('r', 'a', 'x')")
    conn.execute("INSERT INTO files(root, rel_path, kind) VALUES ('r', 'a', 'image')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO frames(file_id, idx) VALUES (999, 0)")
    conn.close()


def test_backup_keeps_latest_n(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    bdir = tmp_path / "backups"
    other = bdir / "notes.txt"
    bdir.mkdir()
    other.write_text("keep me")
    made = [backup_db(conn, bdir, "scan", 10) for _ in range(12)]
    left = sorted(p for p in bdir.iterdir() if p != other)
    assert len(left) == 10
    assert left == sorted(made[2:])
    assert other.exists()
    b = sqlite3.connect(made[-1])
    assert b.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    b.close()
    conn.close()


def test_backup_label_sanitized_and_keep_validated(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    p = backup_db(conn, tmp_path / "b", 'a/b:c*"..\\d', 3)
    assert p.parent == tmp_path / "b"
    assert not any(c in p.name for c in '/\\:*"?<>|')
    with pytest.raises(ValueError):
        backup_db(conn, tmp_path / "b", "x", 0)
    conn.close()


def test_open_sets_busy_timeout(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    conn.close()


def test_open_db_does_not_rerun_the_schema_on_an_initialized_db(tmp_path):
    p = tmp_path / "pmm.sqlite"
    conn = open_db(p)
    conn.execute("DROP TABLE created_dirs")  # the schema script would recreate it
    conn.commit()
    conn.close()
    conn = open_db(p)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "created_dirs" not in names
    conn.close()
    # a DB file that is not initialized yet still gets its schema
    fresh = open_db(tmp_path / "other.sqlite")
    assert "created_dirs" in {r["name"] for r in fresh.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    fresh.close()


def test_old_schema_version_is_refused(tmp_path):
    from pmm.db import SchemaMismatch

    p = tmp_path / "pmm.sqlite"
    conn = open_db(p)
    conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(SchemaMismatch, match="版が 1"):
        open_db(p)


def test_cli_reports_schema_mismatch_without_traceback(tmp_path, capsys, monkeypatch):
    from pmm import cli, db

    def refuse(path):
        raise db.SchemaMismatch("データベースの版が合いません")

    monkeypatch.setattr(cli, "_dispatch", lambda args: refuse(None))
    assert cli.main(["scan", "--config", str(tmp_path / "x.toml")]) == 2
    assert "版が合いません" in capsys.readouterr().err


def test_version_2_database_is_migrated_and_videos_are_analyzed_again(tmp_path):
    p = tmp_path / "pmm.sqlite"
    conn = open_db(p)
    conn.execute("DROP TABLE video_pair_checks")
    conn.execute("ALTER TABLE files DROP COLUMN detail_q")
    conn.execute("ALTER TABLE files DROP COLUMN detail_fp")
    conn.execute("ALTER TABLE files DROP COLUMN audio_bps")
    conn.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state) VALUES ('r', 'v.mp4', 'video', 'done')")
    conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state, analysis_error, model_failures)"
                 " VALUES ('r', 'w.mp4', 'video', 'error', 'no frames decoded', 2)")
    conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state) VALUES ('r', 'i.jpg', 'image', 'done')")
    conn.execute("INSERT INTO framegrab_checked(image_id, fp, matched) VALUES (3, 'x', 0)")
    conn.commit()
    conn.close()
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    conn.execute("SELECT * FROM video_pair_checks").fetchall()
    rows = {r["rel_path"]: r for r in conn.execute("SELECT * FROM files")}
    assert rows["v.mp4"]["analysis_state"] == "pending" and rows["w.mp4"]["analysis_state"] == "pending"
    assert rows["w.mp4"]["analysis_error"] is None and rows["w.mp4"]["model_failures"] == 0
    assert rows["i.jpg"]["analysis_state"] == "done"
    assert rows["i.jpg"]["detail_q"] is None and "detail_fp" in rows["i.jpg"].keys()  # 3 -> 4 ran too
    assert "audio_bps" in rows["i.jpg"].keys()  # and 4 -> 5
    assert conn.execute("SELECT COUNT(*) FROM framegrab_checked").fetchone()[0] == 0
    assert any(b.name.endswith("before-migrate-2.sqlite") for b in (tmp_path / "backups").iterdir())
    conn.close()


PEOPLE_TABLES = ("people_runs", "people_folders", "people_reps", "people_members", "people_proposals", "people_decisions")


def test_migrate_5_to_6_adds_people_tables_and_keeps_1a(tmp_path):
    p = tmp_path / "pmm.sqlite"
    conn = open_db(p)
    for t in reversed(PEOPLE_TABLES):
        conn.execute(f"DROP TABLE {t}")
    conn.execute("UPDATE meta SET value='5' WHERE key='schema_version'")
    conn.execute("INSERT INTO files(root, rel_path, kind) VALUES ('r', 'a.jpg', 'image')")
    conn.execute("INSERT INTO dup_groups(kind) VALUES ('exact')")
    conn.commit()
    conn.close()
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(PEOPLE_TABLES) <= names
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM dup_groups").fetchone()[0] == 1
    assert any(b.name.endswith("before-migrate-5.sqlite") for b in (tmp_path / "backups").iterdir())
    conn.close()


STRUCTURE_TABLES = ("categories", "persons", "person_folders", "person_files", "combos", "main_choices", "main_pending", "counters",
                    "placed", "dir_ops")


def _as_version_6(conn):
    for t in ("placed", "dir_ops", "main_choices", "main_pending", "person_files", "combos", "person_folders", "persons", "categories",
              "counters"):
        conn.execute(f"DROP TABLE {t}")
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='batches'").fetchone()[0]
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("ALTER TABLE batches RENAME TO batches_v7")
    conn.execute(sql.replace(",'person_move'", ""))
    conn.execute("INSERT INTO batches SELECT * FROM batches_v7")
    conn.execute("DROP TABLE batches_v7")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("UPDATE meta SET value='6' WHERE key='schema_version'")


def test_migrate_6_to_7_keeps_batches_and_ops(tmp_path):
    p = tmp_path / "pmm.sqlite"
    conn = open_db(p)
    _as_version_6(conn)
    conn.execute("INSERT INTO files(id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image')")
    conn.execute("INSERT INTO batches(id, kind, state) VALUES (1, 'dup_retreat', 'done'), (2, 'framegrab_retreat', 'undone')")
    conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, state) VALUES (1, 1, 1, 'done'), (1, 2, 1, 'skipped'),"
                 " (2, 1, 1, 'undone')")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO batches(kind, state) VALUES ('person_move', 'planned')")
    conn.rollback()
    conn.close()
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM move_ops").fetchone()[0] == 3
    conn.execute("INSERT INTO batches(kind, state) VALUES ('person_move', 'planned')")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert set(STRUCTURE_TABLES) <= names and "batches_v7" not in names
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert any(b.name.endswith("before-migrate-6.sqlite") for b in (tmp_path / "backups").iterdir())
    conn.close()


NAV_TRIGGERS = {
    "trg_nav_dup_groups_ins", "trg_nav_dup_groups_del", "trg_nav_dup_groups_upd",
    "trg_nav_dup_members_ins", "trg_nav_dup_members_del", "trg_nav_dup_members_upd",
    "trg_nav_batches_ins", "trg_nav_batches_del", "trg_nav_batches_upd",
    "trg_nav_move_ops_ins", "trg_nav_move_ops_del", "trg_nav_move_ops_upd",
    "trg_nav_files_upd",
    "trg_nav_people_runs_ins", "trg_nav_people_runs_del",
    "trg_nav_people_decisions_ins", "trg_nav_people_decisions_del", "trg_nav_people_decisions_upd",
    "trg_nav_persons_ins", "trg_nav_persons_del", "trg_nav_persons_upd",
    "trg_nav_person_folders_ins", "trg_nav_person_folders_del", "trg_nav_person_folders_upd",
}


def _nav_triggers(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_nav_%'")}


def test_new_database_has_every_nav_trigger(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    assert _nav_triggers(conn) == NAV_TRIGGERS
    assert nav_version(conn) == 0
    conn.close()


def test_nav_version_bumps_on_counted_tables(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    v0 = nav_version(conn)
    gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact','open')").lastrowid
    assert nav_version(conn) == v0 + 1
    conn.execute("UPDATE dup_groups SET status='decided' WHERE id=?", (gid,))
    assert nav_version(conn) == v0 + 2
    conn.execute("UPDATE dup_groups SET status='open' WHERE id=?", (gid,))  # undo of a decision
    assert nav_version(conn) == v0 + 3
    conn.close()


def test_nav_version_bumps_when_a_people_decision_is_undone(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    did = conn.execute("INSERT INTO people_decisions(kind, a_root, a_dir, verdict, decided_at)"
                       " VALUES ('pair', 'r', 'a', 'same', '2026-11-21T00:00:00')").lastrowid
    v = nav_version(conn)
    conn.execute("DELETE FROM people_decisions WHERE id=?", (did,))  # undo removes the decision's row
    assert nav_version(conn) == v + 1
    conn.close()


def test_nav_version_ignores_unrelated_columns(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    fid = conn.execute("INSERT INTO files(root, rel_path, kind, size, mtime_ns, present) VALUES ('r','a.jpg','image',1,1,1)").lastrowid
    v = nav_version(conn)
    conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (fid,))
    conn.execute("UPDATE files SET present=1 WHERE id=?", (fid,))  # same value
    assert nav_version(conn) == v
    conn.execute("UPDATE files SET present=0 WHERE id=?", (fid,))
    assert nav_version(conn) == v + 1
    conn.close()


def test_nav_version_sees_other_connections(tmp_path):
    path = tmp_path / "a.sqlite"
    web, cli = open_db(path), open_db(path)
    v = nav_version(web)
    cli.execute("INSERT INTO people_runs(created_at, settings_json) VALUES ('2026-11-21T00:00:00', '{}')")
    cli.commit()
    assert nav_version(web) == v + 1
    web.close()
    cli.close()


def test_migrate_8_to_9_adds_triggers_and_keeps_rows(tmp_path):
    p = tmp_path / "pmm.sqlite"
    conn = open_db(p)
    conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('visual', 'decided')")
    for name in _nav_triggers(conn):
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DELETE FROM meta WHERE key='nav_version'")
    conn.execute("UPDATE meta SET value='8' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT value FROM meta WHERE key='nav_version'").fetchone() is not None
    assert _nav_triggers(conn) == NAV_TRIGGERS
    assert [tuple(r) for r in conn.execute("SELECT kind, status FROM dup_groups")] == [("visual", "decided")]
    assert any(b.name.endswith("before-migrate-8.sqlite") for b in (tmp_path / "backups").iterdir())
    conn.close()


def test_schema_comments_have_no_semicolons():
    """Migrations split schema.sql at ';': one inside a comment would cut a statement in two."""
    from importlib import resources

    schema = resources.files("pmm").joinpath("schema.sql").read_text(encoding="utf-8")
    bad = [ln for ln in schema.splitlines() if "--" in ln and ";" in ln.split("--", 1)[1]]
    assert bad == []
