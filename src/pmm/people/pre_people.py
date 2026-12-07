"""The owner's stage 3 answers: which person a Pre person is (spec 2026-11-21-lumps-design 5.1, 5.5).

An answer is kept by file (and its fingerprint), never by a lump's or a candidate's number, and points at the
person by one of its folders, plus its number when it has one, so rebuilding the people or the lumps never loses
it. A Pre person the owner calls new is pointed at by a key of its own made from the answering file (new_key).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable

from pmm.db import rows_in
from pmm.people.decisions import Persons
from pmm.people.source import FolderKey

COLS = ("file_id", "file_fp", "verdict", "person_root", "person_dir", "person_id", "decided_at")
VERDICTS = ("same", "different", "new", "unknown")
_NEW = "pre:"
# the person key of an "unknown" answer written in bulk by "send the rest" (stage 4); the owner's own "unknown"
# answers use ('', '')
REST_KEY = ("", "rest")


def new_key(file_id: int) -> FolderKey:
    """The key of the new person the owner made from the Pre person of this file."""
    return "", f"{_NEW}{int(file_id)}"


def is_new_key(key: FolderKey) -> bool:
    return key[0] == "" and key[1].startswith(_NEW)


def _new_file(key: FolderKey) -> int:
    return int(key[1][len(_NEW):])


def _row(r) -> dict:
    return {k: r[i] for i, k in enumerate(COLS)}


def _get(conn: sqlite3.Connection, file_id: int, key: FolderKey) -> dict | None:
    r = conn.execute(f"SELECT {', '.join(COLS)} FROM pre_person_links WHERE file_id=? AND person_root=?"
                     " AND person_dir=?", (file_id, key[0], key[1])).fetchone()
    return _row(r) if r else None


def _put(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(f"INSERT OR REPLACE INTO pre_person_links({', '.join(COLS)}) VALUES (?,?,?,?,?,?,?)",
                 tuple(row[k] for k in COLS))


def _number_of(conn: sqlite3.Connection, key: FolderKey, persons: Persons | None = None) -> int | None:
    """The fixed person (merges followed) that owns any folder of the 1b person of `key`. `persons`: the 1b
    people, when the caller has them already."""
    from pmm.structure.persons import resolve

    persons = persons if persons is not None else Persons.load(conn)
    folders = set(persons.folders_of(persons.person_of(key)))
    for pid, root, rel in conn.execute("SELECT person_id, root, rel_dir FROM person_folders ORDER BY person_id"):
        if (root, rel) in folders:
            return resolve(conn, pid)
    return None


def record_match(conn: sqlite3.Connection, file_id: int, verdict: str, person: FolderKey | None, now: str,
                 persons: Persons | None = None) -> dict:
    """Write one answer about the Pre person of `file_id` (an answer for the same file and person is replaced).
    `person`: a person's folder or a new_key; for "new" it is new_key(file_id), for "unknown" ('', '').
    `persons`: the 1b people, when the caller has them already (a bulk answer loads them once).
    Returns {"rows": written, "replaced": the rows they replaced}, for undo."""
    return record_matches(conn, [(file_id, verdict)], person, now, persons)


def _write_match(conn: sqlite3.Connection, file_id: int, verdict: str, person: FolderKey | None, now: str,
                 persons: Persons | None, done: dict) -> None:
    """Write one answer (no commit), adding it and the row it replaced to `done`."""
    if verdict not in VERDICTS:
        raise ValueError(f"unknown verdict {verdict!r}")
    if verdict == "new":
        person = new_key(file_id)
    elif verdict == "unknown":
        person = ("", "")
    elif person is None or person == ("", ""):
        raise ValueError(f"a {verdict!r} answer needs a person")
    person = (str(person[0]), str(person[1]))
    pid = None if is_new_key(person) or verdict in ("new", "unknown") else _number_of(conn, person, persons)
    fp = conn.execute("SELECT fp FROM files WHERE id=?", (file_id,)).fetchone()
    row = {"file_id": int(file_id), "file_fp": fp[0] if fp else None, "verdict": verdict, "person_root": person[0],
           "person_dir": person[1], "person_id": pid, "decided_at": now}
    old = _get(conn, int(file_id), person)
    _put(conn, row)
    done["rows"].append(row)
    if old is not None:
        done["replaced"].append(old)


def record_matches(conn: sqlite3.Connection, answers: list[tuple[int, str]], person: FolderKey | None, now: str,
                   persons: Persons | None = None) -> dict:
    """Write several answers (file, verdict) about one person in one transaction: all of them or, on any error,
    none. Returns {"rows", "replaced"} as record_match does."""
    done: dict = {"rows": [], "replaced": []}
    try:
        for file_id, verdict in answers:
            _write_match(conn, int(file_id), verdict, person, now, persons, done)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return done


def undo_match(conn: sqlite3.Connection, rows: list[dict], replaced: list[dict]) -> list[int]:
    """Take back answers written by record_match and put back the ones they replaced. A row changed since
    (another answer for the same file and person) is left as it is: its file id is returned, and its earlier row
    is not put back."""
    skipped: list[int] = []
    kept: set[tuple[int, str, str]] = set()
    try:
        for row in rows:
            key = (int(row["file_id"]), str(row["person_root"]), str(row["person_dir"]))
            now = _get(conn, key[0], key[1:])
            if now is not None and (now["verdict"], now["decided_at"]) != (row["verdict"], row["decided_at"]):
                skipped.append(key[0])
                kept.add(key)
                continue
            conn.execute("DELETE FROM pre_person_links WHERE file_id=? AND person_root=? AND person_dir=?", key)
        for row in replaced:
            key = (int(row["file_id"]), str(row["person_root"]), str(row["person_dir"]))
            if key in kept or row["verdict"] not in VERDICTS:
                continue
            _put(conn, {**{k: row.get(k) for k in COLS}, "file_id": key[0], "person_root": key[1],
                        "person_dir": key[2], "decided_at": str(row["decided_at"])})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return skipped


def _pre_ids(conn: sqlite3.Connection, settings, file_ids: list[int]) -> set[int]:
    """These files that are in a Pre root or the unknown-person place (worked out like Pre, spec 5.5)."""
    from pmm.lumps.places import in_unknown_place, unknown_place

    roots = {r.name for r in settings.roots if r.kind == "unsorted"}
    place = unknown_place(settings)
    return {fid for fid, root, rel in rows_in(conn, "SELECT id, root, rel_path FROM files WHERE id IN ({marks})", file_ids)
            if root in roots or (place is not None and in_unknown_place(settings, root, rel, place))}


def destinations(conn: sqlite3.Connection, settings, heads: dict[int, int],
                 persons: Persons | None = None) -> dict[int, dict]:
    """Where each Pre person the owner answered for goes. `heads`: member -> head (link_heads). Keyed by the head,
    or by the file itself for a Pre file that is no member of a Pre person. Value: {"dest": "person" | "unknown",
    "key": the person's 1b key (or a new_key) or None, "file_id": the file whose answer it is}. The latest "same",
    "new" or "unknown" of any member decides ("different" only rules a person out); an "unknown" written by
    "send the rest" (REST_KEY) only when no member has an answer of the owner's own. `persons`: the 1b people,
    when the caller has them already."""

    rows = conn.execute("SELECT file_id, verdict, person_root, person_dir, person_id FROM pre_person_links"
                        " WHERE verdict != 'different' ORDER BY decided_at, rowid").fetchall()
    if not rows:
        return {}
    lone = _pre_ids(conn, settings, sorted({r[0] for r in rows if r[0] not in heads}))
    # the latest answer of any member; an "unknown" written by "send the rest" (REST_KEY) counts only when no
    # member has another answer: a file sent in bulk that later joins a Pre person the owner identified does not
    # undo that identification, while the owner's own answers stay latest-wins
    latest: dict[int, tuple] = {}
    bulk: dict[int, tuple] = {}
    for r in rows:
        group = heads.get(r[0]) if r[0] in heads else r[0] if r[0] in lone else None
        if group is not None:
            (bulk if (r[2], r[3]) == REST_KEY else latest)[group] = r
    for group, r in bulk.items():
        latest.setdefault(group, r)
    current = key_resolver(conn, persons)
    raw: dict[int, dict] = {}
    for group, (fid, verdict, proot, pdir, pid) in latest.items():
        if verdict == "unknown":
            raw[group] = {"dest": "unknown", "key": None, "file_id": fid}
            continue
        raw[group] = {"dest": "person", "key": current((proot, pdir), pid), "file_id": fid}
    return {group: {**d, "key": follow_new(d["key"], raw, heads)} for group, d in raw.items()}


def key_resolver(conn: sqlite3.Connection, persons: Persons | None = None) -> Callable[[FolderKey, int | None], FolderKey]:
    """A function giving the current 1b person's key of a person an answer points at by a folder key and its
    fixed person's number (or None): the number first (merges followed, any of its folders), else the folder.
    A new_key is given back as it is."""
    from pmm.structure.persons import resolve

    if persons is None:
        persons = Persons.load(conn)
    first_folder: dict[int, FolderKey] = {}
    for pid, root, rel in conn.execute("SELECT person_id, root, rel_dir FROM person_folders ORDER BY root, rel_dir"):
        first_folder.setdefault(pid, (root, rel))

    def current(key: FolderKey, pid: int | None) -> FolderKey:
        key = (str(key[0]), str(key[1]))
        if is_new_key(key):
            return key
        folder = first_folder.get(resolve(conn, pid)) if pid is not None else None
        return persons.person_of(folder or key)
    return current


def follow_new(key: FolderKey | None, dest: dict[int, dict], heads: dict[int, int]) -> FolderKey | None:
    """A new person's key followed one step: to where the Pre person it was made from goes (`dest`, keyed as
    destinations keys it), when that is a person."""
    if key is None or not is_new_key(key):
        return key
    f = _new_file(key)
    there = dest.get(heads.get(f, f))
    return there["key"] if there is not None and there["key"] is not None else key


def number_of(conn: sqlite3.Connection, key: FolderKey) -> int | None:
    """The fixed person's number an answer about `key` keeps (None for a new_key or a person not fixed)."""
    return None if is_new_key(key) else _number_of(conn, key)
