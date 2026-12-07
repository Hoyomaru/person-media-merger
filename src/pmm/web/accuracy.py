"""The lookup accuracy as the pages show it (spec 2026-12-03-lookup-accuracy 4.4): rates and the home line."""
from __future__ import annotations

import sqlite3

WARN_DROP = 2.0  # points below the run before: the home line asks to look


def rate(r) -> float | None:
    return 100.0 * r["n_right"] / r["n_files"] if r["n_files"] else None


def latest_accuracy(conn: sqlite3.Connection) -> dict | None:
    """The newest run for the home page: rate (percent), change from the run before (None: no run before), people,
    warn (dropped WARN_DROP points or more). None: never measured."""
    rows = conn.execute("SELECT created_at, n_people, n_files, n_right FROM lookup_accuracy_runs"
                        " ORDER BY id DESC LIMIT 2").fetchall()
    if not rows or rate(rows[0]) is None:
        return None
    now = rate(rows[0])
    before = rate(rows[1]) if len(rows) > 1 else None
    # from the rates as shown (one decimal), so the change always agrees with them
    change = None if before is None else round(float(f"{now:.1f}") - float(f"{before:.1f}"), 1)
    return {"rate": now, "change": change, "n_people": rows[0]["n_people"], "created_at": rows[0]["created_at"],
            "warn": change is not None and change <= -WARN_DROP}
