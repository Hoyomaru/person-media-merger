"""Lumps: the files that move together and have one destination (spec 2026-11-21-lumps-design 5).

Worked out again in full from facts that last: where each person-root file is, the owner's 1b decisions
(people_decisions), the owner's main-person choices and the latest `pmm people` estimate. A lump's id is never
used as a decision's key, so rebuilding never loses what the owner decided (success condition 4).

Stage 1-1 covers the person roots only: each folder that holds files is one lump whose destination is the
folder's person, unless the owner decided otherwise for a file (approved to another person, taken out as a
mix-in) or set the folder's kind to several people / a mix (then each file goes by its main person).

Stage 2 adds the Pre roots: files the owner answered "same" for (pre_links) are joined, through their anchors,
into one Pre person lump each; every other Pre file is a lump of its own, marked by what pmm pre found for it.
Stage 3 adds the owner's matching answers (pre_person_links): a Pre person, or a lone Pre file, the owner matched
goes to that person (followed through later 1b joins and merges), to a new person from Pre, or to the
unknown-person place. A lone Pre file the owner kept of a duplicate whose retreated copy was in a person root
goes with that copy's person, or people (pmm.lumps.dups, spec 5.3), unless the owner answered for it. A lone
Pre file of two or more people (or a borderline one) the owner said is mainly some people (pre_main_links) goes
to that person, or to their combo.
Stage "scene" (spec 2026-11-23-scene-links-design 5.2): a lone Pre file still undecided (not marked combo or
pending) whose scene is very like files with a person or combo destination goes there (why "scene"), when one
is at least [scene] auto alike and every one at least [scene] ask alike has that one destination; the owner's
"different" answers rule sources out, a file a scene placed is no source, and no decided destination changes.
A partial assemble works out either some person-root folders (`folders`) or the Pre lumps of some Pre files
(`pre_files`, pmm.lumps.pre_fresh: whole Pre people, never part of one); the rest is left as it is.
"""
from __future__ import annotations

import json
import ntpath
import sqlite3
import time

from pmm.config import Settings
from pmm.db import execute_in, rows_in
from pmm.people.decisions import Persons, file_verdicts, kind_overrides, mix_verdicts
from pmm.people.source import FolderKey, folder_of, retreated_ids, usable_face_files

MIXED_KINDS = ("multi", "mixed")
_STATS = ("files", "folder_lumps", "maybe_mixed", "approved", "removed", "main", "main_pending", "unknown",
          "pre_files", "pre_lumps", "pre_open", "pre_combo", "pre_pending", "pre_faceless", "pre_person",
          "pre_matched", "pre_dup", "pre_main", "pre_scene")


def person_roots(settings: Settings) -> set[str]:
    return {r.name for r in settings.roots if r.kind == "person"}


def pre_roots_of(settings: Settings) -> set[str]:
    return {r.name for r in settings.roots if r.kind == "unsorted"}


def pre_files(conn: sqlite3.Connection, settings: Settings, only: set[int] | None = None,
              unknown_too: bool = True) -> list[tuple[int, FolderKey]]:
    """(file id, its folder) of every present image and video in a Pre root that is not set aside, and (unless
    `unknown_too` is False) of every one in the unknown-person place, which is worked out like Pre (spec 5.5).
    `only`: of these files only (read by id, not the whole root)."""
    from pmm.lumps.places import in_unknown_place, unknown_place

    roots = pre_roots_of(settings)
    place = unknown_place(settings) if unknown_too else None
    if not roots and place is None:
        return []
    gone = retreated_ids(conn, only)
    media = "SELECT id, root, rel_path FROM files WHERE present=1 AND kind IN ('image','video')"
    if only is None:
        marks = ",".join("?" * len(roots))
        rows = conn.execute(media + f" AND root IN ({marks}) ORDER BY id", sorted(roots)).fetchall() if roots else []
        if place is not None:
            from pmm.lumps.places import unknown_place_ids

            rows += rows_in(conn, media + " AND id IN ({marks})", sorted(unknown_place_ids(conn, settings)))
    else:
        rows = list(rows_in(conn, media + " AND id IN ({marks})", sorted(only)))
    rows = sorted({r[0]: tuple(r) for r in rows
                   if r[1] in roots or (place is not None and in_unknown_place(settings, r[1], r[2], place))}.values())
    return [(fid, (root, folder_of(rel))) for fid, root, rel in rows if fid not in gone]


