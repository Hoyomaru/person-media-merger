"""`compare-models` (models plan 3.20): how well the old (buffalo_l) and the new (KPRPE) face model tell the owner's
persons apart, side by side, and how well SigLIP2 does by the scene. Nothing is written but the run's own row in
worker_runs, whose summary the 「処理」 screen shows: numbers only, no names, no paths.

Both face models are asked about the same faces. A file that lacks a vector of either (`reembed` has not come to it,
or could not match it) is left out of everything, for both.

- The re-guess: each file of a person's folders is hidden in turn, with every file of the same content (`fp` or
  `full_hash`), and goes to the person of the most alike face left. Right when that is the person whose folder it is
  in. Not asked: a file whose person has no other content to be found by, and a file the owner said is not the person.
- What `match-people` would make with each model: the files to sort that get a face candidate, the merge candidates
  and the outlier candidates (the very functions of match_people.py).
- The scene: the re-guess with SigLIP2's vectors of whole pictures and video frames, over all files and over those
  without a comparable face (the ones that will get scene candidates, 3.21), and the lowest likeness from which
  `SCENE_RIGHT` of the answers are right.
"""

import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import numpy as np

from pmm_worker import db
from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.knn import top_k
from pmm_worker.match_people import (
    MatchReport,
    _content_keys,
    _file_verdicts,
    _Files,
    _outliers,
    _pairs,
    _pre,
    _read_files,
    _reps,
)
from pmm_worker.people.faces import FaceSet, load_faces, open_store, unit_rows
from pmm_worker.protocol import Emitter

MODELS = (("old", "face", "今のモデル"), ("new", "face_kprpe", "新しいモデル"))  # (key, kind, label)
SCENE_RIGHT = 0.8  # the share of right answers the scene's likeness is looked up for
# neighbours looked at per vector, until one of another content comes: a video has up to 120 frames of its own
PASSES = (192, 1024)
BLOCK = 256  # vectors per block of the search over everything, for those still without one

Answers = dict[int, tuple[int, float]]  # file id -> (person, likeness)


class _Labelled:
    """An Emitter that says which model a phase is about."""

    def __init__(self, emit: Emitter, label: str):
        self._emit, self._label = emit, label

    def phase(self, id: str, label: str, total: int | None) -> None:
        self._emit.phase(id, f"{self._label}: {label}", total)

    def progress(self, *args: Any, **kw: Any) -> bool:
        return self._emit.progress(*args, **kw)


def content_groups(content: dict[int, tuple[str | None, str | None]]) -> dict[int, int]:
    """File id -> a file id standing for all the files of the same content (linked by fp or full_hash)."""
    parent = {f: f for f in content}

    def root(f: int) -> int:
        while parent[f] != f:
            parent[f] = parent[parent[f]]
            f = parent[f]
        return f

    first: dict[tuple[str, str], int] = {}
    for f, keys in content.items():
        for key in _content_keys(*keys):
            parent[root(f)] = root(first.setdefault(key, f))
    return {f: root(f) for f in content}


def nearest_other(
    vecs: np.ndarray,
    group: np.ndarray,
    rows: np.ndarray,
    use_gpu: bool,
    progress: Callable[[int, int], None] | None = None,
    passes: tuple[int, ...] = PASSES,
) -> tuple[np.ndarray, np.ndarray]:
    """For each of `rows` of `vecs` (unit rows): the likeness and the row number of the most alike row of another
    `group` (-inf and -1: there is none)."""
    sims = np.full(len(rows), -np.inf, np.float32)
    at = np.full(len(rows), -1, np.int64)
    left = np.arange(len(rows))
    for k in passes:
        if not len(left):
            return sims, at
        own = rows[left]
        s, i = top_k(vecs[own], vecs, min(k, len(vecs)), use_gpu, rescore_on_gpu=True, progress=progress)
        other = (i >= 0) & (group[np.maximum(i, 0)] != group[own][:, None])
        hit = np.flatnonzero(other.any(1))
        col = other[hit].argmax(1)  # best first: the first of another group
        sims[left[hit]], at[left[hit]] = s[hit, col], i[hit, col]
        left = np.delete(left, hit)
        if k >= len(vecs):
            return sims, at
    for a in range(0, len(left), BLOCK):
        part = left[a : a + BLOCK]
        s = vecs[rows[part]] @ vecs.T
        s[group[rows[part]][:, None] == group[None, :]] = -np.inf
        best = s.argmax(1)
        sims[part] = s[np.arange(len(part)), best]
        at[part] = np.where(np.isneginf(sims[part]), -1, best)
        if progress is not None:
            progress(a + len(part), len(left))
    return sims, at


