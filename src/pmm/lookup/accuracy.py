"""How often the Pre lookup names the right person (spec 2026-12-03-lookup-accuracy), measured on the reference itself:
each reference file is looked up as if it were a Pre file, with its own faces left out of the reference."""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable

import numpy as np

from pmm.config import Settings
from pmm.people.score import top_k


@dataclass
class Measured:
    n_files: int  # reference files with a usable face
    n_right: int  # the top person is the file's own, at `mid` or more
    n_wrong: int  # the top person is another, at `mid` or more
    n_none: int  # no person at `mid` or more
    # (folder A, folder B) -> (files, highest likeness): one-face files of folder A whose top person (another) was
    # found by a face in folder B. Files with more faces are left out: they mostly hit the other person in the photo.
    pairs: dict[tuple[int, int], tuple[int, float]]
    single_files_of_folder: dict[int, int]  # folder -> its one-face files


def _others(rows: np.ndarray, sims: np.ndarray, idx: np.ndarray, file_ids: np.ndarray):
    """(query row, neighbour row, likeness) of the found neighbours that belong to another file."""
    r, c = np.nonzero(idx >= 0)
    nb = idx[r, c]
    q = rows[r]
    keep = file_ids[nb] != file_ids[q]
    return q[keep], nb[keep], sims[r, c][keep]


def measure(vecs: np.ndarray, file_ids: np.ndarray, person: np.ndarray, folder: np.ndarray, mid: float, k: int = 64,
            use_gpu: bool = False) -> Measured:
    """`vecs`: the reference faces (unit vectors); `file_ids`, `person`, `folder`: of each face. A person's likeness
    for a file is the highest likeness of any of its faces to that person's faces among the nearest (as in
    file_top_people), the file's own faces not counted. Ties go to the lower person number."""
    file_ids = np.asarray(file_ids, np.int64)
    person = np.asarray(person, np.int64)
    folder = np.asarray(folder, np.int64)
    if not len(file_ids):
        return Measured(0, 0, 0, 0, {}, {})
    files, inv, n_faces = np.unique(file_ids, return_inverse=True, return_counts=True)
    first = np.full(len(files), -1, np.int64)
    first[inv[::-1]] = np.arange(len(inv))[::-1]  # a face of each file (they share person and folder)
    own_person, own_folder = person[first], folder[first]
    single = n_faces == 1
    singles: dict[int, int] = {}
    for d in own_folder[single].tolist():
        singles[d] = singles.get(d, 0) + 1

    # only each face's nearest face of ANOTHER file counts, which is among its first (own faces + 1) places: k + 1
    # places for every face, and a wider search only for the faces of a file that can fill them (a long video)
    v = np.asarray(vecs, np.float32)
    k1 = min(k + 1, len(file_ids))
    sims, idx = top_k(v, v, k1, use_gpu, rescore_on_gpu=True)
    parts = [_others(np.arange(len(file_ids)), sims, idx, file_ids)]
    big = np.flatnonzero(n_faces[inv] >= k1)
    if len(big):
        k2 = min(int(n_faces[inv[big]].max()) + 1, len(file_ids))
        if k2 > k1:
            parts[0] = tuple(a[~np.isin(parts[0][0], big)] for a in parts[0])
            sims2, idx2 = top_k(v[big], v, k2, use_gpu, rescore_on_gpu=True)
            parts.append(_others(big, sims2, idx2, file_ids))
    row, nb, s = (np.concatenate(a) for a in zip(*parts, strict=True))
    top_person = np.full(len(files), -1, np.int64)
    top_score = np.full(len(files), -np.inf, np.float64)
    top_nb = np.full(len(files), -1, np.int64)
    if len(row):
        f, p = inv[row], person[nb]
        # each file: its best (likeness, then lower person number; equal ones keep face order)
        o = np.lexsort((p, -s, f))
        head = o[np.r_[True, f[o][1:] != f[o][:-1]]]
        top_person[f[head]], top_score[f[head]], top_nb[f[head]] = p[head], s[head], nb[head]

    found = top_score >= mid
    right = found & (top_person == own_person)
    wrong = found & (top_person != own_person)
    pairs: dict[tuple[int, int], tuple[int, float]] = {}
    for a, b, sc in zip(own_folder[wrong & single].tolist(), folder[top_nb[wrong & single]].tolist(),
                        top_score[wrong & single].tolist(), strict=True):
        n, best = pairs.get((a, b), (0, 0.0))
        pairs[(a, b)] = (n + 1, max(best, float(sc)))
    return Measured(len(files), int(right.sum()), int(wrong.sum()), int((~found).sum()), pairs, singles)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def record_accuracy(conn: sqlite3.Connection, settings: Settings, store, now: Callable[[], str] = _now,
                    use_gpu: bool = True, reference=None) -> dict | None:
    """Measure on the lookup's reference, add a row to lookup_accuracy_runs and replace lookup_accuracy_pairs.
    No reference person with a face (or no face store): nothing is written, None. `reference`: the one pmm lookup
    just used (load_reference), so the faces are not read again."""
    from pmm.lookup.build import load_reference

    t0 = time.monotonic()
    ref = reference if reference is not None else load_reference(conn, settings, store)
    if not len(ref.faces.file_ids):
        return None
    folders = sorted(set(ref.folder_of_file.values()))
    folder_no = {k: i for i, k in enumerate(folders)}
    folder = np.array([folder_no[ref.folder_of_file[int(f)]] for f in ref.faces.file_ids.tolist()], np.int64)
    mid = settings.lookup.mid
    m = measure(ref.faces.vecs, ref.faces.file_ids, ref.person_of_face, folder, mid, use_gpu=use_gpu)
    st = {"created_at": now(), "n_people": len(set(ref.person_of_face.tolist())),
          "n_folders": len(set(folder.tolist())), "n_files": m.n_files, "n_right": m.n_right, "n_wrong": m.n_wrong,
          "n_none": m.n_none, "mid": mid, "seconds": round(time.monotonic() - t0, 1)}
    conn.execute("INSERT INTO lookup_accuracy_runs(created_at, n_people, n_folders, n_files, n_right, n_wrong, n_none,"
                 " mid, seconds) VALUES (:created_at, :n_people, :n_folders, :n_files, :n_right, :n_wrong, :n_none,"
                 " :mid, :seconds)", st)
    conn.execute("DELETE FROM lookup_accuracy_pairs")
    conn.executemany(
        "INSERT INTO lookup_accuracy_pairs(a_root, a_dir, b_root, b_dir, n, a_files, best_score) VALUES (?,?,?,?,?,?,?)",
        [(*folders[a], *folders[b], n, m.single_files_of_folder.get(a, 0), best)
         for (a, b), (n, best) in sorted(m.pairs.items())])
    conn.commit()
    return st
