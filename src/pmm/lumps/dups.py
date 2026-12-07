"""Duplicates tie a Pre keep file to a person (spec 2026-11-21-lumps-design 5.3).

When the owner kept the Pre copy of a duplicate and retreated the copy that was in a person root, the Pre copy
belongs with the person the retreated copy was with. Worked out again each time from the decided duplicate
groups, the retreat moves, the owner's 1b answers and the owner's "different" match answers (X in A: not this
person), so nothing here is stored.
"""
from __future__ import annotations

import ntpath
import sqlite3

from pmm.config import Settings
from pmm.db import rows_in
from pmm.people.decisions import Persons, file_verdicts
from pmm.people.source import FolderKey, folder_of

_RETREATS = ("dup_retreat", "framegrab_retreat")


def _chunks(ids, n: int = 900):
    order = sorted(ids)
    for i in range(0, len(order), n):
        yield order[i:i + n]


def _retreats(conn: sqlite3.Connection, groups: set[int] | None = None) -> list[tuple[int, int]]:
    """(group id, file id) of the retreat side of every decided group, or with `groups` of those groups only
    (read by the primary key)."""
    base = ("SELECT m.group_id, m.file_id FROM dup_members m JOIN dup_groups g ON g.id=m.group_id"
            " WHERE g.status='decided' AND m.role='retreat'")
    if groups is None:
        return [(g, f) for g, f in conn.execute(base + " ORDER BY m.group_id, m.file_id")]
    out: list[tuple[int, int]] = []
    for chunk in _chunks(groups):
        out += conn.execute(base + f" AND m.group_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    return sorted((int(g), int(f)) for g, f in out)


def _keeps(conn: sqlite3.Connection, only: set[int] | None = None) -> list[tuple[int, int, str]]:
    """(group id, file id, root) of the present image and video keep side of every decided group, or with `only`
    of these files only (read by the dup_members file index)."""
    base = ("SELECT m.group_id, m.file_id, f.root FROM dup_members m JOIN dup_groups g ON g.id=m.group_id"
            " JOIN files f ON f.id=m.file_id WHERE g.status='decided' AND m.role='keep' AND f.present=1"
            " AND f.kind IN ('image','video')")
    if only is None:
        return conn.execute(base).fetchall()
    out: list[tuple[int, int, str]] = []
    for chunk in _chunks(only):
        out += conn.execute(base + f" AND m.file_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    return out


def _root_of_path(by_path: dict[str, str], path: str) -> tuple[str, str] | None:
    """(root name, path relative to it) of an absolute path under a root of the settings."""
    norm = ntpath.normcase(ntpath.normpath(path))
    for base, name in by_path.items():
        if norm.startswith(base + "\\"):
            return name, ntpath.normpath(path)[len(base) + 1:]
    return None


def retreat_place(conn: sqlite3.Connection, settings: Settings,
                  files: set[int] | None = None) -> dict[int, FolderKey]:
    """Retreat-side files of decided groups -> the person-root folder they were in: where a done retreat move
    took them from, else where the files row says they are. Files outside the person roots are left out (a genre
    or Pre copy says nothing about a person). `files`: of these retreat-side files only."""
    files = {f for _, f in _retreats(conn)} if files is None else {int(f) for f in files}
    if not files:
        return {}
    person = {r.name for r in settings.roots if r.kind == "person"}
    by_path = {ntpath.normcase(ntpath.normpath(r.path)): r.name for r in settings.roots}
    marks = ",".join("?" * len(_RETREATS))
    moved: dict[int, tuple[str, str]] = {}
    sql = ("SELECT o.file_id, o.src FROM move_ops o JOIN batches b ON b.id=o.batch_id"
           f" WHERE o.state='done' AND b.kind IN ({marks}) AND o.src IS NOT NULL")
    if len(files) > 9000:  # most of the groups: one read of the retreat moves
        rows = conn.execute(sql + " ORDER BY o.id", _RETREATS).fetchall()
    else:  # a few files: by them (each file's moves stay in id order within its chunk)
        rows = []
        for chunk in _chunks(files):
            rows += conn.execute(sql + f" AND o.file_id IN ({','.join('?' * len(chunk))}) ORDER BY o.id",
                                 (*_RETREATS, *chunk)).fetchall()
    for fid, src in rows:  # the first done retreat move of each file
        if fid in files and fid not in moved:
            got = _root_of_path(by_path, src)
            if got is not None:
                moved[fid] = got
    out: dict[int, FolderKey] = {}
    for fid, root0, rel0 in rows_in(conn, "SELECT id, root, rel_path FROM files WHERE id IN ({marks})", sorted(files)):
        root, rel = moved.get(fid, (root0, rel0))  # where the file is now, when a move took it
        if root in person:
            out[fid] = (root, folder_of(rel))
    return out


def dup_people(conn: sqlite3.Connection, settings: Settings, persons: Persons,
               only: set[int] | None = None) -> dict[int, list[FolderKey]]:
    """Keep-side present images and videos in a Pre root -> the people (1b keys, sorted, no repeats) of the
    retreated copies of their decided groups. A retreated copy's person is the one the owner approved it to in 1b,
    else its folder's person; a copy whose file or folder the owner sent to the unknown-person place is not
    counted, nor a person the owner said the keep file is not (a "different" match answer, X in A). Keep files
    with no such person are left out. `only`: of these files only (the cost then follows them, not every
    decided group)."""
    from pmm.people.pre_people import key_resolver

    pre = {r.name for r in settings.roots if r.kind == "unsorted"}
    keeps = [(g, f) for g, f, root in _keeps(conn, only) if root in pre]
    if not keeps:
        return {}
    retreats = _retreats(conn, {g for g, _ in keeps} if only is not None else None)
    places = retreat_place(conn, settings, {f for _, f in retreats})
    if not places:
        return {}
    approved = file_verdicts(conn)
    unknown = {(r[0], r[1], r[2]) for r in conn.execute("SELECT root, rel_dir, file_id FROM lump_unknown")}
    by_group: dict[int, set[FolderKey]] = {}
    for gid, fid in retreats:
        key = places.get(fid)
        if key is None or (key[0], key[1], fid) in unknown or (key[0], key[1], 0) in unknown:
            continue
        target = approved.get(fid, (None, None))[1]
        by_group.setdefault(gid, set()).add(persons.person_of(target if target is not None else key))
    out: dict[int, set[FolderKey]] = {}
    for gid, fid in keeps:
        if gid in by_group:
            out.setdefault(fid, set()).update(by_group[gid])
    if out:
        current = key_resolver(conn, persons)
        for chunk in _chunks(out):
            for fid, root, rel, pid in conn.execute(
                    "SELECT file_id, person_root, person_dir, person_id FROM pre_person_links WHERE verdict='different'"
                    f" AND file_id IN ({','.join('?' * len(chunk))})", chunk):
                out[fid].discard(current((root, rel), pid))
    return {fid: sorted(keys) for fid, keys in sorted(out.items()) if keys}