def askable(
    file_ids: Iterable[int], person_of: dict[int, int], group_of: dict[int, int], refused: set[tuple[int, int]]
) -> set[int]:
    """Of these files, those whose person has a file of another content among them, and that the owner did not say are
    not the person."""
    files = set(file_ids)
    contents: dict[int, set[int]] = {}
    for f in files:
        contents.setdefault(person_of[f], set()).add(group_of[f])
    return {f for f in files if len(contents[person_of[f]]) > 1 and (f, person_of[f]) not in refused}


def reguess(
    vecs: np.ndarray,
    file_ids: np.ndarray,
    person_of: dict[int, int],
    group_of: dict[int, int],
    ask: set[int],
    use_gpu: bool,
    progress: Callable[[int, int], None] | None = None,
) -> Answers:
    """Each file of `ask`: the person of the vector most alike any of its own, files of its content left out."""
    ids = file_ids.tolist()
    rows = np.array([r for r, f in enumerate(ids) if f in ask], np.int64)
    group = np.array([group_of[f] for f in ids], np.int64)
    sims, at = nearest_other(vecs, group, rows, use_gpu, progress)
    out: Answers = {}
    for r, s, t in zip(rows.tolist(), sims.tolist(), at.tolist(), strict=True):
        if t >= 0 and (ids[r] not in out or s > out[ids[r]][1]):
            out[ids[r]] = (person_of[ids[t]], s)
    return out


def _over(answers: Answers, person_of: dict[int, int], low: float) -> dict[str, int]:
    """How many answers are at least `low` alike, and how many of those are right."""
    at = [f for f, (_, s) in answers.items() if s >= low]
    return {"files": len(at), "right": sum(1 for f in at if answers[f][0] == person_of[f])}


def lowest_right(answers: Answers, person_of: dict[int, int], share: float) -> float | None:
    """The lowest likeness such that, of the answers at least that alike, `share` or more are right."""
    best = None
    right = 0
    ranked = sorted(((s, p == person_of[f]) for f, (p, s) in answers.items()), key=lambda t: -t[0])
    for n, (s, ok) in enumerate(ranked, start=1):
        right += ok
        if (n == len(ranked) or ranked[n][0] < s) and right >= share * n:
            best = s
    return best


def changed(old: Answers, new: Answers, person_of: dict[int, int]) -> dict[str, int]:
    """The files the two models give to different persons, and whose answer is right."""
    out = {"files": 0, "old_right": 0, "new_right": 0, "neither": 0}
    for f in old.keys() & new.keys():
        a, b = old[f][0], new[f][0]
        if a != b:
            out["files"] += 1
            out["old_right" if a == person_of[f] else "new_right" if b == person_of[f] else "neither"] += 1
    return out


def _load_scenes(conn: sqlite3.Connection, data_dir: Path, wanted: set[int]) -> tuple[np.ndarray, np.ndarray]:
    """SigLIP2's vectors (unit rows) of the pictures and frames of these files, and each one's file id."""
    keep = [
        r
        for r in conn.execute(
            "SELECT p.file_id, v.shard, v.row FROM frame_vecs v JOIN frames p ON p.id = v.frame_id"
            " WHERE v.kind = 'siglip2' ORDER BY p.id"
        )
        if r[0] in wanted
    ]
    with open_store(conn, data_dir, "siglip2") as store:
        vecs, found = store.gather((r[1], r[2]) for r in keep)
    return unit_rows(vecs[found]), np.array([r[0] for r in keep], np.int64)[found]


def _same_faces(sets: dict[str, FaceSet]) -> tuple[dict[str, FaceSet], set[int]]:
    """The face sets without the files that miss a face in either, and those files."""
    old, new = sets["old"], sets["new"]
    missing = np.setxor1d(old.face_ids, new.face_ids)
    drop = {int(f) for s in (old, new) for f in s.file_ids[np.isin(s.face_ids, missing)]}
    return {k: s.take(np.flatnonzero(~np.isin(s.file_ids, list(drop)))) for k, s in sets.items()}, drop


