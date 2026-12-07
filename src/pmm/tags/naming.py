"""Name tags (spec 6.2): the look tags put into a person's folder name. persons.name_tags is NULL while not decided
(the name is made from the live tags), else a JSON list of {"id", "name"} - the display name is stored with the id,
so vocabulary edits never change a decided name. Nothing here commits: the callers do."""
from __future__ import annotations

import json
import sqlite3

from pmm.structure.names import person_folder_name


def live_name_tags(conn: sqlite3.Connection, person_id: int, n: int) -> list[dict]:
    """The person's look tags that may go into a name, highest value first, at most n."""
    if n <= 0:
        return []
    return [{"id": r[0], "name": r[1]} for r in conn.execute(
        "SELECT tag_id, name FROM unit_tags WHERE person_id=? AND kind='look' AND in_name=1"
        " ORDER BY value DESC, tag_id LIMIT ?", (person_id, n))]


def _placed(conn: sqlite3.Connection, person_id: int) -> bool:
    """The person (or someone merged into them) already has a folder in the new structure."""
    return conn.execute("SELECT 1 FROM placed WHERE person_id IN (SELECT id FROM persons WHERE id=? OR merged_into=?)"
                        " LIMIT 1", (person_id, person_id)).fetchone() is not None


def name_tags_of(conn: sqlite3.Connection, person_id: int, n: int) -> list[dict]:
    """The decided name tags, or the live ones while not decided. A person already placed whose tags are not
    decided has none: a NAS folder name never gains tags without an owner action (align)."""
    got = conn.execute("SELECT name_tags FROM persons WHERE id=?", (person_id,)).fetchone()
    if got is None or got[0] is None:
        return [] if _placed(conn, person_id) else live_name_tags(conn, person_id, n)
    return list(json.loads(got[0]))


def folder_name(conn: sqlite3.Connection, p: sqlite3.Row, n: int) -> str:
    return person_folder_name(p["number"], p["memo"], [t["name"] for t in name_tags_of(conn, p["id"], n)])


def name_tags_many(conn: sqlite3.Connection, ids, n: int) -> dict[int, list[dict]]:
    """name_tags_of for many people in a few queries (the structure page sorts every person by name)."""
    from pmm.db import rows_in

    ids = list(dict.fromkeys(ids))
    out: dict[int, list[dict]] = {}
    undecided = []
    for pid, tags in rows_in(conn, "SELECT id, name_tags FROM persons WHERE id IN ({marks})", ids):
        if tags is None:
            undecided.append(pid)
        else:
            out[pid] = list(json.loads(tags))
    if not undecided:
        return out
    placed = {r[0] for r in conn.execute("SELECT DISTINCT person_id FROM placed WHERE person_id IS NOT NULL")}
    # a person counts as placed when they or someone merged into them has a folder (as _placed)
    merged = rows_in(conn, "SELECT id, merged_into FROM persons WHERE merged_into IN ({marks})", undecided)
    placed |= {into for pid, into in merged if pid in placed}
    live: dict[int, list[dict]] = {}
    if n > 0:
        for pid, tag, name in rows_in(conn, "SELECT person_id, tag_id, name FROM unit_tags WHERE kind='look'"
                                            " AND in_name=1 AND person_id IN ({marks}) ORDER BY person_id, value DESC, tag_id",
                                      [p for p in undecided if p not in placed]):
            got = live.setdefault(pid, [])
            if len(got) < n:
                got.append({"id": tag, "name": name})
    for pid in undecided:
        out[pid] = [] if pid in placed else live.get(pid, [])
    return out


def folder_names(conn: sqlite3.Connection, persons, n: int) -> dict[int, str]:
    """folder_name for many people (rows with id, number, memo), read together."""
    persons = list(persons)
    tags = name_tags_many(conn, [p["id"] for p in persons], n)
    return {p["id"]: person_folder_name(p["number"], p["memo"], [t["name"] for t in tags.get(p["id"], [])])
            for p in persons}


def has_tag_run(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM tag_runs LIMIT 1").fetchone() is not None


def _write(conn: sqlite3.Connection, person_id: int, tags: list[dict]) -> None:
    conn.execute("UPDATE persons SET name_tags=? WHERE id=?",
                 (json.dumps([{"id": t["id"], "name": t["name"]} for t in tags], ensure_ascii=False), person_id))


def freeze(conn: sqlite3.Connection, person_ids: list[int], n: int) -> int:
    """Decide the name tags of the not-yet-decided people (not one-file people): the live tags, but none ('[]') for
    a person already placed, whose folder keeps its name. Live tags are written only after the first tag run;
    the '[]' of a placed person is written with or without one. Returns how many were written."""
    ran = has_tag_run(conn)
    wrote = 0
    for pid in person_ids:
        got = conn.execute("SELECT name_tags, single FROM persons WHERE id=?", (pid,)).fetchone()
        if got is None or got[0] is not None or got[1]:
            continue
        if _placed(conn, pid):
            _write(conn, pid, [])
        elif ran:
            _write(conn, pid, live_name_tags(conn, pid, n))
        else:
            continue
        wrote += 1
    return wrote


def align(conn: sqlite3.Connection, person_ids: list[int], n: int) -> None:
    """Set the name tags to the live tags (decided or not)."""
    for pid in person_ids:
        _write(conn, pid, live_name_tags(conn, pid, n))


def drop(conn: sqlite3.Connection, person_id: int, tag_id: str, n: int) -> None:
    """Take one tag out of the person's name tags (and so decide them)."""
    _write(conn, person_id, [t for t in name_tags_of(conn, person_id, n) if t["id"] != tag_id])
