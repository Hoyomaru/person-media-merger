"""Grouping faces, and choosing a few representative faces (the old pmm's people/cluster.py)."""

import numpy as np

from pmm_worker.people.faces import FaceSet

_BLOCK = 512  # rows whose distances are made at once


def cosine_distances(vecs: np.ndarray) -> np.ndarray:
    """scipy's pdist(vecs, "cosine"): the distance of every two rows, in its order. By matrix products, several times
    faster."""
    v = np.asarray(vecs, np.float64)
    v = v / np.linalg.norm(v, axis=1, keepdims=True)
    n = len(v)
    out = np.empty(n * (n - 1) // 2)
    at = 0
    for a in range(0, n, _BLOCK):
        far = 1.0 - v[a : a + _BLOCK] @ v[a:].T
        for i, row in enumerate(far):
            rest = row[i + 1 :]
            out[at : at + len(rest)] = rest
            at += len(rest)
    return np.maximum(out, 0.0, out=out)


def group_faces(vecs: np.ndarray, sim: float) -> np.ndarray:
    """Average-linkage groups of unit vectors, cut where the cosine similarity falls below `sim`. Labels from 0."""
    n = len(vecs)
    if n <= 1:
        return np.zeros(n, np.int64)
    from scipy.cluster.hierarchy import fcluster, linkage  # ~0.3 s to import: only when grouping

    z = linkage(cosine_distances(vecs), method="average")
    labels = fcluster(z, t=1.0 - sim, criterion="distance")
    _, out = np.unique(labels, return_inverse=True)
    return out.astype(np.int64)


def condense_videos(faces: FaceSet, video_ids: set[int], per_person: int, sim: float) -> FaceSet:
    """In each video, keep at most `per_person` faces (best quality first) of each person seen in it, so one
    long video does not outweigh the rest of its folder. Image faces are kept as they are."""
    if len(faces) == 0:
        return faces
    keep: list[int] = []
    by_file: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        by_file.setdefault(fid, []).append(row)
    for fid, rows in by_file.items():
        if fid not in video_ids or len(rows) <= per_person:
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
