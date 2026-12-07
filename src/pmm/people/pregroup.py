"""Stage 2: group Pre faces across folders (spec 2026-11-21-lumps-design 8, the owner's choice of 2026-11-21).

1. Each face, in order, joins the group whose mean face is the most alike when at least `sim` alike, and the
   mean is updated; otherwise it starts a new group.
2. Every face is moved to its most alike mean, three times (a face below `sim` stays where it is).
3. Groups whose mean faces are at least `join` alike are joined once, by union-find (the means are not made
   again).
4. A joined group holding more than `max_group` files is not joined after all: its groups from step 2 stay.

No n x n table: the work is faces x groups, in blocks.
"""
from __future__ import annotations

import numpy as np

ROUNDS = 3
BLOCK = 2048


def _leader(v: np.ndarray, sim: float) -> tuple[np.ndarray, np.ndarray]:
    """Step 1. Returns (labels, sums of the group's faces)."""
    n, dim = v.shape
    cap = 1024
    means = np.zeros((cap, dim), np.float32)
    sums = np.zeros((cap, dim), np.float64)
    k = 0
    labels = np.empty(n, np.int64)
    for i in range(n):
        x = v[i]
        if k:
            s = means[:k] @ x
            j = int(s.argmax())
            if s[j] >= sim:
                labels[i] = j
                sums[j] += x
                norm = np.linalg.norm(sums[j])
                means[j] = sums[j] / norm if norm > 0 else x
                continue
        if k == cap:
            cap *= 2
            means = np.concatenate([means, np.zeros_like(means)])
            sums = np.concatenate([sums, np.zeros_like(sums)])
        means[k] = x
        sums[k] = x
        labels[i] = k
        k += 1
    return labels, sums[:k]


def _means(v: np.ndarray, labels: np.ndarray, k: int, old: np.ndarray) -> np.ndarray:
    """Unit mean face per group; a group left empty keeps its old mean (it simply attracts nobody new)."""
    sums = np.zeros((k, v.shape[1]), np.float64)
    np.add.at(sums, labels, v)
    norms = np.linalg.norm(sums, axis=1, keepdims=True)
    out = np.where(norms > 0, sums / np.where(norms > 0, norms, 1.0), old)
    return out.astype(np.float32)


def _refine(v: np.ndarray, labels: np.ndarray, sums: np.ndarray, sim: float) -> tuple[np.ndarray, np.ndarray]:
    """Step 2."""
    k = len(sums)
    norms = np.linalg.norm(sums, axis=1, keepdims=True)
    means = (sums / np.where(norms > 0, norms, 1.0)).astype(np.float32)
    for _ in range(ROUNDS):
        new = labels.copy()
        for a in range(0, len(v), BLOCK):
            s = v[a:a + BLOCK] @ means.T
            j = s.argmax(1)
            ok = s[np.arange(len(j)), j] >= sim
            new[a:a + BLOCK] = np.where(ok, j, labels[a:a + BLOCK])
        labels = new
        means = _means(v, labels, k, means)
    return labels, means


def _join(labels: np.ndarray, means: np.ndarray, join: float) -> np.ndarray:
    """Step 3: union-find over groups whose means are at least `join` alike (only groups that hold faces)."""
    used = np.unique(labels)
    m = means[used]
    parent = np.arange(len(used))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for a in range(0, len(m), BLOCK):
        s = m[a:a + BLOCK] @ m.T
        rows, cols = np.nonzero(s >= join)
        for i, j in zip((rows + a).tolist(), cols.tolist(), strict=True):
            if i < j:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[max(ri, rj)] = min(ri, rj)
    root_of = np.array([find(i) for i in range(len(used))], np.int64)
    pos = np.searchsorted(used, labels)
    return root_of[pos]


def _dense(labels: np.ndarray) -> np.ndarray:
    return np.unique(labels, return_inverse=True)[1].astype(np.int64)


def _sizes(labels: np.ndarray, owners: np.ndarray) -> np.ndarray:
    """Distinct owners (files) per group."""
    pairs = np.unique(np.stack([labels, owners], axis=1), axis=0)
    return np.bincount(pairs[:, 0], minlength=int(labels.max()) + 1)


def group_pre(vecs: np.ndarray, sim: float, join: float, max_group: int,
              owners: np.ndarray | None = None) -> np.ndarray:
    """Group number (dense, from 0) of each unit face vector. owners: the file of each vector (default: each
    vector its own file). A joined group holding more than `max_group` files is not joined: its groups before
    joining stay (on the real Pre, joining chained thousands of folders into one group; 2026-11-21)."""
    v = np.asarray(vecs, np.float32)
    if len(v) == 0:
        return np.zeros(0, np.int64)
    labels, sums = _leader(v, sim)
    labels, means = _refine(v, labels, sums, sim)
    before = _dense(labels)
    joined = _dense(_join(labels, means, join))
    if max_group <= 0:
        return joined
    own = np.arange(len(v), dtype=np.int64) if owners is None else np.asarray(owners, np.int64)
    big = np.flatnonzero(_sizes(joined, own) > max_group)
    if not len(big):
        return joined
    undo = np.isin(joined, big)
    return _dense(np.where(undo, int(joined.max()) + 1 + before, joined))