def _person_root_files(conn: sqlite3.Connection, settings: Settings,
                       folders: set[FolderKey] | None = None) -> list[tuple[int, FolderKey]]:
    """(file id, its folder) of every present image and video in a person root that is not set aside, analysed
    or not: a file needs no face to belong to its folder's lump. `folders`: only those folders."""
    roots = sorted(person_roots(settings))
    if folders is not None:
        roots = sorted({r for r, _ in folders} & set(roots))
    if not roots:
        return []
    from pmm.lumps.places import unknown_place_ids

    gone = retreated_ids(conn) | unknown_place_ids(conn, settings)  # those are worked out like Pre (pre_files)
    if folders is not None:  # read only these folders (the files index on root, rel_path), not the whole root
        out = []
        for root, rel in sorted(f for f in folders if f[0] in roots):
            for fid, rel_path in _folder_rows(conn, root, rel):
                if fid not in gone and folder_of(rel_path) == rel:
                    out.append((fid, (root, rel)))
        return sorted(set(out))
    marks = ",".join("?" * len(roots))
    return [(fid, (root, folder_of(rel))) for fid, root, rel in conn.execute(
        f"SELECT id, root, rel_path FROM files WHERE present=1 AND kind IN ('image','video') AND root IN ({marks})"
        " ORDER BY id", roots) if fid not in gone]


def _folder_rows(conn: sqlite3.Connection, root: str, rel: str):
    """Present images and videos directly in one folder, by ranges of the (root, rel_path) index; paths may use
    either separator."""
    base = "SELECT id, rel_path FROM files WHERE present=1 AND kind IN ('image','video') AND root=?"
    if not rel:
        yield from conn.execute(base + " AND instr(rel_path, '\\')=0 AND instr(rel_path, '/')=0", (root,))
        return
    for head in {rel, rel.replace("\\", "/")}:
        for sep in ("\\", "/"):
            yield from conn.execute(base + " AND rel_path >= ? AND rel_path < ?",
                                    (root, head + sep, head + chr(ord(sep) + 1)))


_LUMP_COLS = "kind, root, rel_dir, file_id, dest, person_root, person_dir, combo, why, maybe_mixed"


def _lump_row(lump: dict) -> tuple:
    return (lump["kind"], lump["root"], lump["rel_dir"], lump.get("file_id"), lump["dest"], lump.get("person_root"),
            lump.get("person_dir"), lump.get("combo"), lump["why"], int(bool(lump.get("maybe_mixed"))))


