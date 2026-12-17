"""Files in a person's folder that do not look like the person (design doc 4.3, `outliers`)."""

from collections.abc import Collection
from dataclasses import dataclass

import numpy as np

from pmm_worker.knn import top_k
from pmm_worker.people.faces import FaceSet
from pmm_worker.people.pairs import Unit, pair_score

NEIGHBOURS = 64  # representative faces looked at per face
_TIE = 1e-6  # the search and the direct product may differ by this much: a tie is the file's own person's


@dataclass(frozen=True)
class Outlier:
    file_id: int
    person: int  # whose folder the file is in
    own_score: float  # the best likeness of its faces to that person's representatives
    other: int | None  # the person it looks more like (`other_person` only)
    other_score: float | None
    reason: str  # 'other_person' or 'minority'


@dataclass(frozen=True)
class Limits:
    mid: float  # this alike or more to another person, and more than to its own: that person's face
    review: float  # this alike or more to its own person: the person may be in the file
    same_person: float  # two persons whose representatives are this alike may be one (a merge candidate)
    min_files: int  # fewer files with a face than this: the person's largest group says too little for `minority`


def find_outliers(
    faces: FaceSet,
    person_of: dict[int, int],
    main_files: Collection[int],
    units: list[Unit],
    decided: Collection[int],
    not_member: Collection[tuple[int, int]],
    different: Collection[tuple[int, int]],
    limits: Limits,
    use_gpu: bool = True,
) -> list[Outlier]:
    """The outliers among the files of `faces`, by file id. `person_of`: file -> its person. `main_files`: the files
    in their person's largest group. `decided`: files never to come. `not_member`: (file, person) never to be named.

    A face is another person's when it is at least `mid` alike to that person and more than to its own. A file with
    a face that is not another's and is at least `review` alike to its own person has the person in it (perhaps with
    others): no outlier. Of the rest, a file with another's face is `other_person`, named by the most alike one; a
    file outside the largest group is `minority`.

    Two persons that look like one (`same_person`, and not in `different`: lower id first) are not told apart here:
    they are a merge candidate, and half the files of each would come otherwise."""
    units = [u for u in units if len(u.face_ids)]
    if not units or not len(faces):
        return []
    unit_of = {u.person: i for i, u in enumerate(units)}
    reps = np.concatenate([u.vecs for u in units]).astype(np.float32)
    owner = np.concatenate([np.full(len(u.face_ids), i, np.int64) for i, u in enumerate(units)])
    file_ids = faces.file_ids.tolist()
    own = np.array([unit_of[person_of[f]] for f in file_ids], np.int64)
    sims, idx = top_k(faces.vecs, reps, min(NEIGHBOURS, len(reps)), use_gpu, rescore_on_gpu=True)

    # most files: a face whose nearest representative of all is its own person's
    clear = (owner[idx[:, 0]] == own) & (sims[:, 0] >= limits.review)
    there = {f for f, c in zip(file_ids, clear.tolist(), strict=True) if c}
    rows_of: dict[int, list[int]] = {}
    n_files: dict[int, int] = {}
    for row, f in enumerate(file_ids):
        if f not in rows_of:
            n_files[person_of[f]] = n_files.get(person_of[f], 0) + 1
        rows_of.setdefault(f, []).append(row)

    same: dict[tuple[int, int], bool] = {}

    def same_person(a: int, b: int) -> bool:
        key = (min(a, b), max(a, b))
        if key not in same:
            pa, pb = units[a].person, units[b].person
            same[key] = (min(pa, pb), max(pa, pb)) not in different and (
                pair_score(units[a].vecs, units[b].vecs, limits.review)[0] >= limits.same_person
            )
        return same[key]

    out: list[Outlier] = []
    for f in sorted(rows_of):
        if f in there or f in decided:
            continue
        me = int(own[rows_of[f][0]])
        own_score = -1.0
        present = False
        best: tuple[float, int] | None = None  # the most alike other person whose face is in the file
        for row in rows_of[f]:
            mine = float((units[me].vecs @ faces.vecs[row]).max())
            own_score = max(own_score, mine)
            other: tuple[float, int] | None = None
            for s, t in zip(sims[row].tolist(), idx[row].tolist(), strict=True):
                if t < 0:
                    break
                o = int(owner[t])
                if o == me or (f, units[o].person) in not_member:
                    continue
                if same_person(me, o):
                    mine = max(mine, s)
                    continue
                other = (s, units[o].person)
                break
            if other is not None and other[0] >= limits.mid and other[0] > mine + _TIE:
                if best is None or other[0] > best[0]:
                    best = other
            elif mine >= limits.review:
                present = True
                break
        if present:
            continue
        person = units[me].person
        if best is not None:
            out.append(Outlier(f, person, own_score, best[1], best[0], "other_person"))
        elif f not in main_files and n_files[person] >= limits.min_files:
            out.append(Outlier(f, person, own_score, None, None, "minority"))
    return out
