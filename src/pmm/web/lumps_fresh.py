"""Keep the lumps current after each decision of the owner, without working out all of them again.

assemble() over every person-root file takes about 0.3 s on 60,000 files; one decision only changes the lumps of
a few folders (spec 2026-11-21-lumps 1.2 (5): switching items within 0.1 s)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from pmm.config import Settings
from pmm.lumps.assemble import MIXED_KINDS, assemble, person_roots
from pmm.people.decisions import Persons, kind_overrides
from pmm.people.source import FolderKey, folder_of

FACE_DIM = 512


def subject_row(subject: dict) -> dict:
    """A record()/replaced_by() subject (kind, a, b, file_id) in the shape of a people_decisions row."""
    a = subject.get("a") or ("", "")
    b = subject.get("b") or ("", "")
    return {"kind": subject["kind"], "a_root": a[0], "a_dir": a[1], "b_root": b[0], "b_dir": b[1],
            "file_id": subject.get("file_id") or 0}


def file_folder(conn: sqlite3.Connection, file_id: int) -> FolderKey | None:
    row = conn.execute("SELECT root, rel_path FROM files WHERE id=?", (file_id,)).fetchone()
    return (row[0], folder_of(row[1])) if row else None


def affected(conn: sqlite3.Connection, decision: dict) -> set[FolderKey]:
    """Folders whose lumps one decision (a people_decisions row as a dict) may change. For a pair: every folder
    of both people as they are now (call it before and after the decision and join the two)."""
    kind = decision["kind"]
    if kind in ("file", "mix"):
        key = file_folder(conn, decision["file_id"])
        return {key} if key else set()
    a = (decision["a_root"], decision["a_dir"])
    if kind == "kind":
        return {a}
    b = (decision["b_root"], decision["b_dir"])
    persons = Persons.load(conn)
    return people_folders(conn, persons, {persons.person_of(a), persons.person_of(b)})


def people_folders(conn: sqlite3.Connection, persons: Persons, keys: set[FolderKey]) -> set[FolderKey]:
    """Folders whose lumps change when these people are joined or split: their own folders, the folders of lumps
    sent to them (approved files), and the folders of lumps whose destination is worked out from people (main
    persons, choices, combos)."""
    out: set[FolderKey] = set()
    for key in keys:
        out |= set(persons.folders_of(key))
    for root, rel, proot, pdir, dest, why in conn.execute(
            "SELECT root, rel_dir, person_root, person_dir, dest, why FROM lumps"
            " WHERE dest='combo' OR why IN ('main','choice','main_pending') OR person_root IS NOT NULL"):
        if (proot, pdir) in keys or dest == "combo" or why in ("main", "choice", "main_pending"):
            out.add((root, rel))
    return out


def fixed_people_folders(conn: sqlite3.Connection, person_ids: list[int]) -> set[FolderKey]:
    """people_folders() for numbered people (a 1c merge)."""
    from pmm.structure.persons import resolve

    persons = Persons.load(conn)
    keys = {persons.person_of((r[0], r[1])) for pid in person_ids for r in conn.execute(
        "SELECT root, rel_dir FROM person_folders WHERE person_id=?", (resolve(conn, pid),))}
    return people_folders(conn, persons, keys)


def refresh_folders(conn: sqlite3.Connection, settings: Settings, folders: set[FolderKey]) -> None:
    """Work out the lumps of these folders again (person-root folders only). The face features are opened, read
    only, when one of them is a folder the owner set to several people / a mix. The Pre lumps sent to the people
    of these folders are worked out again too (a 1b join or split changes their person's key)."""
    roots = person_roots(settings)
    folders = {f for f in folders if f[0] in roots}
    if not folders:
        return
    pre = _pre_files_sent_to(conn, settings, folders)
    overrides = kind_overrides(conn)
    feats = Path(settings.data_dir) / "features" / "face"
    if any(overrides.get(f) in MIXED_KINDS for f in folders) and feats.exists():
        from pmm.analysis.store import FeatureStore

        with FeatureStore(conn, feats, "face", FACE_DIM, read_only=True) as store:
            assemble(conn, settings, store, folders=folders)
    else:
        assemble(conn, settings, None, folders=folders)
    from pmm.lumps.scene import scene_mates

    folder_files: set[int] = set()  # the files of these folders: their scene mates follow them
    for root, rel in sorted(folders):
        folder_files |= {r[0] for r in conn.execute(
            "SELECT f.file_id FROM lump_files f JOIN lumps l ON l.id=f.lump_id WHERE l.root=? AND l.rel_dir=?",
            (root, rel))}
    pre |= scene_mates(conn, settings, folder_files)
    if pre:
        from pmm.lumps.pre_fresh import refresh_pre

        refresh_pre(conn, settings, pre)


def _pre_files_sent_to(conn: sqlite3.Connection, settings: Settings, folders: set[FolderKey]) -> set[int]:
    """Files of the Pre lumps whose person (or one of whose combo's people) is a person of these folders: the
    folders' own keys and the keys their lumps go to now (before they are worked out again)."""
    import json

    pre = {r.name for r in settings.roots if r.kind == "unsorted"}
    if not pre:
        return set()
    keys = set(folders)
    for root, rel in folders:
        keys |= {(r[0], r[1]) for r in conn.execute(
            "SELECT person_root, person_dir FROM lumps WHERE root=? AND rel_dir=? AND person_root IS NOT NULL",
            (root, rel))}
    lumps: set[int] = set()
    for proot, pdir in keys:
        lumps |= {r[0] for r in conn.execute(
            "SELECT id, root FROM lumps WHERE person_root=? AND person_dir=?", (proot, pdir)) if r[1] in pre}
    for lid, root, combo in conn.execute("SELECT id, root, combo FROM lumps WHERE dest='combo'"):
        if root in pre and any(tuple(k) in keys for k in json.loads(combo or "[]")):
            lumps.add(lid)
    out: set[int] = set()
    for lid in lumps:
        out |= {r[0] for r in conn.execute("SELECT file_id FROM lump_files WHERE lump_id=?", (lid,))}
    return out


def ensure_built(conn: sqlite3.Connection, settings: Settings) -> None:
    """Work out every lump when there are none yet (a new database, or right after the move to schema 11)."""
    if conn.execute("SELECT 1 FROM lumps LIMIT 1").fetchone():
        return
    roots = sorted(person_roots(settings))
    if not roots:
        return
    marks = ",".join("?" * len(roots))
    if not conn.execute(f"SELECT 1 FROM files WHERE present=1 AND root IN ({marks}) LIMIT 1", roots).fetchone():
        return
    feats = Path(settings.data_dir) / "features" / "face"
    if feats.exists():
        from pmm.analysis.store import FeatureStore

        with FeatureStore(conn, feats, "face", FACE_DIM, read_only=True) as store:
            assemble(conn, settings, store)
        return
    assemble(conn, settings, None)
