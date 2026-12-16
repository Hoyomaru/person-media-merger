"""The faces good enough to compare, with unit-length features (the old pmm's people/source.py)."""

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from pmm_worker.analysis.store import FeatureStore
from pmm_worker.config import Faces
from pmm_worker.dims import FACE_DIM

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


def open_store(conn: sqlite3.Connection, data_dir: Path) -> FeatureStore:
    """The face feature store, read only (no writer lock: analyze may be writing it)."""
    return FeatureStore(conn, Path(data_dir) / "features" / "face", "face", FACE_DIM, read_only=True)


def load_faces(conn: sqlite3.Connection, store: FeatureStore, floor: Faces, file_ids: Iterable[int]) -> FaceSet:
    """The faces of `file_ids` that pass the floor, ordered by face id. A face whose feature row is missing from
    the store (not committed) is left out."""
    wanted = set(file_ids)
    if not wanted:
        return empty_faceset()
    keep = [
        r
        for r in conn.execute(
            "SELECT id, file_id, det_score, face_px, emb_shard, emb_row FROM faces"
            " WHERE det_score >= ? AND face_px >= ? AND (yaw IS NULL OR abs(yaw) <= ?)"
            " AND (blur IS NULL OR blur >= ?) AND emb_shard IS NOT NULL ORDER BY id",
            (floor.min_det_score, floor.min_face_px, floor.max_abs_yaw, floor.min_blur),
        )
        if r[1] in wanted
    ]
    if not keep:
        return empty_faceset()
    vecs, found = store.gather((r[4], r[5]) for r in keep)  # only the kept rows are read, never a whole shard
    idx = np.flatnonzero(found)
    if not len(idx):
        return empty_faceset()
    vecs = vecs[idx]
    keep = [keep[i] for i in idx]
    norms = np.linalg.norm(vecs, axis=1, keepdims=True)
    vecs /= np.where(norms > 0, norms, 1.0)
    quality = np.array([r[2] * min(r[3], QUALITY_FULL_PX) / QUALITY_FULL_PX for r in keep], np.float32)
    return FaceSet(np.array([r[0] for r in keep], np.int64), np.array([r[1] for r in keep], np.int64), quality, vecs)