class _Writer:
    """Collects lumps and their files, then writes them in one go."""

    def __init__(self):
        self.lumps: list[dict] = []
        self.files: list[tuple[int, int]] = []  # (file id, index into lumps)
        self.folder_index: dict[FolderKey, int] = {}

    def add(self, fid: int, /, **lump) -> None:
        self.lumps.append(lump)
        self.files.append((fid, len(self.lumps) - 1))

    def add_to_folder(self, file_id: int, key: FolderKey, make) -> None:
        if key not in self.folder_index:
            self.lumps.append(make())
            self.folder_index[key] = len(self.lumps) - 1
        self.files.append((file_id, self.folder_index[key]))

    def write(self, conn: sqlite3.Connection, folders: set[FolderKey] | None = None,
              pre: tuple[set[str], set[int]] | None = None, settings: Settings | None = None) -> None:
        """Replace every lump, or with `folders` only the lumps of those folders, or with `pre` (the Pre roots,
        file ids) only the Pre-root lumps those files are in now."""
        if conn.in_transaction:  # the caller's own writes are kept, not mixed into the lumps' transaction
            conn.commit()
        if pre is None and folders is None and self._same_as_saved(conn):
            return  # worked out again to the very same lumps: nothing to write (and nothing for caches to redo)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if pre is not None:
                _delete_lumps_of(conn, *pre, settings=settings)
            elif folders is None:
                conn.execute("DELETE FROM lump_files")
                conn.execute("DELETE FROM lumps")
            else:
                for root, rel in sorted(folders):
                    conn.execute("DELETE FROM lump_files WHERE lump_id IN"
                                 " (SELECT id FROM lumps WHERE root=? AND rel_dir=?)", (root, rel))
                    conn.execute("DELETE FROM lumps WHERE root=? AND rel_dir=?", (root, rel))
            if pre is not None or folders is not None:
                _drop_stale(conn, sorted({fid for fid, _ in self.files}))
            ids = []
            for lump in self.lumps:
                ids.append(conn.execute(f"INSERT INTO lumps({_LUMP_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                        _lump_row(lump)).lastrowid)
            conn.executemany("INSERT INTO lump_files(file_id, lump_id) VALUES (?,?)",
                             [(fid, ids[i]) for fid, i in self.files])
            # every write of the lumps counts up: the sidebar's scene count (pmm.web.navcache) knows it is stale
            conn.execute("INSERT INTO meta(key, value) VALUES ('lumps_version', '1') ON CONFLICT(key)"
                         " DO UPDATE SET value = CAST(value AS INTEGER) + 1")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    def _same_as_saved(self, conn: sqlite3.Connection) -> bool:
        """Whether the saved lumps are these, in this order, with these files: a whole write would change
        nothing. Read in one transaction, so no write of another process falls in between."""
        conn.execute("BEGIN")
        try:
            saved = conn.execute(f"SELECT id, {_LUMP_COLS} FROM lumps ORDER BY id").fetchall()
            if len(saved) != len(self.lumps):
                return False
            index: dict[int, int] = {}
            for i, (row, lump) in enumerate(zip(saved, self.lumps, strict=True)):
                if tuple(row)[1:] != _lump_row(lump):
                    return False
                index[row[0]] = i
            files = {fid: index.get(lid) for fid, lid in conn.execute("SELECT file_id, lump_id FROM lump_files")}
            return len(files) == len(self.files) and files == dict(self.files)
        finally:
            conn.rollback()  # read only


def _drop_stale(conn: sqlite3.Connection, file_ids: list[int]) -> None:
    """A file is in one lump: before a partial write, take these files out of any lump they are still in (one a
    move left behind when the lumps were not worked out after it), and delete the lumps left empty (no commit)."""
    lumps = {r[0] for r in rows_in(conn, "SELECT lump_id FROM lump_files WHERE file_id IN ({marks})", file_ids)}
    execute_in(conn, "DELETE FROM lump_files WHERE file_id IN ({marks})", file_ids)
    execute_in(conn, "DELETE FROM lumps WHERE id IN ({marks})"
                     " AND NOT EXISTS (SELECT 1 FROM lump_files f WHERE f.lump_id=lumps.id)", sorted(lumps))


def _delete_lumps_of(conn: sqlite3.Connection, roots: set[str], file_ids: set[int],
                     settings: Settings | None = None) -> None:
    """Delete the lumps of these roots (and, given `settings`, of the unknown-person place) that hold any of these
    files (no commit)."""
    from pmm.lumps.places import in_unknown_place, unknown_place

    place = unknown_place(settings) if settings is not None else None
    lumps = {lid for lid, root, rel in rows_in(
        conn, "SELECT l.id, l.root, l.rel_dir FROM lump_files f JOIN lumps l ON l.id=f.lump_id"
        " WHERE f.file_id IN ({marks})", sorted(file_ids))
        if root in roots or (place is not None and in_unknown_place(settings, root, rel, place))}
    order = sorted(lumps)
    execute_in(conn, "DELETE FROM lump_files WHERE lump_id IN ({marks})", order)
    execute_in(conn, "DELETE FROM lumps WHERE id IN ({marks})", order)


def _person(key: FolderKey) -> dict:
    return {"dest": "person", "person_root": key[0], "person_dir": key[1]}


def assemble(conn: sqlite3.Connection, settings: Settings, store=None,
             folders: set[FolderKey] | None = None, pre_files: set[int] | None = None, timings=None) -> dict[str, int]:
    """Work out every lump again and write lumps / lump_files in one transaction; with `folders`, only the lumps
    of those folders (the rest is left as it is); with `pre_files`, only the Pre lumps of those Pre files, which
    must be whole Pre people (pmm.lumps.pre_fresh.refresh_pre gathers them). `store` (the face features) is only
    read for the main people of kind-fixed folders. Returns file counts per kind of destination (folder_lumps
    and maybe_mixed count lumps), for the folders or files worked out. `timings`: a web.common.Timings to fill
    (the parts of a whole run, for the browser's developer tools)."""
    clock = [time.perf_counter()]

    def lap(name: str) -> None:  # the time since the previous lap, under this name
        now = time.perf_counter()
        if timings is not None:
            timings.add(name, now - clock[0])
        clock[0] = now

    persons = Persons.load(conn)
    if pre_files is not None:
        st = dict.fromkeys(_STATS, 0)
        w = _Writer()
        _pre_lumps(conn, settings, w, st, persons, only=set(pre_files))
        w.write(conn, pre=(pre_roots_of(settings), set(pre_files)), settings=settings)
        return st
    if folders is not None:  # the unknown-person place's folders are worked out with the Pre files
        from pmm.lumps.places import in_unknown_place

        folders = {k for k in folders if not in_unknown_place(settings, k[0], k[1])}
    approved = file_verdicts(conn)
    outsiders = {fid: key for fid, (v, key) in mix_verdicts(conn).items() if v == "outsider"}
    overrides = kind_overrides(conn)
    est = {(r[0], r[1]): r[2] for r in conn.execute("SELECT root, rel_dir, est_kind FROM people_folders")}
    choices = _choices(conn, persons)
    combo_dirs = _placed_combos(conn, settings, persons)
    unknown_at = {(r[0], r[1], r[2]): r[3] for r in conn.execute(
        "SELECT root, rel_dir, file_id, decided_at FROM lump_unknown")}
    unknown = set(unknown_at)
    later = _own_answers(conn, persons) if unknown else {}
    st = dict.fromkeys(_STATS, 0)
    w = _Writer()
    kind_fixed: list[tuple[int, FolderKey]] = []
    lap("lumps-load")
    for fid, key in _person_root_files(conn, settings, folders):
        st["files"] += 1
        target = approved.get(fid, (None, None))[1]
        if target is not None and persons.person_of(target) != persons.person_of(key):
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="approved",
                  **_person(persons.person_of(target)))
            st["approved"] += 1
        elif (fid in later and ((key[0], key[1], fid) in unknown or (key[0], key[1], 0) in unknown)
              and later[fid][0] > max(unknown_at.get((key[0], key[1], fid), ""), unknown_at.get((key[0], key[1], 0), ""))):
            # answered in A while it was in the unknown-person place (an undone move brought it back): the later
            # answer is the owner's
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="pre_person", **later[fid][1])
            st["pre_person"] += 1
        elif (key[0], key[1], fid) in unknown:  # the owner sent this file to the unknown-person place (also one
            # taken out of its folder before: sending it on is the later choice)
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, dest="unknown", why="unknown")
            st["unknown"] += 1
        elif outsiders.get(fid) == key:
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, dest="undecided", why="removed")
            st["removed"] += 1
        elif fid in choices:  # the owner chose who is mainly in it: an approval, whatever the folder's kind
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="choice", **_dest(choices[fid]))
            st["main"] += 1
        elif (key[0], key[1], 0) in unknown:  # ... or its whole folder
            w.add_to_folder(fid, key, lambda key=key: {
                "kind": "folder", "root": key[0], "rel_dir": key[1], "dest": "unknown", "why": "unknown",
                "maybe_mixed": est.get(key) in MIXED_KINDS})
            st["unknown"] += 1
        elif overrides.get(key) in MIXED_KINDS:
            kind_fixed.append((fid, key))
        else:
            w.add_to_folder(fid, key, lambda key=key: {
                "kind": "folder", "root": key[0], "rel_dir": key[1], "why": "folder",
                "maybe_mixed": est.get(key) in MIXED_KINDS,
                **(_dest(combo_dirs[key]) if key in combo_dirs else _person(persons.person_of(key)))})
    lap("lumps-person")
    _main_lumps(conn, settings, store, persons, kind_fixed, w, st)
    lap("lumps-main")
    if folders is None:
        _pre_lumps(conn, settings, w, st, persons, lap=lap)
    st["folder_lumps"] = len(w.folder_index)
    st["maybe_mixed"] = sum(1 for i in w.folder_index.values() if w.lumps[i]["maybe_mixed"])
    w.write(conn, folders)
    lap("lumps-write")
    return st


