"""Migration 8 -> 9 on a database made by the released version 8 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, nav_version, open_db
from tests.test_db import NAV_TRIGGERS

V8 = Path(__file__).parent / "fixtures" / "schema_v8.sql"


def make_v8(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V8.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'r', 'a.jpg', 'image', 1)")
    c.execute("INSERT INTO dup_groups(id, kind, status) VALUES (1, 'exact', 'decided')")
    c.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (1, 1, 'retreat')")
    c.commit()
    c.close()


def test_real_v8_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v8(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_nav_%'")}
    assert names == NAV_TRIGGERS
    assert [tuple(r) for r in conn.execute("SELECT id, kind, status FROM dup_groups")] == [(1, "exact", "decided")]
    assert [tuple(r) for r in conn.execute("SELECT group_id, file_id, role FROM dup_members")] == [(1, 1, "retreat")]
    v = nav_version(conn)
    conn.execute("UPDATE dup_groups SET status='open' WHERE id=1")
    assert nav_version(conn) == v + 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
