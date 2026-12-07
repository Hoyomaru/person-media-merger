"""Migration 7 -> 8 on a database made by the released version 7 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from pmm.db import SCHEMA_VERSION, open_db

V7 = Path(__file__).parent / "fixtures" / "schema_v7.sql"


def make_v7(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V7.read_text(encoding="utf-8"))
    c.execute("INSERT INTO feature_shards(id, kind, path, dim, committed_rows) VALUES (1, 'dino', 'dino/0.bin', 384, 7)")
    c.execute("INSERT INTO feature_shards(id, kind, path, dim, committed_rows) VALUES (2, 'face', 'face/0.bin', 512, 3)")
    c.execute("INSERT INTO batches(id, kind, state) VALUES (1, 'person_move', 'done')")
    for pid in (1, 2):
        c.execute("INSERT INTO persons(id, number, created_at) VALUES (?, ?, 'x')", (pid, pid))
    c.execute("INSERT INTO placed(person_id, path, batch_id) VALUES (1, 'p', 1)")
    c.commit()
    c.close()


def test_real_v7_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v7(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    rows = [tuple(r) for r in conn.execute("SELECT id, kind, dim, committed_rows FROM feature_shards ORDER BY id")]
    assert rows == [(1, "dino", 384, 7), (2, "face", 512, 3)]
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name_tags FROM persons")}
    assert names == {1: "[]", 2: None}
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    for t in ("tag_runs", "tag_scene_feats", "tag_look_feats", "unit_tags", "tag_hidden"):
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name=?", (t,)).fetchone()[0] == 1
    conn.close()


def test_feature_shards_accepts_siglip(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    conn.execute("INSERT INTO feature_shards(kind, path, dim, committed_rows) VALUES ('siglip', 'p', 768, 0)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO feature_shards(kind, path, dim, committed_rows) VALUES ('other', 'p', 1, 0)")
    conn.close()


def test_migrated_db_accepts_siglip_and_tag_rows(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v7(p)
    conn = open_db(p)
    conn.execute("INSERT INTO feature_shards(kind, path, dim, committed_rows) VALUES ('siglip', 'p', 768, 0)")
    conn.execute("INSERT INTO unit_tags(person_id, tag_id, kind, value, in_name, name) VALUES (1, 'hair_black', 'look', 0.5, 1, 'x')")
    conn.close()