def _own_answers(conn: sqlite3.Connection, persons: Persons) -> dict[int, tuple[str, dict]]:
    """Each file's own latest stage 3 answer ("different" only rules out): file -> (decided_at, its destination).
    For a person-root file the owner answered in A while it was in the unknown-person place."""
    from pmm.people.pre_people import key_resolver

    current = key_resolver(conn, persons)
    out: dict[int, tuple[str, dict]] = {}
    for fid, verdict, proot, pdir, pid, at in conn.execute(
            "SELECT file_id, verdict, person_root, person_dir, person_id, decided_at FROM pre_person_links"
            " WHERE verdict != 'different' ORDER BY decided_at, rowid"):
        out[fid] = (at, {"dest": "unknown"} if verdict == "unknown" else _person(current((proot, pdir), pid)))
    return out


def _pre_lumps(conn: sqlite3.Connection, settings: Settings, w: _Writer, st: dict, persons: Persons,
               only: set[int] | None = None, lap=lambda name: None) -> None:
    """Pre files: joined by the owner's "same" answers into one Pre person lump each, placed where its head (its
    first anchor) is; the rest one lump per file by what pmm pre marked it. A Pre person (or a lone Pre file) the
    owner matched with a person goes to that person, or to the unknown-person place (stage 3). A lone Pre file
    with no answer follows its retreated duplicate's person (spec 5.3); a member of a Pre person never does (the
    duplicate's person is only shown first when the owner matches it). `only`: these files only (whole Pre
    people)."""
    from pmm.lumps.dups import dup_people
    from pmm.lumps.places import in_unknown_place, unknown_place
    from pmm.people.pre_decisions import link_heads
    from pmm.people.pre_main import main_destinations
    from pmm.people.pre_people import destinations, follow_new

    files = pre_files(conn, settings, only)
    lap("pre-files")
    if not files:
        return
    unknown = unknown_place(settings)
    place = dict(files)
    pairs = None
    if only is not None:  # whole components: their answers are those of their files (read by the index)
        pairs = list(rows_in(conn, "SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='same'"
                                   " AND file_id IN ({marks})", sorted(only)))
    heads = link_heads(conn, set(place), pairs=pairs)
    dests = destinations(conn, settings, heads, persons)
    lap("pre-answers")
    if only is None:
        marks = dict(conn.execute("SELECT file_id, mark FROM pre_file_marks").fetchall())
        faced = usable_face_files(conn, settings.people)
    else:
        marks = _marks_of(conn, sorted(place))
        faced = usable_face_files(conn, settings.people, set(place))
    lap("pre-faces")
    lone = set(place) - set(heads)
    dups = dup_people(conn, settings, persons, None if only is None else lone)
    lap("pre-dups")
    # the owner's main-person answers about a lone Pre file (stage 3): its people (a new person followed to where
    # its Pre person goes), which beat the duplicate's person
    mains = main_destinations(conn, persons, lone,
                              follow=lambda k: follow_new(k, dests, heads))
    lap("pre-mains")
    lump_at: dict[int, int] = {}
    open_: list[tuple[int, FolderKey, str]] = []  # lone files with nothing that gives them a destination yet
    for head in sorted(set(heads.values())):
        key = place[head]
        w.lumps.append({"kind": "pre", "root": key[0], "rel_dir": key[1], "file_id": head, "why": "pre",
                        **_answered(dests.get(head))})
        lump_at[head] = len(w.lumps) - 1
        st["pre_lumps"] += 1
        st["pre_matched"] += int(head in dests)
    for fid, key in files:
        st["pre_files"] += 1
        if fid in heads:
            w.files.append((fid, lump_at[heads[fid]]))
            continue
        if fid in dests:
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="pre_person",
                  **_answered(dests[fid]))
            st["pre_person"] += 1
            continue
        if fid in mains:
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="pre_main", **_dest(mains[fid]))
            st["pre_main"] += 1
            continue
        if fid in dups:
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="dup", **_dest(dups[fid]))
            st["pre_dup"] += 1
            continue
        if in_unknown_place(settings, key[0], key[1], unknown):  # moved there by the owner's choice: it stays
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, dest="unknown", why="unknown")
            st["unknown"] += 1
            continue
        mark = marks.get(fid)
        why = f"pre_{mark}" if mark else "pre_open" if fid in faced else "pre_faceless"
        if mark in ("combo", "pending"):  # left to the main-person check, never to a scene
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, dest="undecided", why=why)
            st[why] += 1
        else:
            open_.append((fid, key, why))
    # the scene links (spec 2026-11-23-scene-links-design 5.2), last before undecided: a lone file whose scene is
    # very like files of one destination only goes there
    from pmm.lumps.scene import scene_destinations, scene_sources

    targets = {fid for fid, _, _ in open_}
    lap("pre-sort")
    gets = scene_destinations(scene_sources(conn, settings, persons, targets, _dest_reader(conn, w, set(place), only, targets)),
                              settings) if targets else {}
    for fid, key, why in open_:
        d = gets.get(fid)
        if d is None:
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, dest="undecided", why=why)
            st[why] += 1
        else:
            w.add(fid, kind="file", root=key[0], rel_dir=key[1], file_id=fid, why="scene",
                  dest=d[0], person_root=d[1], person_dir=d[2], combo=d[3])
            st["pre_scene"] += 1
    lap("pre-scene")


