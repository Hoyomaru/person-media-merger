"""Schema 19 -> 20: the by-person plan table, the same in a migrated database and a new one."""
from __future__ import annotations

from pmm.db import SCHEMA_VERSION, open_db


def _cols(conn) -> list[str]:
    return [r[1] for r in conn.execute("PRAGMA table_info(bp_plans)")]


def test_19_gets_the_plan_table_and_keeps_its_rows(tmp_path):
    path = tmp_path / "pmm.sqlite"
    conn = open_db(path)
    new = _cols(conn)
    conn.execute("DROP TABLE bp_plans")
    conn.execute("INSERT INTO files(root, rel_path, kind) VALUES ('r', 'a.jpg', 'image')")
    conn.execute("UPDATE meta SET value='19' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn = open_db(path)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert _cols(conn) == new and "whole" in new
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    conn.close()
