"""Grouping faces inside one video or one folder, and choosing a few representative faces."""
from __future__ import annotations

import numpy as np

from pmm.people.source import FaceSet


def group_faces(vecs: np.ndarray, sim: float) -> np.ndarray:
    """Average-linkage groups of unit vectors, cut where the cosine similarity falls below `sim`. Labels from 0."""
    n = len(vecs)
    if n == 0:
        return np.zeros(0, np.int64)
    if n == 1:
        return np.zeros(1, np.int64)
    # scipy costs ~0.3 s to import; the web server reaches this module but rarely groups faces
    from scipy.cluster.hierarchy import fcluster, linkage

    z = linkage(np.asarray(vecs, np.float64), method="average", metric="cosine")
    labels = fcluster(z, t=1.0 - sim, criterion="distance")
    _, out = np.unique(labels, return_inverse=True)
    return out.astype(np.int64)


def condense_videos(faces: FaceSet, kinds: dict[int, str], per_person: int, sim: float) -> FaceSet:
    """In each video, keep at most `per_person` faces (best quality first) of each person seen in it, so one
    long video does not outweigh the rest of its folder. Image faces are kept as they are."""
    if len(faces) == 0:
        return faces
    keep: list[int] = []
    by_file: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        by_file.setdefault(fid, []).append(row)
    for fid, rows in by_file.items():
        if kinds.get(fid) != "video" or len(rows) <= per_person:
            keep += rows
            continue
        labels = group_faces(faces.vecs[rows], sim)
        for lab in np.unique(labels):
            members = [rows[i] for i in np.flatnonzero(labels == lab)]
            members.sort(key=lambda r: -faces.quality[r])
            keep += members[:per_person]
    return faces.take(sorted(keep))


def pick_reps(vecs: np.ndarray, quality: np.ndarray, file_ids: np.ndarray, n: int) -> list[int]:
    """Up to n rows, one per file: the best-quality row first, then each time the row least like those chosen."""
    if len(vecs) == 0 or n < 1:
        return []
    order = sorted(range(len(vecs)), key=lambda r: -float(quality[r]))
    chosen = [order[0]]
    used = {int(file_ids[order[0]])}
    best = vecs @ vecs[order[0]]  # each row's highest similarity to the chosen rows
    while len(chosen) < n:
        cand = [r for r in order if int(file_ids[r]) not in used]
        if not cand:
            break
        r = min(cand, key=lambda c: (float(best[c]), -float(quality[c])))
        chosen.append(r)
        used.add(int(file_ids[r]))
        best = np.maximum(best, vecs @ vecs[r])
    return chosen
