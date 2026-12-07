"""Schema 20 -> 21: the by-person skipped folders, the same in a migrated database and a new one."""
from __future__ import annotations

from pmm.db import SCHEMA_VERSION, open_db


def _cols(conn) -> list[str]:
    return [r[1] for r in conn.execute("PRAGMA table_info(bp_skips)")]


def test_20_gets_the_skip_table_and_keeps_its_plan(tmp_path):
    path = tmp_path / "pmm.sqlite"
    conn = open_db(path)
    new = _cols(conn)
    conn.execute("DROP TABLE bp_skips")
    conn.execute("INSERT INTO bp_plans(root, rel, person_root, person_dir, tier, mark, whole, n, added_at)"
                 " VALUES ('Pre', 'a', 'person', 'P', '確実', 'm', 0, 1, 't')")
    conn.execute("UPDATE meta SET value='20' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn = open_db(path)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert _cols(conn) == new and "mark" in new
    assert conn.execute("SELECT COUNT(*) FROM bp_plans").fetchone()[0] == 1
    conn.close()
