"""Stage 1b inputs: which files take part, which folder each is in, and the faces good enough to compare.

Reads the database and the face feature files only; the NAS is never touched.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import numpy as np

from pmm.config import PeopleSettings
from pmm.db import rows_in
from pmm.dims import FACE_DIM

FolderKey = tuple[str, str]  # (root name, folder path relative to the root, "\\"-separated; "" at the top)


def folder_of(rel_path: str) -> str:
    rel = rel_path.replace("/", "\\")
    i = rel.rfind("\\")
    return rel[:i] if i >= 0 else ""


@dataclass(frozen=True)
class Target:
    file_id: int
    folder: FolderKey
    kind: str
    fp: str | None


@dataclass(frozen=True)
class FaceSet:
    face_ids: np.ndarray  # int64 [n]
    file_ids: np.ndarray  # int64 [n]
    quality: np.ndarray  # float32 [n]
    vecs: np.ndarray  # float32 [n, 512], unit rows

    def __len__(self) -> int:
        return len(self.face_ids)

    def take(self, rows) -> FaceSet:
        rows = np.asarray(rows, dtype=np.int64)
        return FaceSet(self.face_ids[rows], self.file_ids[rows], self.quality[rows], self.vecs[rows])


def empty_faceset() -> FaceSet:
    return FaceSet(np.zeros(0, np.int64), np.zeros(0, np.int64), np.zeros(0, np.float32),
                   np.zeros((0, FACE_DIM), np.float32))


def retreated_ids(conn: sqlite3.Connection, only: set[int] | None = None) -> set[int]:
    """Files already retreated (a done op of a retreat batch) or decided to be retreated (a decided dup group).
    `only`: which of these files are (a few files are read by the dup_members file index)."""
    # a person move (stage 1c) only changes where a file is: it is not a retreat
    ops = ("SELECT DISTINCT o.file_id FROM move_ops o JOIN batches b ON b.id=o.batch_id"
           " WHERE o.state='done' AND b.kind!='person_move'")
    dups = ("SELECT m.file_id FROM dup_members m JOIN dup_groups g ON g.id=m.group_id"
            " WHERE g.status='decided' AND m.role='retreat'")
    if only is None:
        return {r[0] for r in conn.execute(ops)} | {r[0] for r in conn.execute(dups)}
    gone: set[int] = set()
    ids = sorted({int(f) for f in only})
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        q = f" AND {{}}.file_id IN ({','.join('?' * len(chunk))})"
        gone |= {r[0] for r in conn.execute(ops + q.format("o"), chunk)}
        gone |= {r[0] for r in conn.execute(dups + q.format("m"), chunk)}
    return gone


def load_targets(conn: sqlite3.Connection) -> list[Target]:
    """Present, analysed images and videos, less those already retreated and those decided to be retreated."""
    gone = retreated_ids(conn)
    out = []
    for fid, root, rel, kind, fp in conn.execute(
            "SELECT id, root, rel_path, kind, fp FROM files WHERE present=1 AND analysis_state='done'"
            " AND kind IN ('image','video') ORDER BY id"):
        if fid not in gone:
            out.append(Target(fid, (root, folder_of(rel)), kind, fp))
    return out


def load_faces(conn: sqlite3.Connection, store, settings: PeopleSettings, file_ids: set[int]) -> FaceSet:
    """Faces of `file_ids` that pass the quality floor, with unit-length features. No store: no faces."""
    if store is None or not file_ids:
        return empty_faceset()
    keep = [r for r in conn.execute(
        "SELECT id, file_id, det_score, face_px, emb_shard, emb_row FROM faces"
        " WHERE det_score >= ? AND face_px >= ? AND (yaw IS NULL OR abs(yaw) <= ?) AND (blur IS NULL OR blur >= ?)"
        " AND emb_shard IS NOT NULL ORDER BY id",
        (settings.min_det_score, settings.min_face_px, settings.max_abs_yaw, settings.min_blur),
    ) if r[1] in file_ids]
    if not keep:
        return empty_faceset()
    vecs, found = store.gather((r[4], r[5]) for r in keep)  # only the kept rows are read, never a whole shard
    idx = np.flatnonzero(found)
    if not len(idx):
        return empty_faceset()
    vecs = vecs[idx] if len(idx) < len(keep) else vecs
    keep = [keep[i] for i in idx]
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    vecs /= np.where(norms > 0, norms, 1.0)
    quality = np.array([r[2] * min(r[3], 160.0) / 160.0 for r in keep], np.float32)
    return FaceSet(np.array([r[0] for r in keep], np.int64), np.array([r[1] for r in keep], np.int64), quality, vecs)


def usable_face_files(conn: sqlite3.Connection, settings: PeopleSettings, ids: set[int] | None = None) -> set[int]:
    """Files with at least one face good enough to compare (the floor of load_faces, without the store). `ids`:
    of these files only (read through the faces' file index)."""
    sql = ("SELECT DISTINCT file_id FROM faces WHERE det_score >= ? AND face_px >= ? AND (yaw IS NULL OR abs(yaw) <= ?)"
           " AND (blur IS NULL OR blur >= ?) AND emb_shard IS NOT NULL")
    floor = (settings.min_det_score, settings.min_face_px, settings.max_abs_yaw, settings.min_blur)
    if ids is None:
        return {r[0] for r in conn.execute(sql, floor)}
    return {r[0] for r in rows_in(conn, sql + " AND file_id IN ({marks})", sorted(ids), before=tuple(floor))}


def face_stats(conn: sqlite3.Connection) -> dict[str, float | int]:
    """Numbers only: how many faces, how many files have one, and percentiles of the quality measures."""
    out: dict[str, float | int] = {
        "faces": conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0],
        "files_with_faces": conn.execute("SELECT COUNT(DISTINCT file_id) FROM faces").fetchone()[0],
    }
    for col, expr in (("det_score", "det_score"), ("face_px", "face_px"), ("blur", "blur"), ("abs_yaw", "abs(yaw)")):
        vals = np.array([r[0] for r in conn.execute(f"SELECT {expr} FROM faces WHERE {expr} IS NOT NULL")], float)
        for p in (5, 25, 50, 75, 95):
            out[f"{col}_p{p}"] = float(np.percentile(vals, p)) if len(vals) else 0.0
    return out
