"""The coarse step of the frame-grab search (the old pmm's framegrab/coarse.py, with DINOv3 for DINOv2): for each
image, the video frames whose DINOv3 vector is nearest its own. Unit-length vectors, so the likeness is the cosine.

Only reads the DB and the feature store. A frame whose vector is missing (not made, not committed) is left out."""

import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from pmm_worker.knn import top_k
from pmm_worker.people.faces import found_rows, open_store, unit_rows

KIND = "dinov3"

# an image to check: present, analysed, with its picture's vector, not matched yet and not checked with DINOv3 as it is
# now (the old pmm's checks are 'dino': checked again, M4 plan). A match of an image overwritten since (it was checked
# with another fp) says nothing about the one there now
TO_CHECK = (
    "SELECT f.id FROM files f JOIN frames p ON p.file_id = f.id AND p.idx = 0"
    " JOIN frame_vecs v ON v.frame_id = p.id AND v.kind = 'dinov3'"
    " WHERE f.kind = 'image' AND f.present = 1 AND f.analysis_state = 'done'"
    " AND (NOT EXISTS (SELECT 1 FROM framegrab_matches m WHERE m.image_id = f.id)"
    "  OR EXISTS (SELECT 1 FROM framegrab_checked c WHERE c.image_id = f.id AND c.fp IS NOT NULL AND c.fp IS NOT f.fp))"
    " AND NOT EXISTS (SELECT 1 FROM framegrab_checked c WHERE c.image_id = f.id AND c.kind = 'dinov3' AND c.fp IS f.fp)"
    " ORDER BY f.id"
)


@dataclass(frozen=True)
class Frames:
    """Video frames (or pictures) with their DINOv3 vectors, ordered by frame id."""

    file_ids: np.ndarray  # int64 [n]
    pts: np.ndarray  # float64 [n], seconds (0 for a picture or an unknown time)
    vecs: np.ndarray  # float32 [n, 768], unit rows

    def __len__(self) -> int:
        return len(self.file_ids)


def _load(conn: sqlite3.Connection, data_dir: Path, rows: list[tuple]) -> Frames:
    """rows: (file id, pts, shard, row)."""
    with open_store(conn, data_dir, KIND) as store:
        vecs, found = store.gather((r[2], r[3]) for r in rows)
    return Frames(
        np.array([r[0] for r in rows], np.int64)[found],
        np.array([0.0 if r[1] is None else float(r[1]) for r in rows], np.float64)[found],
        unit_rows(found_rows(vecs, found)),
    )


def video_frames(conn: sqlite3.Connection, data_dir: Path) -> Frames:
    """Every frame of the present, analysed videos."""
    return _load(
        conn,
        data_dir,
        conn.execute(
            "SELECT f.id, p.pts, v.shard, v.row FROM files f JOIN frames p ON p.file_id = f.id"
            " JOIN frame_vecs v ON v.frame_id = p.id AND v.kind = 'dinov3'"
            " WHERE f.kind = 'video' AND f.present = 1 AND f.analysis_state = 'done' ORDER BY p.id"
        ).fetchall(),
    )


def pictures(conn: sqlite3.Connection, data_dir: Path, image_ids: Collection[int]) -> Frames:
    """The pictures of `image_ids` (their one frame)."""
    wanted = set(image_ids)
    return _load(
        conn,
        data_dir,
        [
            r
            for r in conn.execute(
                "SELECT f.id, p.pts, v.shard, v.row FROM files f JOIN frames p ON p.file_id = f.id AND p.idx = 0"
                " JOIN frame_vecs v ON v.frame_id = p.id AND v.kind = 'dinov3'"
                " WHERE f.kind = 'image' ORDER BY p.id"
            )
            if r[0] in wanted
        ],
    )


def images_to_check(conn: sqlite3.Connection) -> list[int]:
    return [r[0] for r in conn.execute(TO_CHECK)]


def nearest(
    images: Frames,
    frames: Frames,
    k: int,
    use_gpu: bool,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """For each picture, the k nearest video frames, best first: (likeness float32 [n, k], frame row int64 [n, k];
    -inf / -1 where there are fewer frames)."""
    if not len(images) or not len(frames):
        return np.full((len(images), k), -np.inf, np.float32), np.full((len(images), k), -1, np.int64)
    return top_k(images.vecs, frames.vecs, k, use_gpu=use_gpu, progress=progress)
