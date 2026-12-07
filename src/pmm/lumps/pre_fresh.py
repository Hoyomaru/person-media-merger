"""Keep the Pre lumps current after each answer of the owner, without working out every lump again.

There are some 30,000 one-file Pre lumps; one answer only changes the lumps of the Pre people it touches (spec
2026-11-21-lumps-design 7.3: switching items within 0.1 s). A Pre person is worked out whole or not at all: the
files of the lumps the answered files are in now, the Pre people they are in after the answer (the components of
the "same" answers, walked through the pre_links indexes from the answered files, never read whole), and the Pre
people tied to them through a new person made from one of them.
"""
from __future__ import annotations

import json
import sqlite3
import threading

from pmm.config import Settings
from pmm.lumps.assemble import assemble, pre_files, pre_roots_of

_NEW = "pre:"

# database file -> files whose Pre lumps a refresh could not work out (the database was in use): the next
# refresh_pre on that database takes them in, so the next answer or page load repairs those lumps
_PENDING: dict[str, set[int]] = {}
_lock = threading.Lock()


def _db_key(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or f"memory:{id(conn)}"
    return f"memory:{id(conn)}"


def is_busy(e: sqlite3.OperationalError) -> bool:
    return "locked" in str(e) or "busy" in str(e)


def _chunks(ids: set[int] | list[int], n: int = 450):
    order = sorted(ids)
    for i in range(0, len(order), n):
        yield order[i:i + n]


def component_links(conn: sqlite3.Connection, files: set[int]) -> tuple[set[int], set[tuple[int, int]]]:
    """Every file of the "same" answers' components that hold any of `files` (the files themselves included),
    and the (file, anchor) of those answers."""
    seen = {int(f) for f in files}
    pairs: set[tuple[int, int]] = set()
    todo = set(seen)
    while todo:
        got: set[tuple[int, int]] = set()
        for chunk in _chunks(todo):
            q = ",".join("?" * len(chunk))
            got |= {(r[0], r[1]) for r in conn.execute(
                "SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='same' AND"
                f" (file_id IN ({q}) OR anchor_file_id IN ({q}))", (*chunk, *chunk))}
        pairs |= got
        todo = {f for p in got for f in p} - seen
        seen |= todo
    return seen, pairs


def _lump_mates(conn: sqlite3.Connection, roots: set[str], files: set[int], settings: Settings | None = None) -> set[int]:
    """Every file of the Pre-root lumps (and, given `settings`, the unknown-person place's) these files are in
    now."""
    from pmm.lumps.places import in_unknown_place, unknown_place

    place = unknown_place(settings) if settings is not None else None
    lumps: set[int] = set()
    for chunk in _chunks(files, 900):
        lumps |= {lid for lid, root, rel in conn.execute(
            "SELECT l.id, l.root, l.rel_dir FROM lump_files f JOIN lumps l ON l.id=f.lump_id"
            f" WHERE f.file_id IN ({','.join('?' * len(chunk))})", chunk)
            if root in roots or (place is not None and in_unknown_place(settings, root, rel, place))}
    out: set[int] = set()
    for chunk in _chunks(lumps, 900):
        out |= {r[0] for r in conn.execute(
            f"SELECT file_id FROM lump_files WHERE lump_id IN ({','.join('?' * len(chunk))})", chunk)}
    return out


def _new_ties(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """(answering file, the file a new person was made from) of every answer that points at a new person, a
    matching answer (pre_person_links) or a main-person answer whose people hold one (pre_main_links): where the
    one goes follows where the other goes (pre_people.destinations, follow_new)."""
    out = []
    for fid, pdir in conn.execute("SELECT file_id, person_dir FROM pre_person_links WHERE person_root=''"
                                  " AND person_dir LIKE 'pre:%' AND verdict != 'different'"):
        try:
            out.append((int(fid), int(pdir[len(_NEW):])))
        except ValueError:
            continue
    for fid, text in conn.execute("SELECT file_id, people FROM pre_main_links WHERE verdict='same'"
                                  " AND people LIKE '%pre:%'"):
        try:
            people = json.loads(text)
        except ValueError:
            continue
        for p in people:
            if len(p) >= 2 and p[0] == "" and str(p[1]).startswith(_NEW):
                try:
                    out.append((int(fid), int(str(p[1])[len(_NEW):])))
                except ValueError:
                    continue
    return out


def gather(conn: sqlite3.Connection, settings: Settings, file_ids: set[int]) -> set[int]:
    """The files whose Pre lumps must be worked out again when the answers about `file_ids` changed."""
    roots = pre_roots_of(settings)
    ties = _new_ties(conn)
    out = {int(f) for f in file_ids}
    todo = set(out)
    while todo:
        more = component_links(conn, todo)[0] | _lump_mates(conn, roots, todo, settings)
        for b, a in ties:
            if a in todo:
                more.add(b)
            if b in todo:
                more.add(a)
        todo = more - out
        out |= todo
    from pmm.lumps.scene import scene_mates  # a source's new destination reaches the files placed by its scene

    return out | scene_mates(conn, settings, out)


def refresh_pre(conn: sqlite3.Connection, settings: Settings, file_ids: set[int]) -> None:
    """Work out again the Pre lumps these files are in now and the Pre people they are in after the answer (their
    whole components), and nothing else: the person-root lumps are left as they are. Reads no face features.
    Files an earlier refresh could not do (the database was in use) are done too; when this one cannot, its files
    are kept for the next one and the error is raised."""
    from pmm.lumps.places import unknown_place

    if not pre_roots_of(settings) and unknown_place(settings) is None:
        return
    db = _db_key(conn)
    with _lock:
        ids = {int(f) for f in file_ids} | _PENDING.get(db, set())
    if not ids:
        return
    try:
        assemble(conn, settings, None, pre_files=gather(conn, settings, ids))
    except sqlite3.OperationalError:
        with _lock:
            _PENDING.setdefault(db, set()).update(ids)
        raise
    with _lock:
        left = _PENDING.get(db, set()) - ids
        if left:
            _PENDING[db] = left
        else:
            _PENDING.pop(db, None)


def try_refresh_pre(conn: sqlite3.Connection, settings: Settings, file_ids: set[int]) -> bool:
    """refresh_pre after an answer was saved: False when the database was in use (the files wait for the next
    refresh; the saved answer stands)."""
    try:
        refresh_pre(conn, settings, file_ids)
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return False
    return True


def head_of(conn: sqlite3.Connection, settings: Settings, file_id: int) -> int | None:
    """The head of the Pre person `file_id` is a member of now (link_heads), or None."""
    from pmm.people.pre_decisions import link_heads

    files, pairs = component_links(conn, {int(file_id)})
    if not pairs:
        return None
    present = {f for f, _ in pre_files(conn, settings, files)}
    return link_heads(conn, present, pairs=sorted(pairs)).get(int(file_id)) if present else None


def current_heads(conn: sqlite3.Connection, settings: Settings) -> dict[int, int]:
    """link_heads over every present Pre file. The Pre file list is the one the stage 2 pages remember
    (pre_faceless._static: read again only after a scan, an analysis, a move or a duplicate decision)."""
    from pmm.people.pre_decisions import link_heads
    from pmm.people.pre_faceless import _static

    if not pre_roots_of(settings):
        return {}
    return link_heads(conn, set(_static(conn, settings)["folder_of"]))
