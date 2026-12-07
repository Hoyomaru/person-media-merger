"""Migration 6 -> 7 on a database made by the released version 6 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V6 = Path(__file__).parent / "fixtures" / "schema_v6.sql"


def make_v6(path: Path, n: int = 299) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V6.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind) VALUES (1, 'r', 'a.jpg', 'image')")
    for b in range(1, n + 1):
        c.execute("INSERT INTO batches(id, kind, state) VALUES (?, 'dup_retreat', 'done')", (b,))
        c.execute("INSERT INTO move_ops(batch_id, seq, file_id, state) VALUES (?, 1, 1, 'done')", (b,))
        c.execute("INSERT INTO created_dirs(batch_id, path, depth) VALUES (?, ?, 3)", (b, f"x\\{b}"))
    c.commit()
    c.close()


def test_real_v6_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v6(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 299
    assert conn.execute("SELECT COUNT(*) FROM move_ops").fetchone()[0] == 299
    assert conn.execute("SELECT COUNT(*) FROM created_dirs").fetchone()[0] == 299
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    refs = {r[2] for t in ("move_ops", "created_dirs", "dir_ops", "placed")
            for r in conn.execute(f"PRAGMA foreign_key_list({t})")}
    assert "batches_v7" not in refs and "batches" in refs
    conn.execute("INSERT INTO batches(kind, state) VALUES ('person_move', 'planned')")
    conn.close()


def test_migrated_v6_has_analyzed_at_and_single_reason(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v6(p, n=1)
    conn = open_db(p)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    assert "analyzed_at" in cols
    conn.execute("INSERT INTO persons(id, number, created_at) VALUES (1, 1, 'x')")
    conn.execute("INSERT INTO person_files(file_id, person_id, reason) VALUES (1, 1, 'single')")
    conn.close()
