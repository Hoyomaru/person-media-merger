"""Schema 22 -> 23: indexes for the columns the pages filter by (pre runs, a batch's created folders, the
decisions of one file). Only indexes are added; no row changes."""
from __future__ import annotations

from pmm.db import SCHEMA_VERSION, open_db

INDEXES = {
    "idx_pre_candidates_run": "pre_candidates",
    "idx_pre_main_candidates_run": "pre_main_candidates",
    "idx_created_dirs_batch": "created_dirs",
    "idx_people_decisions_file": "people_decisions",
}


def _indexes(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}


def test_22_gets_the_indexes_and_keeps_its_rows(tmp_path):
    path = tmp_path / "pmm.sqlite"
    conn = open_db(path)
    assert set(INDEXES) <= _indexes(conn)  # a new database has them
    for name in INDEXES:
        conn.execute(f"DROP INDEX {name}")
    conn.execute("INSERT INTO bp_skips(root, rel, person_root, person_dir, mark, skipped_at)"
                 " VALUES ('Pre', 'a', 'person', 'P', 'm', 't')")
    conn.execute("UPDATE meta SET value='22' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn = open_db(path)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert set(INDEXES) <= _indexes(conn)
    assert conn.execute("SELECT COUNT(*) FROM bp_skips").fetchone()[0] == 1
    conn.close()


def test_the_pages_queries_use_them(tmp_path):
    conn = open_db(tmp_path / "pmm.sqlite")
    plans = {
        "pre_candidates": "SELECT 1 FROM pre_candidates WHERE run_id=?",
        "pre_main_candidates": "SELECT 1 FROM pre_main_candidates WHERE run_id=?",
        "created_dirs": "SELECT 1 FROM created_dirs WHERE batch_id=?",
        "people_decisions": "SELECT 1 FROM people_decisions WHERE kind='mix' AND file_id=?",
    }
    for table, q in plans.items():
        detail = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + q, (1,)))
        assert "SCAN" not in detail, (table, detail)
    conn.close()
