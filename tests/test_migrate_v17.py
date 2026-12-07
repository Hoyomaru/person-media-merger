"""Migration 16 -> 17 on a database made by the released version 16 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V16 = Path(__file__).parent / "fixtures" / "schema_v16.sql"


def make_v16(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(V16.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'Pre', 'X\1.jpg', 'image', 1)")
    c.commit()
    c.close()


def test_v16_database_migrates_to_v17(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v16(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT count(*) FROM lookup_runs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM lookup_files").fetchone()[0] == 0
    assert conn.execute("SELECT rel_path FROM files WHERE id=1").fetchone()[0] == "X\1.jpg"
    conn.execute("INSERT INTO lookup_runs(created_at, settings_json) VALUES ('t', '{}')")
    conn.execute("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score) VALUES (1, 0, 'P', 'a', 0.7)")
    conn.close()
    assert any(b.name.endswith("before-migrate-16.sqlite") for b in (tmp_path / "backups").iterdir())
