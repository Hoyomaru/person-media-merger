"""The pictures and video frames with their scene vectors (SigLIP2), to compare files by the place and the clothes."""

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from pmm_worker.people.faces import found_rows, open_store, unit_rows

KIND = "siglip2"


@dataclass(frozen=True)
class SceneSet:
    frame_ids: np.ndarray  # int64 [n]
    file_ids: np.ndarray  # int64 [n]
    vecs: np.ndarray  # float32 [n, KIND_DIMS[KIND]], unit rows

    def __len__(self) -> int:
        return len(self.frame_ids)


def load_scenes(conn: sqlite3.Connection, data_dir: Path, file_ids: Collection[int]) -> SceneSet:
    """The pictures and frames of `file_ids`, ordered by frame id. One whose vector is missing (not made yet, not
    committed) is left out."""
    keep = [
        r
        for r in conn.execute(
            "SELECT p.file_id, p.id, v.shard, v.row FROM frame_vecs v JOIN frames p ON p.id = v.frame_id"
            " WHERE v.kind = ? ORDER BY p.id",
            (KIND,),
        )
        if r[0] in file_ids
    ]
    with open_store(conn, data_dir, KIND) as store:
        vecs, found = store.gather((r[2], r[3]) for r in keep)
    return SceneSet(
        np.array([r[1] for r in keep], np.int64)[found],
        np.array([r[0] for r in keep], np.int64)[found],
        unit_rows(found_rows(vecs, found)),
    )
