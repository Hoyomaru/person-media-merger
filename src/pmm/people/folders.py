"""What kind of folder this is (one person, several, a mix, too few faces, none) and who its majority is."""
from __future__ import annotations

from dataclasses import dataclass, field, replace

import numpy as np

from pmm.config import FolderSettings, PeopleSettings
from pmm.people.cluster import group_faces, pick_reps
from pmm.people.source import FaceSet, FolderKey

KINDS = ("single", "multi", "mixed", "few", "none")


@dataclass
class FolderResult:
    key: FolderKey
    n_files: int
    n_faced: int
    n_faceless: int
    kind: str
    rep_rows: list[int]  # rows of the FaceSet
    majority_files: set[int]
    face_rows: np.ndarray = field(default_factory=lambda: np.zeros(0, np.int64))  # rows used in grouping
    labels: np.ndarray = field(default_factory=lambda: np.zeros(0, np.int64))  # group of each face row
    majority_label: int = -1
    majority_share: float = 0.0  # faced files in the largest group / faced files


def _majority(faces: FaceSet, rows: np.ndarray, labels: np.ndarray) -> list[tuple[int, set[int]]]:
    """(label, files with a face in it), largest first."""
    groups: dict[int, set[int]] = {}
    for r, lab in zip(rows.tolist(), labels.tolist(), strict=True):
        groups.setdefault(lab, set()).add(int(faces.file_ids[r]))
    return sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def _reps(faces: FaceSet, rows: np.ndarray, labels: np.ndarray, label: int, n: int) -> list[int]:
    sel = rows[labels == label]
    picked = pick_reps(faces.vecs[sel], faces.quality[sel], faces.file_ids[sel], n)
    return [int(sel[i]) for i in picked]


def classify_folder(key: FolderKey, root_kind: str, files: list[int], faces_rows: np.ndarray, faces: FaceSet,
                    folder_s: FolderSettings, people_s: PeopleSettings) -> FolderResult:
    rows = np.asarray(faces_rows, np.int64)
    every = {int(f) for f in faces.file_ids[rows].tolist()}
    n_faced = len(every & set(files)) if files else len(every)  # counted before the cap: no file turns faceless
    if len(rows) > people_s.max_faces_per_folder:
        rows = rows[np.argsort(-faces.quality[rows], kind="stable")[: people_s.max_faces_per_folder]]
    n_grouped = len({int(f) for f in faces.file_ids[rows].tolist()})  # files whose faces take part in grouping
    res = FolderResult(key, len(files), n_faced, len(files) - n_faced, "none", [], set(), rows)
    if n_faced == 0:
        return res
    labels = group_faces(faces.vecs[rows], people_s.cluster_sim)
    res.labels = labels
    groups = _majority(faces, rows, labels)
    top_label, top_files = groups[0]
    res.majority_label = top_label
    res.majority_files = set(top_files)
    res.majority_share = len(top_files) / n_grouped
    second = len(groups[1][1]) / n_grouped if len(groups) > 1 else 0.0
    if root_kind == "genre":
        res.kind = "mixed"
    elif n_faced < folder_s.min_faced_files:
        res.kind = "few"
    elif res.majority_share >= people_s.multi_share and second >= people_s.multi_share:
        res.kind = "multi"
    elif res.majority_share >= folder_s.cluster_majority:
        res.kind = "single"
    else:
        res.kind = "mixed"
    if res.kind in ("single", "few"):
        res.rep_rows = _reps(faces, rows, labels, top_label, people_s.reps_per_folder)
    return res


def reps_from_largest(result: FolderResult, faces: FaceSet, people_s: PeopleSettings) -> list[int]:
    """Representatives from the folder's largest face group (a folder treated as one person)."""
    if result.n_faced == 0 or result.majority_label < 0:
        return []
    return _reps(faces, result.face_rows, result.labels, result.majority_label, people_s.reps_per_folder)


def apply_kind_override(result: FolderResult, override: str | None, faces: FaceSet,
                        people_s: PeopleSettings) -> FolderResult:
    """The owner's kind wins over the estimate. Made single: representatives come from the largest group."""
    if override is None or override == result.kind or result.n_faced == 0:
        return result
    out = replace(result, kind=override)
    if override == "single":
        out.rep_rows = reps_from_largest(result, faces, people_s)
    else:
        out.rep_rows = []
    return out
