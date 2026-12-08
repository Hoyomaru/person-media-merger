import sqlite3

import pytest

from pmm.db import SCHEMA_VERSION, SchemaMismatch, backup_db, nav_version, open_db, version_problem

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


def _set_version(path, version, *more):
    conn = open_db(path)
    for stmt in more:
        conn.execute(stmt)
    conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (version,))
    conn.commit()
    conn.close()


def _version_and_tables(path):
    conn = sqlite3.connect(path)
    try:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        return version, names
    finally:
        conn.close()


def test_older_database_is_refused_and_left_as_it_is(tmp_path):
    p = tmp_path / "pmm.sqlite"
    _set_version(p, "23", "DROP TABLE leftover_skips")  # what a version 23 database lacks
    before = _version_and_tables(p)
    with pytest.raises(SchemaMismatch, match="版が 23") as e:
        open_db(p)
    assert "a1d5282" in str(e.value) and "変えていません" in str(e.value)
    assert _version_and_tables(p) == before
    assert not (tmp_path / "backups").exists()


def test_oldest_known_version_is_refused_the_same_way(tmp_path):
    p = tmp_path / "pmm.sqlite"
    _set_version(p, "2")
    with pytest.raises(SchemaMismatch, match="版が 2 で") as e:
        open_db(p)
    assert "a1d5282" in str(e.value)
    assert _version_and_tables(p)[0] == "2"


def test_newer_database_is_refused_and_left_as_it_is(tmp_path):
    p = tmp_path / "pmm.sqlite"
    newer = str(int(SCHEMA_VERSION) + 1)
    _set_version(p, newer)
    before = _version_and_tables(p)
    with pytest.raises(SchemaMismatch, match="新しい pmm"):
        open_db(p)
    assert _version_and_tables(p) == before


def test_version_problem():
    assert version_problem(SCHEMA_VERSION) is None
    assert "a1d5282" in version_problem("23")
    assert "新しい" in version_problem(str(int(SCHEMA_VERSION) + 1))
    assert "読めません" in version_problem("x") and "読めません" in version_problem(None)


def test_cli_reports_schema_mismatch_without_traceback(tmp_path, capsys, monkeypatch):
    from pmm import cli, db

    def refuse(path):
        raise db.SchemaMismatch("データベースの版が合いません")

    monkeypatch.setattr(cli, "_dispatch", lambda args: refuse(None))
    assert cli.main(["scan", "--config", str(tmp_path / "x.toml")]) == 2
    assert "版が合いません" in capsys.readouterr().err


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
