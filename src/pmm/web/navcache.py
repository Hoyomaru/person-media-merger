"""The sidebar's counts, remembered per database file together with meta.nav_version.

Counting takes a while on a large database (lanes, unmoved groups, open people proposals), and every page shows
the counts. The triggers in schema.sql bump nav_version whenever a counted table changes, from any process, so
counts remembered at the current version are still right and need no recount.

The scene check's count (the destinations /pre/scene asks about) depends on the lumps and the owner's answers,
which no trigger counts: it is remembered apart, with a signature of those tables read before counting."""
from __future__ import annotations

import copy
import sqlite3
import threading

from pmm.db import nav_version
from pmm.move.planner import unmoved_retreats
from pmm.web.lanes import lane_counts
from pmm.web.people_lanes import counts_of, latest_run, open_all

KINDS = ("exact", "visual", "video", "partial", "framegrab")

_lock = threading.Lock()
_remembered: dict[str, tuple[int, dict]] = {}  # database file -> (nav_version, counts)
_scene: dict[str, tuple[tuple, int]] = {}  # database file -> (scene signature, questions)

_ANSWERS = ("pre_person_links", "pre_main_links", "pre_links")


def _key(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or f"memory:{id(conn)}"
    return f"memory:{id(conn)}"


def people_of(rows: list) -> dict[str, int]:
    return {lane: sum(c.values()) for lane, c in counts_of(rows).items()}


def compute(conn: sqlite3.Connection) -> dict:
    """Count now, remember the counts for the version read before counting, and return them. A write while
    counting bumps the version past the remembered one, so the next page counts again."""
    version = nav_version(conn)
    open_by_kind = {k: 0 for k in KINDS}
    for r in conn.execute("SELECT kind, COUNT(*) AS n FROM dup_groups WHERE status='open' GROUP BY kind"):
        open_by_kind[r["kind"]] = r["n"]
    detail = unmoved_retreats(conn)  # decided but not moved yet
    counts = {
        "open": open_by_kind, "open_total": sum(open_by_kind.values()), "unmoved": detail["groups"],
        "unmoved_detail": detail, "lanes": lane_counts(conn),
        "people": people_of(open_all(conn)) if latest_run(conn) else None, "pending": False,
    }
    with _lock:
        _remembered[_key(conn)] = (version, counts)
    return copy.deepcopy(counts)


def cached(conn: sqlite3.Connection) -> dict | None:
    """The remembered counts if they are of the current version; never counts."""
    key = _key(conn)
    with _lock:
        hit = _remembered.get(key)
    if hit is None or hit[0] != nav_version(conn):
        return None
    return copy.deepcopy(hit[1])


def scene_signature(conn: sqlite3.Connection) -> tuple:
    """What the scene questions are worked out from, cheaply: the counted tables (people, files), every write of
    the lumps (meta.lumps_version), pmm pre's runs (scene pairs, marks), and the owner's answers."""
    parts = ["(SELECT value FROM meta WHERE key='nav_version')", "(SELECT value FROM meta WHERE key='lumps_version')",
             "(SELECT MAX(id) FROM pre_runs)", "(SELECT COUNT(*) FROM scene_pairs)"]
    for t in _ANSWERS:
        parts += [f"(SELECT COUNT(*) FROM {t})", f"(SELECT MAX(rowid) FROM {t})", f"(SELECT MAX(decided_at) FROM {t})"]
    return tuple(conn.execute("SELECT " + ", ".join(parts)).fetchone())


def scene_cached(conn: sqlite3.Connection) -> int | None:
    """The remembered number of scene questions if nothing they depend on changed since; never counts."""
    key = _key(conn)
    with _lock:
        hit = _scene.get(key)
    if hit is None or hit[0] != scene_signature(conn):
        return None
    return hit[1]


def scene_questions_counted(conn: sqlite3.Connection, settings) -> list[dict]:
    """scene_questions, remembering how many there are."""
    from pmm.lumps.scene import scene_questions

    sig = scene_signature(conn)
    qs = scene_questions(conn, settings)
    with _lock:
        _scene[_key(conn)] = (sig, len(qs))
    return qs
