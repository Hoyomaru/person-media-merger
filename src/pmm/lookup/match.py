"""Per Pre file, the people of the person roots its faces are nearest (spec 2026-11-23-pre-lookup 5.1). Pure."""
from __future__ import annotations

import numpy as np

from pmm.people.score import top_k


def file_top_people(q_vecs: np.ndarray, q_file_ids: np.ndarray, ref_vecs: np.ndarray, ref_person: np.ndarray,
                    top: int = 3, k: int = 64, use_gpu: bool = False) -> dict[int, list[tuple[int, float, int, int]]]:
    """File id -> (person index, likeness, query row, reference row), most alike first, at most `top`; the rows are
    those of the most alike pair of faces (row numbers of the arrays passed in). A person's likeness for a file: the
    highest likeness of any of the file's faces to any of the person's faces among that face's `k` nearest
    reference faces (unit vectors). No reference or no query: {}. A tie keeps the earlier query row (then the
    nearer neighbour), and people of one likeness go by index."""
    if not len(ref_vecs) or not len(q_vecs):
        return {}
    sims, idx = top_k(q_vecs, ref_vecs, min(k, len(ref_vecs)), use_gpu, rescore_on_gpu=True)
    # numpy instead of a loop over every (face, neighbour) pair (2026-11-30: the loop was 9 s of pmm lookup)
    ref_person = np.asarray(ref_person, np.int64)
    person = np.where(idx >= 0, ref_person[np.maximum(idx, 0)], -1)
    # each face's best neighbour per person: the row is best first, so the first column a person appears in
    order = np.argsort(person, axis=1, kind="stable")
    ps = np.take_along_axis(person, order, 1)
    first = np.ones_like(ps, bool)
    first[:, 1:] = ps[:, 1:] != ps[:, :-1]
    first &= ps >= 0
    row, col = np.nonzero(first)
    if not len(row):
        return {}
    col = order[row, col]
    p, s, r = person[row, col], sims[row, col], idx[row, col]
    files, f = np.unique(np.asarray(q_file_ids, np.int64)[row], return_inverse=True)
    # each (file, person): its best pair (ties: the earlier query row)
    key = f.astype(np.int64) * (int(p.max()) + 1) + p
    o = np.lexsort((row, -s, key))
    keep = o[np.r_[True, key[o][1:] != key[o][:-1]]]
    # each file: its `top` people, most alike first (ties: the lower person index)
    o = keep[np.lexsort((p[keep], -s[keep], f[keep]))]
    fo = f[o]
    rank = np.arange(len(o)) - np.searchsorted(fo, fo)
    o = o[rank < top]
    out: dict[int, list[tuple[int, float, int, int]]] = {}
    for fi, pi, si, qi, ri in zip(files[f[o]].tolist(), p[o].tolist(), s[o].tolist(), row[o].tolist(),
                                  r[o].tolist(), strict=True):
        out.setdefault(fi, []).append((pi, si, qi, ri))
    return out
