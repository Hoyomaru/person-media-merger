"""Migration 11 -> 12 on a database made by the released version 11 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V11 = Path(__file__).parent / "fixtures" / "schema_v11.sql"


def make_v11(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V11.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'person', 'A\\1.jpg', 'image', 1)")
    lid = c.execute("INSERT INTO lumps(kind, root, rel_dir, dest, person_root, person_dir, why)"
                    " VALUES ('folder', 'person', 'A', 'person', 'person', 'A', 'folder')").lastrowid
    c.execute("INSERT INTO lump_files(file_id, lump_id) VALUES (1, ?)", (lid,))
    c.execute("INSERT INTO lump_unknown(root, rel_dir, decided_at) VALUES ('person', 'A', 'x')")
    c.commit()
    c.close()


def test_real_v11_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v11(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM lump_unknown").fetchone()[0] == 1  # the owner's decision stays
    assert conn.execute("SELECT COUNT(*) FROM lumps").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM lump_files").fetchone()[0] == 0
    lid = conn.execute("INSERT INTO lumps(kind, root, rel_dir, dest, why) VALUES ('pre','Pre','x','undecided','pre')").lastrowid
    conn.execute("INSERT INTO lump_files(file_id, lump_id) VALUES (1, ?)", (lid,))
    for why in ("pre_open", "pre_combo", "pre_pending", "pre_faceless"):
        conn.execute("INSERT INTO lumps(kind, root, rel_dir, file_id, dest, why) VALUES ('file','Pre','x',1,'undecided',?)", (why,))
    conn.execute("INSERT INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (1, 1, 'same', 'x')")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
    assert {"pre_runs", "pre_candidates", "pre_candidate_files", "pre_file_marks", "pre_links",
            "pre_folder_checks", "idx_lumps_place", "idx_lump_files_lump"} <= names
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