def _dest_reader(conn: sqlite3.Connection, w: _Writer, here: set[int], only: set[int] | None,
                 targets: set[int] = frozenset()):
    """A file's destination (dest, person_root, person_dir, combo) as a scene source sees it: from this pass's
    lumps for its files (`here`, and every file in a full assemble), else (a partial one) from the lumps in the
    database, read up front in chunks for every file paired with a target (any other one when asked). None
    without a destination, and for a lump a scene gave it (one step only)."""
    from pmm.lumps.scene import _pairs_of

    lump_of_file = {fid: i for fid, i in w.files}
    cache: dict[int, dict | None] = {}

    def read(ids: list[int]) -> None:
        cache.update(dict.fromkeys(ids))
        for row in rows_in(
                conn, "SELECT f.file_id, l.dest, l.person_root, l.person_dir, l.combo, l.why FROM lump_files f"
                " JOIN lumps l ON l.id=f.lump_id JOIN files x ON x.id=f.file_id"
                " WHERE x.present=1 AND f.file_id IN ({marks})", ids):
            cache[row[0]] = dict(zip(("dest", "person_root", "person_dir", "combo", "why"), row[1:], strict=True))

    if only is not None and targets:
        read(sorted({o for got in _pairs_of(conn, set(targets)).values() for o, _ in got}
                    - set(lump_of_file) - here))

    def dest_of(fid: int):
        if fid in lump_of_file:
            lump = w.lumps[lump_of_file[fid]]
        elif only is None or fid in here:
            return None
        else:
            if fid not in cache:  # a file asked for besides the paired ones (a rejected Pre person's head)
                read([fid])
            lump = cache[fid]
            if lump is None:
                return None
        if lump["why"] == "scene":
            return None
        return lump["dest"], lump.get("person_root"), lump.get("person_dir"), lump.get("combo")
    return dest_of


