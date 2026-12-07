"""Schema 18 -> 19: indexes only, the same in a migrated database and a new one."""
from __future__ import annotations

from pmm.db import SCHEMA_VERSION, _INDEXES_19, open_db


def _indexes(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'")}


def test_new_database_has_the_indexes(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    assert set(_INDEXES_19) <= _indexes(conn)
    conn.close()


def test_18_gets_the_indexes_and_keeps_its_rows(tmp_path):
    path = tmp_path / "pmm.sqlite"
    conn = open_db(path)
    for name in _INDEXES_19:
        conn.execute(f"DROP INDEX {name}")
    conn.execute("INSERT INTO files(root, rel_path, kind) VALUES ('r', 'a.jpg', 'image')")
    conn.execute("UPDATE meta SET value='18' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn = open_db(path)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert set(_INDEXES_19) <= _indexes(conn)
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    assert list((tmp_path / "backups").glob("*before-migrate-18*"))  # the copy taken before migrating
    conn.close()


def test_the_loops_use_them(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")

    def plan(sql: str) -> str:
        return " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, (1,)))

    assert "idx_person_files_person" in plan("SELECT file_id FROM person_files WHERE person_id=?")
    assert "idx_person_folders_person" in plan("SELECT root, rel_dir FROM person_folders WHERE person_id=?")
    assert "idx_fgm_group" in plan("SELECT video_id FROM framegrab_matches WHERE group_id=?")
    assert "idx_persons_merged" in plan("SELECT id FROM persons WHERE merged_into=?")
    conn.close()
