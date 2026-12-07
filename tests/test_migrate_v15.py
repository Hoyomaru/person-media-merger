"""Migration 14 -> 15 on a database made by the released version 14 schema (frozen in tests/fixtures)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from pmm.config import CleanupSettings, load_settings
from pmm.db import SCHEMA_VERSION, open_db

V14 = Path(__file__).parent / "fixtures" / "schema_v14.sql"


def make_v14(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(V14.read_text(encoding="utf-8"))
    c.execute("INSERT INTO files(id, root, rel_path, kind, present) VALUES (1, 'Pre', 'X\\a.jpg', 'image', 1)")
    c.commit()
    c.close()


def test_v14_database_migrates_to_v15(tmp_path):
    p = tmp_path / "pmm.sqlite"
    make_v14(p)
    conn = open_db(p)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    conn.execute("INSERT INTO cleaned_dirs(run, root, path) VALUES ('t', 'Pre', 'C:\\x')")
    row = conn.execute("SELECT removed_files, restored_at FROM cleaned_dirs").fetchone()
    assert tuple(row) == ("[]", None)
    assert conn.execute("SELECT rel_path FROM files").fetchone()[0] == "X\\a.jpg"
    conn.close()


def test_cleanup_settings():
    assert CleanupSettings().junk_names == ("Thumbs.db", "desktop.ini", ".DS_Store")
    for bad in ("a\\b", "a/b", ".."):
        with pytest.raises(ValueError):
            CleanupSettings(junk_names=(bad,))


def test_cleanup_settings_load(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'data_dir = "{(tmp_path / "d").as_posix()}"\n[[roots]]\nname = "r"\npath = "{root.as_posix()}"\n'
                   'kind = "unsorted"\n[cleanup]\njunk_names = ["a.db"]\n', encoding="utf-8")
    assert load_settings(cfg).cleanup.junk_names == ("a.db",)
