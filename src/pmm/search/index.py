"""The table the search compares with (spec 1c-3 3.2): the representative faces of every person, as the latest
`pmm people` run left them in people_reps. A folder of a fixed person counts for that person (numbered, or a
one-file person); the other folders are grouped by the 1b decisions into the people without a number yet.

Built once and replaced as a whole when a newer `pmm people` run exists, so a search that holds the old table
keeps working while the new one is made.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

import numpy as np

from pmm.config import Settings
from pmm.db import rows_in
from pmm.people.decisions import Persons
from pmm.people.source import FACE_DIM, FolderKey
from pmm.structure.persons import resolve
from pmm.tags.naming import folder_name

KIND_ORDER = {"person": 0, "single": 1, "candidate": 2}  # same score: numbered people first
MAX_TAGS = 6


@dataclass
class Candidate:
    kind: str  # "person" | "candidate" | "single"
    person_id: int | None
    key: FolderKey
    label: str
    score: float
    faces: list[int]  # up to 3 representative face ids, most alike first
    photos: int = 0
    videos: int = 0
    tags: list[str] = field(default_factory=list)  # display names of the look tags, at most MAX_TAGS


@dataclass
class _Unit:
    kind: str
    person_id: int | None
    key: FolderKey
    label: str
    face_ids: list[int] = field(default_factory=list)
    photos: int = 0
    videos: int = 0
    tags: list[str] = field(default_factory=list)


def _latest_run(conn: sqlite3.Connection) -> tuple:
    """What the table is made from: the latest pmm people run, and the people, their folders and the 1b
    decisions as they stand (numbering, memos, name tags, merges and decisions on the screens change them), and
    the latest pmm tags run (the live name tags of the people not decided yet) and the tags as they stand."""
    import hashlib

    persons = conn.execute(
        "SELECT group_concat(id || ':' || number || ':' || memo || ':' || single || ':' || COALESCE(merged_into, '')"
        " || ':' || COALESCE(name_tags, '-'),"
        " '|') FROM (SELECT * FROM persons ORDER BY id)").fetchone()[0] or ""
    return (conn.execute("SELECT MAX(id) FROM people_runs").fetchone()[0],
            hashlib.blake2b(persons.encode("utf-8"), digest_size=16).hexdigest(),
            tuple(conn.execute("SELECT COUNT(*), MAX(rowid), TOTAL(rowid) FROM person_folders").fetchone()),
            tuple(conn.execute("SELECT COUNT(*), MAX(id), MAX(decided_at) FROM people_decisions").fetchone()),
            conn.execute("SELECT MAX(id) FROM tag_runs").fetchone()[0],
            tuple(conn.execute("SELECT COUNT(*), MAX(rowid) FROM unit_tags").fetchone()))  # tags the owner hid go too


def _vectors(conn: sqlite3.Connection, store, face_ids: list[int]) -> tuple[np.ndarray, np.ndarray]:
    """(unit vectors, found mask) of the faces; only their rows are read from each shard."""
    where: dict[int, tuple[int, int]] = {}
    for fid, shard, row in rows_in(conn, "SELECT id, emb_shard, emb_row FROM faces WHERE id IN ({marks})", face_ids):
        if shard is not None:
            where[fid] = (shard, row)
    by_shard: dict[int, list[tuple[int, int]]] = {}
    for i, f in enumerate(face_ids):  # a face may stand for two units: every position is filled
        if f in where:
            by_shard.setdefault(where[f][0], []).append((i, where[f][1]))
    vecs = np.zeros((len(face_ids), FACE_DIM), np.float32)
    found = np.zeros(len(face_ids), bool)
    if store is not None:
        for sid, items in by_shard.items():
            got, ok = store.rows(sid, [r for _, r in items])
            idx = np.array([i for i, _ in items], np.int64)
            vecs[idx[ok]] = got[ok]
            found[idx[ok]] = True
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    vecs /= np.where(norms > 0, norms, 1.0)
    return vecs, found


def _look_names(conn: sqlite3.Connection, where: str, args: tuple) -> list[str]:
    """Display names of a unit's look tags, most likely first (a unit is a person, or the key of a candidate)."""
    return [r[0] for r in conn.execute(
        f"SELECT name FROM unit_tags WHERE kind='look' AND {where} ORDER BY value DESC, tag_id LIMIT {MAX_TAGS}", args)]


def _counts(conn: sqlite3.Connection, sql: str, args: tuple) -> tuple[int, int]:
    got = dict(conn.execute(sql, args).fetchall())
    return got.get("image", 0), got.get("video", 0)


