"""Migration 17 -> 18 on a database made by the released version 17 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V17 = Path(__file__).parent / "fixtures" / "schema_v17.sql"


def make_v17(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(V17.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'Pre', 'X\1.jpg', 'image', 1)")
    c.execute("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score) VALUES (1, 0, 'P', 'a', 0.7)")
    c.commit()
    c.close()


def test_v17_database_migrates_to_v18(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v17(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert tuple(conn.execute("SELECT score, q_face_id, ref_face_id FROM lookup_files WHERE file_id=1").fetchone()) == (
        0.7, None, None)
    conn.execute("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score, q_face_id, ref_face_id)"
                 " VALUES (1, 1, 'P', 'b', 0.6, 5, 6)")
    conn.close()
    assert any(b.name.endswith("before-migrate-17.sqlite") for b in (tmp_path / "backups").iterdir())
