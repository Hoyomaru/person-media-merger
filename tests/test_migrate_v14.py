"""Migration 13 -> 14 on a database made by the released version 13 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from pmm.db import SCHEMA_VERSION, open_db

V13 = Path(__file__).parent / "fixtures" / "schema_v13.sql"


def make_v13(path: Path) -> list[tuple]:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V13.read_text(encoding="utf-8"))
    for i in (1, 2):
        c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (?, 'Pre', ?, 'image', 1)",
                  (i, f"X\\{i}.jpg"))
    lid = c.execute("INSERT INTO lumps(kind, root, rel_dir, file_id, dest, person_root, person_dir, why, maybe_mixed)"
                    " VALUES ('file', 'Pre', 'X', 1, 'person', 'person', 'A', 'pre_person', 1)").lastrowid
    c.execute("INSERT INTO lumps(kind, root, rel_dir, dest, why) VALUES ('folder', 'person', 'A', 'unknown', 'folder')")
    c.execute("INSERT INTO lump_files(file_id, lump_id) VALUES (1, ?)", (lid,))
    run = c.execute("INSERT INTO pre_runs(created_at, settings_json) VALUES ('x', '{}')").lastrowid
    for rank in (0, 1):
        c.execute("INSERT INTO pre_match_candidates(run_id, head_file_id, rank, person_root, person_dir)"
                  " VALUES (?, 1, ?, 'person', 'A')", (run, rank))
    c.commit()
    rows = [tuple(r) for r in c.execute("SELECT * FROM lumps ORDER BY id")]
    c.close()
    return rows


def test_v13_database_migrates_to_v14(tmp_path):
    p = tmp_path / "pmm.sqlite"
    lumps_before = make_v13(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    run = conn.execute("SELECT id FROM pre_runs").fetchone()[0]
    conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?,?,?,?)", (run, 1, 2, 0.96))
    conn.execute("INSERT INTO lumps(kind, root, rel_dir, file_id, dest, why) VALUES ('file','Pre','X',2,'person','scene')")
    assert lumps_before == [tuple(r) for r in conn.execute("SELECT * FROM lumps WHERE why!='scene' ORDER BY id")]
    assert [tuple(r) for r in conn.execute("SELECT via_scene FROM pre_match_candidates")] == [(0,), (0,)]
    # lump_files still points at the rebuilt lumps, and the indexes are back
    assert conn.execute("SELECT COUNT(*) FROM lump_files").fetchone()[0] == 1
    idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_lumps_place", "idx_lumps_person", "idx_scene_pairs_b"} <= idx
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_scene_pairs_keep_the_smaller_id_first(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v13(p)
    conn = open_db(p)
    run = conn.execute("SELECT id FROM pre_runs").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?, 5, 2, 0.95)", (run,))
    conn.close()


def test_a_broken_foreign_key_stops_the_migration(tmp_path):  # M-5: checked before the commit, as 6 -> 7 does
    p = tmp_path / "pmm.sqlite"
    make_v13(p)
    c = sqlite3.connect(p)  # foreign keys off: a lump_files row pointing at no lump
    c.execute("INSERT INTO lump_files(file_id, lump_id) VALUES (2, 999)")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="14"):
        open_db(p)
    c = sqlite3.connect(p)
    assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "13"
    c.close()