def compare_models(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    cancel: CancelWatch,
    use_gpu: bool = True,
) -> dict[str, Any]:
    emit.phase("read", "ファイルと特徴を読む", None)
    files = _read_files(conn, settings)
    lacking = {r[0] for r in conn.execute(f"SELECT id FROM files WHERE {db.LACKS_NEW_VECTORS}")} & files.done
    files.done -= lacking
    cancel.check()
    sets: dict[str, FaceSet] = {}
    for key, kind, _ in MODELS:
        with open_store(conn, data_dir, kind) as store:
            sets[key] = load_faces(conn, store, settings.faces, files.done, kind)
        cancel.check()
    sets, drop = _same_faces(sets)
    files.done -= drop

    group_of = content_groups(files.content)
    refused = _file_verdicts(conn, files.final, "not_member")
    is_ref = np.array([f in files.ref_person for f in sets["old"].file_ids.tolist()], bool)
    faced = set(sets["old"].file_ids[is_ref].tolist())  # the two sets hold the same faces
    ask = askable(faced, files.ref_person, group_of, refused)
    out: dict[str, Any] = {
        "excluded": len(lacking) + len(drop),
        "files": len(ask),
        "not_asked": len(faced) - len(ask),
        "mid": settings.lookup.mid,
        "high": settings.lookup.high,
    }
    answers: dict[str, Answers] = {}
    for key, _, label in MODELS:
        ref = sets[key].take(np.flatnonzero(is_ref))
        qry = sets.pop(key).take(np.flatnonzero(~is_ref))
        out[key], answers[key] = _face_model(
            conn, files, ref, qry, group_of, ask, settings, _Labelled(emit, label), cancel, use_gpu
        )
        del ref, qry
    out["changed"] = changed(answers["old"], answers["new"], files.ref_person)
    out["scene"] = _scene(conn, data_dir, files, group_of, refused, faced, emit, cancel, use_gpu)
    return out


def _asking(emit: Any, cancel: CancelWatch, phase: str) -> Callable[[int, int], None]:
    def progress(done: int, total: int) -> None:
        cancel.check()
        emit.progress(phase, done, total, force=done == total)

    return progress


def _face_model(
    conn: sqlite3.Connection,
    files: _Files,
    ref: FaceSet,
    qry: FaceSet,
    group_of: dict[int, int],
    ask: set[int],
    settings: Settings,
    emit: Any,
    cancel: CancelWatch,
    use_gpu: bool,
) -> tuple[dict[str, Any], Answers]:
    mid, high = settings.lookup.mid, settings.lookup.high
    emit.phase("reguess", "人物を当て直す", None)
    answers = reguess(
        ref.vecs, ref.file_ids, files.ref_person, group_of, ask, use_gpu, _asking(emit, cancel, "reguess")
    )
    cancel.check()
    report = MatchReport()
    best: dict[int, float] = {}  # each file to sort: its best face candidate
    for fid, _, _, score, via, *_ in _pre(conn, files, ref, qry, emit, cancel, 0, use_gpu, report):
        if via == "face":
            best[fid] = max(score, best.get(fid, score))
    reps = _reps(files, ref, settings, emit, cancel, 0, report)
    _pairs(conn, files, reps.units, settings, emit, cancel, 0, use_gpu, report)
    _outliers(conn, files, reps, settings, emit, cancel, 0, use_gpu, report)
    return {
        "right": _over(answers, files.ref_person, -np.inf)["right"],
        "over_mid": _over(answers, files.ref_person, mid),
        "over_high": _over(answers, files.ref_person, high),
        "to_sort": {
            "mid": sum(1 for s in best.values() if s >= mid),
            "high": sum(1 for s in best.values() if s >= high),
        },
        "pairs": report.pairs,
        "outliers": report.outliers,
    }, answers


def _scene(
    conn: sqlite3.Connection,
    data_dir: Path,
    files: _Files,
    group_of: dict[int, int],
    refused: set[tuple[int, int]],
    faced: set[int],
    emit: Emitter,
    cancel: CancelWatch,
    use_gpu: bool,
) -> dict[str, Any]:
    emit.phase("scene", "場面のモデル: 人物を当て直す", None)
    vecs, ids = _load_scenes(conn, data_dir, files.done & files.ref_person.keys())
    ask = askable(ids.tolist(), files.ref_person, group_of, refused)
    answers = reguess(vecs, ids, files.ref_person, group_of, ask, use_gpu, _asking(emit, cancel, "scene"))
    cancel.check()
    out: dict[str, Any] = {}
    for key, some in (("all", answers), ("faceless", {f: a for f, a in answers.items() if f not in faced})):
        low = lowest_right(some, files.ref_person, SCENE_RIGHT)
        out[key] = {
            **_over(some, files.ref_person, -np.inf),
            "min": None if low is None else round(low, 4),
            "over": None if low is None else _over(some, files.ref_person, low),
        }
    return out
