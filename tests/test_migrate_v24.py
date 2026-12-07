"""Schema 23 -> 24: the skipped leftovers of a move (spec 2026-12-06-pre-leftovers), the same in a migrated
database and a new one; nothing else changes."""
from __future__ import annotations

from pmm.db import SCHEMA_VERSION, open_db


def _cols(conn) -> list[str]:
    return [r[1] for r in conn.execute("PRAGMA table_info(leftover_skips)")]


def test_23_gets_the_leftover_skips_and_keeps_its_rows(tmp_path):
    path = tmp_path / "pmm.sqlite"
    conn = open_db(path)
    new = _cols(conn)
    assert new == ["root", "rel", "mark", "skipped_at"]
    conn.execute("DROP TABLE leftover_skips")
    conn.execute("INSERT INTO bp_skips(root, rel, person_root, person_dir, mark, skipped_at)"
                 " VALUES ('Pre', 'a', 'person', 'P', 'm', 't')")
    conn.execute("UPDATE meta SET value='23' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn = open_db(path)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION == "24"
    assert _cols(conn) == new
    assert conn.execute("SELECT COUNT(*) FROM bp_skips").fetchone()[0] == 1
    conn.close()
