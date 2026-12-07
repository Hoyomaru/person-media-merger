"""Migration 12 -> 13 on a database made by the released version 12 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.db import SCHEMA_VERSION, open_db

V12 = Path(__file__).parent / "fixtures" / "schema_v12.sql"


def make_v12(path: Path) -> None:
    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(V12.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'person', 'A\1.jpg', 'image', 1)")
    lid = c.execute("INSERT INTO lumps(kind, root, rel_dir, dest, person_root, person_dir, why)"
                    " VALUES ('folder', 'person', 'A', 'person', 'person', 'A', 'folder')").lastrowid
    c.execute("INSERT INTO lump_files(file_id, lump_id) VALUES (1, ?)", (lid,))
    c.execute("INSERT INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (1, 1, 'same', 'x')")
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (2, 'person', 'B/2.jpg', 'image', 1)")
    c.execute("INSERT INTO persons(id, number, created_at) VALUES (7, 7, 'x')")
    c.execute("INSERT INTO person_files(file_id, reason) VALUES (1, 'folder')")
    # a one-file person whose file left its folder: written by the person move, only carried forward afterwards
    c.execute("INSERT INTO person_files(file_id, person_id, reason) VALUES (2, 7, 'single')")
    c.execute("INSERT INTO lump_unknown(root, rel_dir, file_id, decided_at) VALUES ('person', 'A', 0, 'x')")
    c.execute("INSERT INTO main_choices(file_id, persons, decided_at) VALUES (1, '7', 'x')")
    c.commit()
    c.close()


def test_real_v12_database_migrates(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v12(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 1  # the owner's answers stay
    assert conn.execute("SELECT COUNT(*) FROM lumps").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM lump_files").fetchone()[0] == 0
    # person_files keeps every row (its 'single' rows are durable), and the owner's other decisions stay
    assert [tuple(r) for r in conn.execute("SELECT file_id, person_id, reason FROM person_files ORDER BY file_id")] == [
        (1, None, "folder"), (2, 7, "single")]
    assert [tuple(r) for r in conn.execute("SELECT root, rel_dir, file_id FROM lump_unknown")] == [("person", "A", 0)]
    assert [tuple(r) for r in conn.execute("SELECT file_id, persons FROM main_choices")] == [(1, "7")]
    for why in ("dup", "pre_main", "pre_person"):
        conn.execute("INSERT INTO lumps(kind, root, rel_dir, dest, why) VALUES ('file','Pre','x','person',?)", (why,))
    for reason in ("pre", "dup"):
        conn.execute("DELETE FROM person_files")
        conn.execute("INSERT INTO person_files(file_id, person_id, reason) VALUES (1, NULL, ?)", (reason,))
    conn.execute("INSERT INTO pre_person_links(file_id, verdict, person_dir, decided_at) VALUES (1, 'new', 'pre:1', 'x')")
    conn.execute("INSERT INTO pre_main_links(file_id, people, verdict, decided_at) VALUES (1, '[]', 'same', 'x')")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"pre_person_links", "pre_main_links", "pre_match_candidates", "pre_main_candidates",
            "pre_main_candidate_files"} <= names
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
