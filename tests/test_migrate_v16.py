"""Migration 15 -> 16 on a database made by the released version 15 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.config import PreSettings, load_settings
from pmm.db import SCHEMA_VERSION, open_db

V15 = Path(__file__).parent / "fixtures" / "schema_v15.sql"


def make_v15(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(V15.read_text(encoding="utf-8"))
    c.execute("INSERT INTO pre_runs(id, created_at, settings_json) VALUES (1, 't', '{}')")
    c.execute("INSERT INTO pre_candidates(id, run_id, anchor_file_id, approved, n_open) VALUES (7, 1, 3, 0, 2)")
    c.commit()
    c.close()


def test_v15_database_migrates_to_v16(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v15(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pre_candidates)")}
    assert {"question_id", "rep_file_id", "tile_rank"} <= cols
    row = conn.execute("SELECT question_id, rep_file_id, tile_rank, anchor_file_id FROM pre_candidates").fetchone()
    assert tuple(row) == (None, None, None, 3)  # old candidates keep no question
    q = conn.execute("INSERT INTO pre_questions(run_id, anchor_file_id, n_tiles, n_files) VALUES (1, 3, 1, 2)").lastrowid
    conn.execute("UPDATE pre_candidates SET question_id=? WHERE id=7", (q,))
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_pre_candidates_question" in names
    conn.close()


def test_pre_ask_settings():
    p = PreSettings()
    assert (p.ask_join, p.ask_max_tiles) == (0.55, 60)
    assert not hasattr(p, "bulk_group")


def test_old_config_with_bulk_group_still_loads(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'data_dir = "{(tmp_path / "d").as_posix()}"\n[[roots]]\nname = "r"\npath = "{root.as_posix()}"\n'
                   'kind = "unsorted"\n[pre]\nbulk_group = 2.0\nask_join = 0.6\n', encoding="utf-8")
    p = load_settings(cfg).pre
    assert (p.ask_join, p.ask_max_tiles) == (0.6, 60)