class SearchIndex:
    def __init__(self, units: list[_Unit], vecs: np.ndarray, owner: np.ndarray, run_id: int | None):
        self.units, self.vecs, self.owner, self.run_id = units, vecs, owner, run_id

    @classmethod
    def load(cls, conn: sqlite3.Connection, store, settings: Settings) -> SearchIndex:
        run_id = _latest_run(conn)
        persons = Persons.load(conn)
        fixed: dict[FolderKey, int] = {}
        for pid, root, rel in conn.execute("SELECT person_id, root, rel_dir FROM person_folders").fetchall():
            fixed[(root, rel)] = resolve(conn, pid)
        units: dict[tuple, _Unit] = {}
        for root, rel, face_id in conn.execute(
                "SELECT f.root, f.rel_dir, r.face_id FROM people_reps r JOIN people_folders f ON f.id=r.folder_id"
                " ORDER BY f.root, f.rel_dir, r.face_id").fetchall():
            key = (root, rel)
            pid = fixed.get(key)
            if pid is None:
                pkey = persons.person_of(key)
                pid = next((fixed[k] for k in persons.folders_of(pkey) if k in fixed), None)
            ukey = ("p", pid) if pid is not None else ("c", persons.person_of(key))
            u = units.get(ukey)
            if u is None:
                if pid is not None:
                    p = conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone()
                    first = conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=? ORDER BY root,"
                                         " rel_dir", (pid,)).fetchone()
                    u = _Unit("single" if p["single"] else "person", pid, (first[0], first[1]) if first else key,
                              folder_name(conn, p, settings.tags.name_tags))
                    u.tags = _look_names(conn, "person_id=?", (pid,))
                    u.photos, u.videos = _counts(
                        conn, "SELECT f.kind, COUNT(*) FROM person_files pf JOIN files f ON f.id=pf.file_id"
                              " WHERE pf.person_id=? GROUP BY f.kind", (pid,))
                else:
                    first = min(persons.folders_of(ukey[1]))
                    u = _Unit("candidate", None, first, f"P— {root} / {rel.replace(chr(92), ' / ') or '（最上位）'}")
                    u.tags = _look_names(conn, "person_id IS NULL AND root=? AND rel_dir=?", ukey[1])
                    folders = persons.folders_of(ukey[1])
                    marks = ",".join("(?,?)" for _ in folders)
                    u.photos, u.videos = _counts(
                        conn, "SELECT f.kind, COUNT(*) FROM people_members m JOIN people_folders pf ON pf.id=m.folder_id"
                              f" JOIN files f ON f.id=m.file_id WHERE (pf.root, pf.rel_dir) IN (VALUES {marks})"
                              " GROUP BY f.kind", tuple(x for k in folders for x in k))
                units[ukey] = u
            u.face_ids.append(face_id)
        ordered = list(units.values())
        all_faces = [f for u in ordered for f in u.face_ids]
        vecs, found = _vectors(conn, store, all_faces)
        owner = np.concatenate([np.full(len(u.face_ids), i, np.int64) for i, u in enumerate(ordered)]) \
            if ordered else np.zeros(0, np.int64)
        keep = np.flatnonzero(found)
        face_arr = np.array(all_faces, np.int64)
        idx = cls(ordered, vecs[keep], owner[keep], run_id)
        idx.face_ids = face_arr[keep]
        return idx

    def stale(self, conn: sqlite3.Connection) -> bool:
        return _latest_run(conn) != self.run_id

    def query(self, vecs: np.ndarray, top_k: int, floor: float) -> list[Candidate]:
        """Each unit's score is the highest similarity between a given face and one of its representatives."""
        if not len(self.vecs) or not len(vecs):
            return []
        sims = (np.asarray(vecs, np.float32) @ self.vecs.T).max(0)
        best: dict[int, float] = {}
        for s, u in zip(sims.tolist(), self.owner.tolist(), strict=True):
            if s > best.get(u, -2.0):
                best[u] = s
        out = []
        for u, score in best.items():
            if score < floor:
                continue
            unit = self.units[u]
            rows = np.flatnonzero(self.owner == u)
            rows = rows[np.argsort(-sims[rows], kind="stable")][:3]
            out.append(Candidate(unit.kind, unit.person_id, unit.key, unit.label, float(score),
                                 [int(self.face_ids[r]) for r in rows], unit.photos, unit.videos, list(unit.tags)))
        out.sort(key=lambda c: (-c.score, KIND_ORDER[c.kind], c.label))
        return out[:top_k]
