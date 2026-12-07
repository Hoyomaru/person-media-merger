"""Migration 9 -> 10 on a database made by the released version 9 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V9 = Path(__file__).parent / "fixtures" / "schema_v9.sql"


def make_v9(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V9.read_text(encoding="utf-8"))
    for fid in (1, 2):
        c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (?, 'person', ?, 'image', 1)",
                  (fid, f"A\\{fid}.jpg"))
    c.execute("INSERT INTO persons(id, number, created_at) VALUES (1, 1, 'x')")
    c.execute("INSERT INTO person_files(file_id, person_id, reason) VALUES (1, 1, 'majority')")
    c.commit()
    c.close()


def test_real_v9_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v9(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert [tuple(r) for r in conn.execute("SELECT file_id, person_id, reason FROM person_files")] == [(1, 1, "majority")]
    conn.execute("INSERT INTO person_files(file_id, person_id, reason) VALUES (2, 1, 'folder')")  # the new reason
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
    assert {"lumps", "lump_files", "idx_lumps_place", "idx_lumps_person", "idx_lump_files_lump"} <= names
    assert "person_files_v10" not in names
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
