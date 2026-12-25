"""Merge candidates between persons, by their representative faces (the old pmm's people/score.py pair lane)."""

from dataclasses import dataclass

import numpy as np

from pmm_worker.knn import top_k


@dataclass(frozen=True)
class Unit:
    """One person as compared: its representative faces."""

    person: int
    vecs: np.ndarray  # float32 [n, dim], unit rows
    face_ids: list[int]


@dataclass(frozen=True)
class Pair:
    a: int  # the lower person id
    b: int
    score: float
    n_matched: int
    n_reps: int
    a_face: int  # the most alike pair of faces, a's and b's
    b_face: int


def pair_score(a: np.ndarray, b: np.ndarray, review_threshold: float):
    """(score, n_matched, n_reps, matches). Score: the mean of the m best "best match" similarities taken from
    both sides (m = min(3, |a|, |b|)). Matches: each face of the side with fewer faces with its best partner,
    as (row in a, row in b, similarity), most alike first."""
    s = a @ b.T
    best_a, best_b = s.max(1), s.max(0)
    m = min(3, len(a), len(b))
    score = float(np.sort(np.concatenate([best_a, best_b]))[::-1][:m].mean())
    if len(a) <= len(b):
        pairs = [(i, int(s[i].argmax()), float(best_a[i])) for i in range(len(a))]
    else:
        pairs = [(int(s[:, j].argmax()), j, float(best_b[j])) for j in range(len(b))]
    pairs.sort(key=lambda t: -t[2])
    n_matched = sum(1 for p in pairs if p[2] >= review_threshold)
    return score, n_matched, len(pairs), pairs


def person_pairs(
    units: list[Unit],
    different: set[tuple[int, int]],
    knn_k: int,
    partners: int,
    review_threshold: float,
    use_gpu: bool = True,
) -> list[Pair]:
    """The pairs of persons that may be one person, best first: those with two faces at least `review_threshold` alike
    among each other's `knn_k` nearest (a pair without them cannot score that much), scored by `pair_score`, at least
    `review_threshold`, never a pair in `different` (lower id first), and
    at most `partners` pairs a person (taken best first)."""
    units = [u for u in units if len(u.face_ids)]
    if len(units) < 2:
        return []
    vecs = np.concatenate([u.vecs for u in units]).astype(np.float32)
    owner = np.concatenate([np.full(len(u.face_ids), i, np.int64) for i, u in enumerate(units)])
    sims, idx = top_k(vecs, vecs, min(knn_k, len(vecs)), use_gpu)
    # a little below: the search and pair_score sum in another order
    row, col = np.nonzero((idx >= 0) & (sims >= review_threshold - 1e-4))
    ours, theirs = owner[row], owner[idx[row, col]]
    two = np.stack([np.minimum(ours, theirs), np.maximum(ours, theirs)], axis=1)[ours != theirs]
    scored = []
    for ia, ib in np.unique(two, axis=0).tolist():
        ua, ub = units[ia], units[ib]
        if (min(ua.person, ub.person), max(ua.person, ub.person)) in different:
            continue
        score, n_matched, n_reps, matches = pair_score(ua.vecs, ub.vecs, review_threshold)
        if score >= review_threshold:
            scored.append((score, min(ua.person, ub.person), max(ua.person, ub.person), ia, ib, n_matched, n_reps, matches))
    scored.sort(key=lambda t: (-t[0], t[1], t[2]))
    per: dict[int, int] = {}
    out: list[Pair] = []
    for score, _, _, ia, ib, n_matched, n_reps, matches in scored:
        if per.get(ia, 0) >= partners or per.get(ib, 0) >= partners:
            continue
        per[ia] = per.get(ia, 0) + 1
        per[ib] = per.get(ib, 0) + 1
        ua, ub = units[ia], units[ib]
        i, j, _ = matches[0]
        fa, fb = ua.face_ids[i], ub.face_ids[j]
        if ua.person > ub.person:
            ua, ub, fa, fb = ub, ua, fb, fa
        out.append(Pair(ua.person, ub.person, score, n_matched, n_reps, fa, fb))
    return out