def _marks_of(conn: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    """pre_file_marks of these files only."""
    return dict(rows_in(conn, "SELECT file_id, mark FROM pre_file_marks WHERE file_id IN ({marks})", ids))


def _answered(d: dict | None) -> dict:
    """A Pre lump's destination from the owner's stage 3 answer (destinations), or undecided without one."""
    if d is None:
        return {"dest": "undecided"}
    if d["dest"] == "unknown":
        return {"dest": "unknown"}
    return _person(d["key"])


def _keys_of(conn: sqlite3.Connection, persons: Persons, person_id: int) -> FolderKey | None:
    """A fixed person's 1b key (merges followed), from any of its folders."""
    from pmm.structure.persons import resolve

    row = conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=? ORDER BY root, rel_dir",
                       (resolve(conn, person_id),)).fetchone()
    return persons.person_of((row[0], row[1])) if row else None


def _placed_combos(conn: sqlite3.Connection, settings: Settings, persons: Persons) -> dict[FolderKey, list[FolderKey]]:
    """Folders of the new structure a person move made for a combo (placed.combo_id): folder -> the combo's
    people as 1b keys. Such a folder belongs to no person, so its files keep their combo."""
    by_path = {ntpath.normcase(ntpath.normpath(r.path)): r.name for r in settings.roots}
    out = {}
    for path, raw in conn.execute(
            "SELECT p.path, c.persons FROM placed p JOIN combos c ON c.id=p.combo_id WHERE p.combo_id IS NOT NULL"):
        norm = ntpath.normcase(ntpath.normpath(path))
        for base, name in by_path.items():
            if norm.startswith(base + "\\"):
                rel = ntpath.normpath(path)[len(base) + 1:]
                keys = [_keys_of(conn, persons, int(x)) for x in raw.split(",") if x]
                if keys and all(k is not None for k in keys):
                    out[(name, rel)] = sorted(set(keys))
                break
    return out


