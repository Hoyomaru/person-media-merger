"""pmm lookup (spec 2026-11-23-pre-lookup 5.1): for each Pre file, the people of the person roots its faces are
nearest. The reference: every face of the person-root files in a 1b person folder (people_folders), joined into
people by the owner's 1b decisions (Persons). Rebuilt in full; reads no media."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime
from collections.abc import Callable

import numpy as np

from pmm.config import Settings
from pmm.lookup.match import file_top_people
from pmm.lumps.assemble import person_roots
from pmm.people.decisions import Persons
from pmm.people.pre import pre_roots
from pmm.people.source import FaceSet, load_faces, load_targets

FolderKey = tuple[str, str]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def person_folder_of(conn: sqlite3.Connection, settings: Settings) -> Callable[[str, str], FolderKey | None]:
    """(root, rel_path) -> the 1b person folder holding it (the people_folders rel_dir that is the longest start of
    the path, separators backslash), or None."""
    roots = person_roots(settings)
    dirs: dict[str, set[str]] = {}
    for root, rel in conn.execute("SELECT root, rel_dir FROM people_folders"):
        if root in roots:
            dirs.setdefault(root, set()).add(rel.replace("/", "\\"))
    memo: dict[tuple[str, str], FolderKey | None] = {}

    def of(root: str, rel_path: str) -> FolderKey | None:
        # the deepest folder above the file that is a person folder (2026-11-30: a set and the file's own folders,
        # not every person folder tried in turn, which was 4 s of pmm lookup)
        mine = dirs.get(root)
        if not mine:
            return None
        folder = rel_path.replace("/", "\\").rpartition("\\")[0]
        hit = memo.get((root, folder), False)
        if hit is not False:
            return hit
        d, got = folder, None
        while True:
            if d in mine:
                got = (root, d)
                break
            if not d:
                break
            d = d.rpartition("\\")[0]
        memo[(root, folder)] = got
        return got

    return of


@dataclass
class Reference:
    """The lookup's reference: the faces of the person-root files in a 1b person folder, and their people."""
    faces: FaceSet
    folder_of_file: dict[int, FolderKey]  # file id -> its 1b person folder
    persons: Persons
    keys: list[FolderKey]  # person number -> the person (its key folder)
    person_of_face: np.ndarray  # person number of each face of `faces`


def _split(conn: sqlite3.Connection, settings: Settings) -> tuple[dict[int, FolderKey], set[int]]:
    """The analysed files with faces: reference files with their 1b person folder, and the Pre file ids."""
    of = person_folder_of(conn, settings)
    pre = pre_roots(settings)
    ref_folder: dict[int, FolderKey] = {}
    pre_ids: set[int] = set()
    rel_of = dict(conn.execute("SELECT id, rel_path FROM files WHERE present=1"))
    for t in load_targets(conn):
        root = t.folder[0]
        if root in pre:
            pre_ids.add(t.file_id)
            continue
        key = of(root, rel_of[t.file_id])
        if key is not None:
            ref_folder[t.file_id] = key
    return ref_folder, pre_ids


def _reference(conn: sqlite3.Connection, settings: Settings, store, ref_folder: dict[int, FolderKey]) -> Reference:
    persons = Persons.load(conn)
    faces = load_faces(conn, store, settings.people, set(ref_folder))
    keys = sorted({persons.person_of(k) for k in ref_folder.values()})
    index = {k: i for i, k in enumerate(keys)}
    person = np.array([index[persons.person_of(ref_folder[int(f)])] for f in faces.file_ids.tolist()], np.int64)
    return Reference(faces, ref_folder, persons, keys, person)


def load_reference(conn: sqlite3.Connection, settings: Settings, store) -> Reference:
    return _reference(conn, settings, store, _split(conn, settings)[0])


def build_lookup(conn: sqlite3.Connection, settings: Settings, store, now: Callable[[], str] = _now,
                 use_gpu: bool = True, reference: Reference | None = None) -> dict[str, int]:
    """`reference`: one loaded just before (load_reference), to read the reference faces only once."""
    ref_folder, pre_ids = _split(conn, settings)
    if reference is None:
        reference = _reference(conn, settings, store, ref_folder)
    ref, keys, ref_person = reference.faces, reference.keys, reference.person_of_face
    qry = load_faces(conn, store, settings.people, pre_ids)
    top = file_top_people(qry.vecs, qry.file_ids, ref.vecs, ref_person, use_gpu=use_gpu)
    st = {"ref_faces": int(len(ref.file_ids)), "ref_people": len({int(p) for p in ref_person.tolist()}),
          "pre_files": len(pre_ids), "pre_faces": int(len(qry.file_ids)), "files_with_rows": len(top)}
    conn.execute("DELETE FROM lookup_files")
    conn.executemany("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score, q_face_id, ref_face_id)"
                     " VALUES (?,?,?,?,?,?,?)",
                     [(f, rank, keys[p][0], keys[p][1], s, int(qry.face_ids[q]), int(ref.face_ids[r]))
                      for f, got in sorted(top.items()) for rank, (p, s, q, r) in enumerate(got)])
    conn.execute("INSERT INTO lookup_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                 (now(), json.dumps(asdict(settings.lookup)), json.dumps(st)))
    conn.commit()
    return st
