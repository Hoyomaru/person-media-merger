"""The faces good enough to compare, with unit-length features (the old pmm's people/source.py).

The one place that says whose vectors are compared: `face_kind` (meta.face_model). `load_faces` reads the vectors of the
store's own kind."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from pmm_worker import db
from pmm_worker.analysis.store import BLOCK_ROWS, FeatureStore
from pmm_worker.config import Faces
from pmm_worker.dims import FACE_DIM, KIND_DIMS

# a face's quality: its detection score, scaled down for faces smaller than this many pixels
QUALITY_FULL_PX = 160.0


@dataclass(frozen=True)
class FaceSet:
    face_ids: np.ndarray  # int64 [n]
    file_ids: np.ndarray  # int64 [n]
    quality: np.ndarray  # float32 [n]
    vecs: np.ndarray  # float32 [n, FACE_DIM], unit rows

    def __len__(self) -> int:
        return len(self.face_ids)

    def take(self, rows) -> FaceSet:
        rows = np.asarray(rows, dtype=np.int64)
        return FaceSet(self.face_ids[rows], self.file_ids[rows], self.quality[rows], self.vecs[rows])


def empty_faceset() -> FaceSet:
    return FaceSet(
        np.zeros(0, np.int64), np.zeros(0, np.int64), np.zeros(0, np.float32), np.zeros((0, FACE_DIM), np.float32)
    )


def face_kind(conn: sqlite3.Connection) -> str:
    """The kind of the face vectors the candidates are made from now: those of meta.face_model."""
    return db.face_model(conn)


def open_store(conn: sqlite3.Connection, data_dir: Path, kind: str) -> FeatureStore:
    """The feature store of `kind` (dims.KIND_DIMS), read only (no writer lock: analyze may be writing it)."""
    return FeatureStore(conn, Path(data_dir) / "features" / kind, kind, KIND_DIMS[kind], read_only=True)


def unit_rows(vecs: np.ndarray) -> np.ndarray:
    """The rows scaled to length 1, in place (a zero row stays zero); a block at a time, as the norms need a copy."""
    for i in range(0, len(vecs), BLOCK_ROWS):
        block = vecs[i : i + BLOCK_ROWS]
        norms = np.linalg.norm(block, axis=1, keepdims=True)
        block /= np.where(norms > 0, norms, 1.0)
    return vecs


def found_rows(vecs: np.ndarray, found: np.ndarray) -> np.ndarray:
    """`vecs[found]` (what FeatureStore.gather gives), without a copy of them all when nothing is missing."""
    return vecs if found.all() else vecs[found]


def load_faces(conn: sqlite3.Connection, store: FeatureStore, floor: Faces, file_ids: Iterable[int]) -> FaceSet:
    """The faces of `file_ids` that pass the floor, ordered by face id, with the vectors of the store's kind. A face
    whose feature row is missing from the store (not made, not committed) is left out."""
    wanted = set(file_ids)
    if not wanted:
        return empty_faceset()
    keep = [
        r
        for r in conn.execute(
            "SELECT f.id, f.file_id, f.det_score, f.face_px, v.shard, v.row FROM faces f"
            " JOIN face_vecs v ON v.face_id = f.id AND v.kind = ?"
            " WHERE f.det_score >= ? AND f.face_px >= ? AND (f.yaw IS NULL OR abs(f.yaw) <= ?)"
            " AND (f.blur IS NULL OR f.blur >= ?) ORDER BY f.id",
            (store.kind, floor.min_det_score, floor.min_face_px, floor.max_abs_yaw, floor.min_blur),
        )
        if r[1] in wanted
    ]
    if not keep:
        return empty_faceset()
    vecs, found = store.gather((r[4], r[5]) for r in keep)  # only the kept rows are read, never a whole shard
    idx = np.flatnonzero(found)
    if not len(idx):
        return empty_faceset()
    vecs = unit_rows(found_rows(vecs, found))
    keep = [keep[i] for i in idx]
    quality = np.array([r[2] * min(r[3], QUALITY_FULL_PX) / QUALITY_FULL_PX for r in keep], np.float32)
    return FaceSet(np.array([r[0] for r in keep], np.int64), np.array([r[1] for r in keep], np.int64), quality, vecs)