def _rep_owners(conn: sqlite3.Connection, persons: Persons) -> dict[int, FolderKey]:
    """Representative face id -> its 1b person's key, from every folder that has representatives."""
    return {face_id: persons.person_of((root, rel)) for face_id, root, rel in conn.execute(
        "SELECT r.face_id, f.root, f.rel_dir FROM people_reps r JOIN people_folders f ON f.id=r.folder_id")}


def _choices(conn: sqlite3.Connection, persons: Persons) -> dict[int, list[FolderKey]]:
    """The owner's main-person choices (fixed person ids), as 1b person keys."""
    out = {}
    for fid, raw in conn.execute("SELECT file_id, persons FROM main_choices"):
        keys = {k for k in (_keys_of(conn, persons, int(x)) for x in raw.split(",") if x) if k is not None}
        if keys:
            out[fid] = sorted(keys)
    return out


def _dest(people: list[FolderKey]) -> dict:
    if len(people) == 1:
        return _person(people[0])
    return {"dest": "combo", "combo": json.dumps([list(k) for k in sorted(people)], ensure_ascii=False)}


def _main_lumps(conn, settings, store, persons, kind_fixed, w: _Writer, st: dict) -> None:
    """Files of folders the owner set to several people / a mix (and no main-person choice): one lump each, by
    who is mainly in it; no face, borderline or nobody known: undecided (main_pending)."""
    if not kind_fixed:
        return
    from pmm.structure.members import main_by_reps

    mains = main_by_reps(conn, store, settings, {f for f, _ in kind_fixed}, _rep_owners(conn, persons))
    for fid, key in kind_fixed:
        place = {"kind": "file", "root": key[0], "rel_dir": key[1], "file_id": fid}
        m = mains.get(fid)
        if m and m["people"] and not m["borderline"]:
            w.add(fid, why="main", **place, **_dest(m["people"]))
            st["main"] += 1
        else:
            w.add(fid, why="main_pending", dest="undecided", **place)
            st["main_pending"] += 1


def set_unknown(conn: sqlite3.Connection, root: str, rel_dir: str, file_id: int, file_fp: str | None, now: str) -> None:
    """The owner sends a folder (file_id 0) or one file of it to the unknown-person place."""
    conn.execute("INSERT INTO lump_unknown(root, rel_dir, file_id, file_fp, decided_at) VALUES (?,?,?,?,?)"
                 " ON CONFLICT(root, rel_dir, file_id) DO UPDATE SET file_fp=excluded.file_fp,"
                 " decided_at=excluded.decided_at", (root, rel_dir, file_id, file_fp, now))
    conn.commit()


def clear_unknown(conn: sqlite3.Connection, root: str, rel_dir: str, file_id: int) -> bool:
    """Take back one unknown decision; False when there was none."""
    gone = conn.execute("DELETE FROM lump_unknown WHERE root=? AND rel_dir=? AND file_id=?",
                        (root, rel_dir, file_id)).rowcount
    conn.commit()
    return bool(gone)


def unplaced(conn: sqlite3.Connection, settings: Settings) -> list[int]:
    """Person-root files that are in no lump (empty right after assemble)."""
    placed = {r[0] for r in conn.execute("SELECT file_id FROM lump_files")}
    return [fid for fid, _ in _person_root_files(conn, settings) if fid not in placed]


def pre_unplaced(conn: sqlite3.Connection, settings: Settings) -> list[int]:
    """Pre files that are in no lump (empty right after a full assemble)."""
    placed = {r[0] for r in conn.execute("SELECT file_id FROM lump_files")}
    return [fid for fid, _ in pre_files(conn, settings) if fid not in placed]


def lump_of(conn: sqlite3.Connection, file_id: int) -> dict | None:
    cur = conn.execute("SELECT l.* FROM lump_files f JOIN lumps l ON l.id=f.lump_id WHERE f.file_id=?", (file_id,))
    row = cur.fetchone()
    return dict(zip([d[0] for d in cur.description], row, strict=True)) if row else None
