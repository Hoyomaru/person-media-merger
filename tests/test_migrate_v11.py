"""Migration 10 -> 11 on a database made by the released version 10 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V10 = Path(__file__).parent / "fixtures" / "schema_v10.sql"


def make_v10(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V10.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'person', 'A\\1.jpg', 'image', 1)")
    lid = c.execute("INSERT INTO lumps(kind, root, rel_dir, dest, person_root, person_dir, why)"
                    " VALUES ('folder', 'person', 'A', 'person', 'person', 'A', 'folder')").lastrowid
    c.execute("INSERT INTO lump_files(file_id, lump_id) VALUES (1, ?)", (lid,))
    c.commit()
    c.close()


def test_real_v10_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v10(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM lumps").fetchone()[0] == 0  # worked out again on next use
    assert conn.execute("SELECT COUNT(*) FROM lump_files").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    conn.execute("INSERT INTO lumps(kind, root, rel_dir, dest, why) VALUES ('folder','person','A','unknown','unknown')")
    conn.execute("INSERT INTO lump_unknown(root, rel_dir, decided_at) VALUES ('person','A','x')")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
    assert {"lumps", "lump_files", "lump_unknown", "idx_lumps_place", "idx_lumps_person", "idx_lump_files_lump"} <= names
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
