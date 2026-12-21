"""schema/pmm.sql (M1 plan 1.1): the Python side makes the tables and indexes of tests/golden/schema_objects.json.
pmm-db's tests/schema.rs compares the Rust side with the same file, so both make the same database."""

import json
import sqlite3

import pytest

from conftest import REPO
from pmm_worker import db

GOLDEN = REPO / "tests" / "golden" / "schema_objects.json"


def test_python_makes_the_golden_tables_and_indexes(tmp_path):
    conn = db.create_db(tmp_path / "pmm.sqlite")
    got = db.schema_objects(conn)
    assert got == json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert len(got["tables"]) == 18  # design doc 2.2, person_reps (version 2), face_vecs and frame_vecs (version 3)


def test_new_db_has_the_version_and_passes_checks(tmp_path):
    conn = db.create_db(tmp_path / "pmm.sqlite")
    assert db.read_schema_version(conn) == db.SCHEMA_VERSION == "4"
    assert conn.execute("SELECT value FROM meta WHERE key = 'face_model'").fetchone() == ("face_kprpe",)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_create_db_never_touches_an_existing_file(tmp_path):
    path = tmp_path / "pmm.sqlite"
    path.write_bytes(b"not mine")
    with pytest.raises(FileExistsError):
        db.create_db(path)
    assert path.read_bytes() == b"not mine"


def test_foreign_keys_are_enforced(tmp_path):
    conn = db.create_db(tmp_path / "pmm.sqlite")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO frames (file_id, idx) VALUES (999, 0)")
