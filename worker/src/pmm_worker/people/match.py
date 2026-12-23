"""Per file to sort, the persons its faces are nearest (the old pmm's lookup/match.py). Pure. `file_top_people` goes by
the most alike pair, and serves whole pictures and frames too (scene candidates): a "face" is then a picture or a frame.
`file_people_by_points` is for faces: it also weighs how far a person is ahead of the next one."""

from collections.abc import Callable, Collection

import numpy as np

from pmm_worker.knn import top_k

# The points of a person for a file (`points`), measured on the owner's files on 2026-12-23 (design doc 4.3).
FACES_PER_VOTE = 5  # a file's likeness to a person is the mean of its best faces: one of each 5 it has, rounded up
MAX_VOTES = 12  # and at most this many
FAR = 0.25  # the likeness taken for a face the person is not among the nearest of, and for a next person who is not there
# taken off the points, so that `[lookup] mid` and `high` keep their places on the scale: a video has many faces, and so
# more chances of looking like somebody by accident
PICTURE_OFF = 0.07
VIDEO_OFF = 0.052

# file id -> (person index, likeness or points, query row, reference row), best first
TopPeople = dict[int, list[tuple[int, float, int, int]]]


def _nearest(
    q_vecs: np.ndarray,
    ref_vecs: np.ndarray,
    ref_person: np.ndarray,
    k: int,
    use_gpu: bool,
    progress: Callable[[int, int], None] | None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Each query row's `k` nearest reference rows, best first: likeness, reference row, person (-1: none)."""
    sims, idx = top_k(q_vecs, ref_vecs, min(k, len(ref_vecs)), use_gpu, rescore_on_gpu=True, progress=progress)
    return sims, idx, np.where(idx >= 0, np.asarray(ref_person, np.int64)[np.maximum(idx, 0)], -1)


def _best_per_person(person: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(row, column) of each row's best neighbour of each person: the rows are best first, so the first column a
    person appears in."""
    order = np.argsort(person, axis=1, kind="stable")
    ps = np.take_along_axis(person, order, 1)
    first = np.ones_like(ps, bool)
    first[:, 1:] = ps[:, 1:] != ps[:, :-1]
    first &= ps >= 0
    row, col = np.nonzero(first)
    return row, order[row, col]


def _not_in(pairs: Collection[tuple[int, int]], files: np.ndarray, persons: np.ndarray) -> np.ndarray:
    out = set(pairs)
    return np.array([fp not in out for fp in zip(files.tolist(), persons.tolist(), strict=True)], bool)


def file_top_people(
    q_vecs: np.ndarray,
    q_file_ids: np.ndarray,
    ref_vecs: np.ndarray,
    ref_person: np.ndarray,
    top: int = 3,
    k: int = 64,
    use_gpu: bool = False,
    exclude: Collection[tuple[int, int]] = (),
    progress: Callable[[int, int], None] | None = None,
) -> TopPeople:
    """File id -> (person index, likeness, query row, reference row), most alike first, at most `top`; the rows are
    those of the most alike pair of faces (row numbers of the arrays passed in). A person's likeness for a file: the
    highest likeness of any of the file's faces to any of the person's faces among that face's `k` nearest
    reference faces (unit vectors). `exclude`: (file id, person index) pairs left out before the top are taken. No
    reference or no query: {}. A tie keeps the earlier query row (then the nearer neighbour), and persons of one
    likeness go by index."""
    if not len(ref_vecs) or not len(q_vecs):
        return {}
    sims, idx, person = _nearest(q_vecs, ref_vecs, ref_person, k, use_gpu, progress)
    row, col = _best_per_person(person)
    if not len(row):
        return {}
    p, s, r = person[row, col], sims[row, col], idx[row, col]
    files, f = np.unique(np.asarray(q_file_ids, np.int64)[row], return_inverse=True)
    # each (file, person): its best pair (ties: the earlier query row)
    key = f.astype(np.int64) * (int(p.max()) + 1) + p
    o = np.lexsort((row, -s, key))
    keep = o[np.r_[True, key[o][1:] != key[o][:-1]]]
    if exclude:
        keep = keep[_not_in(exclude, files[f[keep]], p[keep])]
        if not len(keep):
            return {}
    # each file: its `top` persons, most alike first (ties: the lower person index)
    o = keep[np.lexsort((p[keep], -s[keep], f[keep]))]
    return _top(files[f[o]], p[o], s[o], row[o], r[o], top)


def _top(files: np.ndarray, p: np.ndarray, s: np.ndarray, q: np.ndarray, r: np.ndarray, top: int) -> TopPeople:
    """The first `top` rows of each file (the rows are in the order of the files, each file's best first)."""
    keep = np.arange(len(files)) - np.searchsorted(files, files) < top
    out: TopPeople = {}
    for fi, pi, si, qi, ri in zip(*(a[keep].tolist() for a in (files, p, s, q, r)), strict=True):
        out.setdefault(fi, []).append((pi, si, qi, ri))
    return out


def file_people_by_points(
    q_vecs: np.ndarray,
    q_file_ids: np.ndarray,
    ref_vecs: np.ndarray,
    ref_person: np.ndarray,
    videos: Collection[int],
    top: int = 3,
    k: int = 64,
    use_gpu: bool = False,
    exclude: Collection[tuple[int, int]] = (),
    leave_out: Collection[tuple[int, int]] = (),
) -> TopPeople:
    """As `file_top_people` (the rows are still the most alike pair's), but with each person's `points`. `videos`: the
    file ids that are videos. `exclude`: pairs the file is known not to be, left out before the points are given;
    `leave_out`: left out after, so they still count as the next person of the others."""
    if not len(ref_vecs) or not len(q_vecs):
        return {}
    sims, idx, person = _nearest(q_vecs, ref_vecs, ref_person, k, use_gpu, None)
    files, p, pts, row, col = points(sims, person, q_file_ids, videos, exclude)
    if leave_out and len(files):
        keep = _not_in(leave_out, files, p)
        files, p, pts, row, col = files[keep], p[keep], pts[keep], row[keep], col[keep]
    return _top(files, p, pts, row, idx[row, col], top)


def points(
    sims: np.ndarray,
    person: np.ndarray,
    q_file_ids: np.ndarray,
    videos: Collection[int],
    exclude: Collection[tuple[int, int]] = (),
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(file id, person, points, row, column of the most alike pair) of every person found for every file, in the order
    of the files, each file's best first (ties: the lower person). `sims`, `person`: each face's nearest reference
    faces, best first, and whose they are (-1: none).

    The likeness of a file to a person is the mean over the best of its faces (`FACES_PER_VOTE`), so that one frame of
    a video is not enough. The first person's points are that likeness, plus how far it is above the next person's, less
    `PICTURE_OFF` or `VIDEO_OFF`; from 0 to 1. Somebody not registered looks a little like several persons, somebody
    registered like one. The others' points are their likeness, but never more than the first's: when the first is not
    sure enough to be a candidate, nobody is."""
    row, col = _best_per_person(person)
    all_files, f_of, n_faces = np.unique(np.asarray(q_file_ids, np.int64), return_inverse=True, return_counts=True)
    f, p, s = f_of[row], person[row, col], sims[row, col].astype(np.float64)
    if exclude and len(row):
        keep = _not_in(exclude, all_files[f], p)
        row, col, f, p, s = row[keep], col[keep], f[keep], p[keep], s[keep]
    if not len(row):
        none = np.zeros(0, np.int64)
        return none, none, np.zeros(0), none, none
    # each (file, person): its faces, most alike first (ties: the earlier query row)
    o = np.lexsort((row, -s, p, f))
    f, p, s = f[o], p[o], s[o]
    start = np.flatnonzero(np.r_[True, (f[1:] != f[:-1]) | (p[1:] != p[:-1])])
    n = np.diff(np.r_[start, len(o)])
    f, p, best = f[start], p[start], o[start]
    votes = np.minimum((n_faces[f] + FACES_PER_VOTE - 1) // FACES_PER_VOTE, MAX_VOTES)
    counted = np.arange(len(o)) - np.repeat(start, n) < np.repeat(votes, n)
    like = (np.add.reduceat(np.where(counted, s, 0.0), start) + (votes - np.minimum(n, votes)) * FAR) / votes
    # each file: its persons, most alike first
    o = np.lexsort((p, -like, f))
    f, p, like, best = f[o], p[o], like[o], best[o]
    start = np.flatnonzero(np.r_[True, f[1:] != f[:-1]])
    n = np.diff(np.r_[start, len(f)])
    files = all_files[f]
    off = np.where(np.isin(files[start], np.fromiter(videos, np.int64)), VIDEO_OFF, PICTURE_OFF)
    follower = np.where(n > 1, like[np.minimum(start + 1, len(f) - 1)], FAR)
    first = like[start] + (like[start] - follower) - off
    pts = np.minimum(like, np.repeat(first, n))
    pts[start] = first
    return files, p, np.clip(pts, 0.0, 1.0), row[best], col[best]
