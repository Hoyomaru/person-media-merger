"""Schema 21 -> 22: the lookup accuracy tables, the same in a migrated database and a new one."""
from __future__ import annotations

from pmm.db import SCHEMA_VERSION, open_db

TABLES = ("lookup_accuracy_runs", "lookup_accuracy_pairs")


def _cols(conn) -> dict[str, list[str]]:
    return {t: [r[1] for r in conn.execute(f"PRAGMA table_info({t})")] for t in TABLES}


def test_21_gets_the_accuracy_tables_and_keeps_its_skips(tmp_path):
    path = tmp_path / "pmm.sqlite"
    conn = open_db(path)
    new = _cols(conn)
    for t in TABLES:
        conn.execute(f"DROP TABLE {t}")
    conn.execute("INSERT INTO bp_skips(root, rel, person_root, person_dir, mark, skipped_at)"
                 " VALUES ('Pre', 'a', 'person', 'P', 'm', 't')")
    conn.execute("UPDATE meta SET value='21' WHERE key='schema_version'")
    conn.commit()
    conn.close()

    conn = open_db(path)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    assert _cols(conn) == new and "n_people" in new["lookup_accuracy_runs"] and "a_files" in new["lookup_accuracy_pairs"]
    assert conn.execute("SELECT COUNT(*) FROM bp_skips").fetchone()[0] == 1
    conn.close()
