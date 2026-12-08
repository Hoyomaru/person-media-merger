"""The schema's version and its upgrade steps (the procedure is at the top of pmm/db.py)."""
import hashlib
import sqlite3
from importlib import resources
from pathlib import Path

import pytest

from pmm import db
from pmm.db import SCHEMA_VERSION, SchemaMismatch, Step, open_db
from pmm.menu.state import read_state

# schema.sql's SHA-256 (line ends as LF) at SCHEMA_VERSION. When schema.sql changes, the version goes up with it.
SCHEMA_SHA256 = ("25", "fedcc8d68d3dda2af592d6be0c1982301bde0d2381e385a54a88cdff089936ca")

FIXTURES = Path(__file__).parent / "fixtures"


def _schema_text() -> str:
    return resources.files("pmm").joinpath("schema.sql").read_text(encoding="utf-8")


def test_schema_sql_changes_come_with_a_new_version():
    digest = hashlib.sha256(_schema_text().replace("\r\n", "\n").encode("utf-8")).hexdigest()
    assert (SCHEMA_VERSION, digest) == SCHEMA_SHA256, (
        "schema.sql and SCHEMA_VERSION moved apart. If schema.sql changed: follow the steps at the top of"
        f" pmm/db.py, then set SCHEMA_SHA256 here to ({SCHEMA_VERSION!r}, {digest!r}) for the new version."
    )


def test_the_version_is_written_in_one_place():
    assert "schema_version" not in _schema_text()


def test_steps_go_from_the_oldest_version_to_the_current_one():
    assert [s.version for s in db._STEPS] == [str(v) for v in range(int(db.OLDEST_VERSION), int(SCHEMA_VERSION))]


def _shape(conn: sqlite3.Connection) -> dict:
    """What a step must leave as a new database has it: tables with their columns and foreign keys, indexes,
    triggers. Column order is left out (ALTER TABLE ADD COLUMN puts a column last)."""
    out = {}
    for name, kind, table in conn.execute(
            "SELECT name, type, tbl_name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"):
        if kind == "table":
            cols = sorted(tuple(r)[1:] for r in conn.execute(f"PRAGMA table_info('{name}')"))
            fks = sorted(tuple(r)[2:] for r in conn.execute(f"PRAGMA foreign_key_list('{name}')"))
            out[name] = (kind, cols, fks)
        elif kind == "index":
            cols = [r[2] for r in conn.execute(f"PRAGMA index_info('{name}')")]
            unique = conn.execute(f"PRAGMA index_list('{table}')").fetchall()
            out[name] = (kind, table, cols, [tuple(r)[2] for r in unique if r[1] == name])
        else:
            out[name] = (kind, table)
    return out


@pytest.mark.parametrize("step", db._STEPS, ids=lambda s: f"from_{s.version}")
def test_step_makes_the_same_database_as_a_new_one(tmp_path, step):
    old = FIXTURES / f"schema_v{step.version}.sql"
    assert old.exists(), f"save the schema of version {step.version} as {old} (see the top of pmm/db.py)"
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(old.read_text(encoding="utf-8"))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (step.version,))
    conn.commit()
    conn.close()
    upgraded = open_db(path)
    fresh = open_db(tmp_path / "new.sqlite")
    try:
        assert upgraded.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == db.SCHEMA_VERSION
        assert _shape(upgraded) == _shape(fresh)
        assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        upgraded.close()
        fresh.close()


def test_lookups_by_file_and_by_folder_use_an_index(tmp_path):
    """undo_blockers looks up the batches of each file this batch moved; relocate looks up a folder in placed once
    per moved file. Without their indexes both read the whole table every time."""
    from pmm.move.undo import undo_blockers

    conn = open_db(tmp_path / "pmm.sqlite")
    try:
        seen: list[str] = []
        conn.set_trace_callback(seen.append)
        undo_blockers(conn, 1)
        conn.set_trace_callback(None)
        sql = next(q for q in seen if "FROM batches b JOIN move_ops n" in q)
        plan = " / ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert "SEARCH n USING INDEX idx_move_ops_file" in plan, plan
        plan = " / ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN SELECT 1 FROM placed WHERE path=?", ("x",)))
        assert "idx_placed_path" in plan, plan
    finally:
        conn.close()


# The upgrade itself, with a made-up version above today's (no real step exists yet).

def _next_version_with(monkeypatch, run, fk_off=False) -> str:
    nxt = str(int(SCHEMA_VERSION) + 1)
    monkeypatch.setattr(db, "SCHEMA_VERSION", nxt)
    monkeypatch.setattr(db, "_STEPS", (Step(SCHEMA_VERSION, run, fk_off),))
    return nxt


def _version(path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    finally:
        conn.close()


def test_open_db_runs_a_step_after_a_backup(tmp_path, monkeypatch):
    path = tmp_path / "pmm.sqlite"
    open_db(path).close()
    nxt = _next_version_with(monkeypatch, lambda conn: conn.execute("CREATE TABLE added (a INTEGER)"))
    conn = open_db(path)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == nxt
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='added'").fetchone()
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()
    backups = list((tmp_path / "backups").iterdir())
    assert [b.name.endswith(f"before-migrate-{SCHEMA_VERSION}.sqlite") for b in backups] == [True]
    assert _version(backups[0]) == SCHEMA_VERSION


def test_a_failing_step_leaves_the_database_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "pmm.sqlite"
    open_db(path).close()

    def fails(conn):
        conn.execute("CREATE TABLE added (a INTEGER)")
        raise RuntimeError("step failed")

    _next_version_with(monkeypatch, fails, fk_off=True)
    with pytest.raises(RuntimeError, match="step failed"):
        open_db(path)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='added'").fetchone() is None
    finally:
        conn.close()


def test_a_missing_step_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "pmm.sqlite"
    open_db(path).close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", str(int(SCHEMA_VERSION) + 1))
    with pytest.raises(SchemaMismatch, match="上げる手順がありません"):
        open_db(path)
    assert _version(path) == SCHEMA_VERSION


def test_menu_says_the_next_command_upgrades(tmp_path, monkeypatch):
    class Settings:
        data_dir = tmp_path

    open_db(tmp_path / "pmm.sqlite").close()
    nxt = _next_version_with(monkeypatch, lambda conn: None)
    st = read_state(Settings())
    assert st.problem and f"版 {nxt} に上がります" in st.problem
    assert _version(tmp_path / "pmm.sqlite") == SCHEMA_VERSION  # the menu only reads
