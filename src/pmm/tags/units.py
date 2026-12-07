"""The units that get tags: each numbered person, and each person without a number (a candidate of 1b,
a one-folder one included)."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from pmm.config import Settings
from pmm.people.source import FolderKey
from pmm.structure.persons import candidates, resolve
from pmm.tags.hidden import numbered_folders


@dataclass
class Unit:
    person_id: int | None  # numbered person (never one merged away); None for a person without a number
    key: FolderKey  # candidate key; for a numbered person its first folder
    folders: list[FolderKey]  # where its hidden tags are looked up
    rep_faces: list[int]  # faces from different files, best quality first, at most look_reps
    files: list[int]  # files the scene tags are counted over


def _rep_faces(conn: sqlite3.Connection, folders: list[FolderKey], limit: int) -> list[int]:
    """people_reps faces of these folders: best first (face_px, det_score, id), one per file."""
    rows: list[tuple] = []
    for root, rel in folders:
        rows += conn.execute(
            "SELECT f.id, f.file_id, f.face_px, f.det_score FROM people_reps r"
            " JOIN people_folders pf ON pf.id = r.folder_id JOIN faces f ON f.id = r.face_id"
            " WHERE pf.root=? AND pf.rel_dir=?", (root, rel)).fetchall()
    rows.sort(key=lambda r: (-(r[2] or 0.0), -(r[3] or 0.0), r[0]))
    out, seen = [], set()
    for face_id, file_id, *_ in rows:
        if file_id in seen:
            continue
        seen.add(file_id)
        out.append(face_id)
        if len(out) == limit:
            break
    return out


def _own_file_faces(conn: sqlite3.Connection, person_ids: list[int]) -> list[int]:
    """A one-file person: the best face of each file it was made from (person_files reason 'single'), because its
    folder may be a big mixed one that holds other people's faces."""
    out, seen = [], set()
    for pid in person_ids:
        for (fid,) in conn.execute("SELECT file_id FROM person_files WHERE person_id=? AND reason='single' ORDER BY file_id", (pid,)):
            face = conn.execute("SELECT id FROM faces WHERE file_id=? ORDER BY face_px DESC, det_score DESC, id LIMIT 1",
                                (fid,)).fetchone()
            if face is not None and fid not in seen:
                seen.add(fid)
                out.append(face[0])
    return out


def tag_units(conn: sqlite3.Connection, settings: Settings) -> list[Unit]:
    reps = settings.tags.look_reps
    units: list[Unit] = []
    files_of: dict[int, list[int]] = {}
    for r in conn.execute("SELECT file_id, person_id FROM person_files WHERE person_id IS NOT NULL AND combo_id IS NULL"
                          " ORDER BY file_id"):
        files_of.setdefault(resolve(conn, r[1]), []).append(r[0])
    numbered = [r[0] for r in conn.execute("SELECT id FROM persons WHERE merged_into IS NULL ORDER BY id")]
    singles = {r[0] for r in conn.execute("SELECT id FROM persons WHERE merged_into IS NULL AND single=1")}
    folders_of = numbered_folders(conn)
    for pid in numbered:
        folders = folders_of.get(pid, [])
        faces = _own_file_faces(conn, [pid])[:reps] if pid in singles else _rep_faces(conn, folders, reps)
        units.append(Unit(pid, folders[0] if folders else ("", ""), folders, faces, files_of.get(pid, [])))
    for c in candidates(conn):
        folders = list(c["folders"])
        files: list[int] = []
        for root, rel in folders:
            files += [r[0] for r in conn.execute(
                "SELECT m.file_id FROM people_members m JOIN people_folders pf ON pf.id = m.folder_id"
                " WHERE pf.root=? AND pf.rel_dir=? AND (m.in_majority=1 OR m.has_face=0) ORDER BY m.file_id",
                (root, rel))]
        units.append(Unit(None, c["key"], folders, _rep_faces(conn, folders, reps), files))
    return units
