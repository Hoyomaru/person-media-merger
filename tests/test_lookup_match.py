"""Spec 2026-11-23-pre-lookup 5.1: per Pre file, the people its faces are nearest (pure)."""
from __future__ import annotations

import numpy as np

from pmm.lookup.match import file_top_people

D = 16


def unit(*parts: tuple[int, float]) -> np.ndarray:
    v = np.zeros(D, np.float32)
    for i, x in parts:
        v[i] = x
    return v / np.linalg.norm(v)


def ask(q, qf, ref, ref_person, **kw):
    return file_top_people(np.stack(q).astype(np.float32), np.array(qf), np.stack(ref).astype(np.float32),
                           np.array(ref_person), use_gpu=False, **kw)


def test_best_person_first():
    ref = [unit((0, 1)), unit((0, 1), (2, 0.2)), unit((0, 1), (3, 0.2)),
           unit((1, 1)), unit((1, 1), (2, 0.3)), unit((1, 1), (3, 0.3))]
    q = unit((1, 1), (4, 0.4))
    got = ask([q], [7], ref, [0, 0, 0, 1, 1, 1])
    assert got[7][0][0] == 1
    assert abs(got[7][0][1] - max(float(q @ r) for r in ref[3:])) < 1e-5


def test_a_file_takes_the_best_of_its_faces():
    ref = [unit((0, 1)), unit((1, 1))]
    a = unit((0, 0.5), (5, 0.866))  # 0.5 alike person 0
    b = unit((1, 0.9), (6, 0.436))  # 0.9 alike person 1
    got = ask([a, b], [3, 3], ref, [0, 1])
    assert [t[0] for t in got[3]] == [1, 0]
    assert abs(got[3][0][1] - 0.9) < 1e-3 and abs(got[3][1][1] - 0.5) < 1e-3


def test_at_most_top_people():
    ref = [unit((i, 1)) for i in range(5)]
    q = unit(*[(i, 1) for i in range(5)])
    got = ask([q], [1], ref, [0, 1, 2, 3, 4])
    assert len(got[1]) == 3


def test_no_reference():
    assert file_top_people(np.zeros((1, D), np.float32), np.array([1]), np.zeros((0, D), np.float32),
                           np.zeros(0, np.int64), use_gpu=False) == {}


def test_face_rows_of_the_best_pair():
    ref = [unit((0, 1)), unit((0, 1), (2, 0.5)), unit((1, 1))]
    a = unit((0, 1), (2, 0.45))  # nearest ref row 1
    b = unit((1, 1), (3, 0.2))  # nearest ref row 2 (another person)
    got = ask([b, a], [9, 9], ref, [1, 1, 0])
    best = {p: (s, q, r) for p, s, q, r in got[9]}
    assert best[1][1:] == (1, 1)  # query row 1 (a) with reference row 1
    assert best[0][1:] == (0, 2)
    assert abs(best[1][0] - float(a @ ref[1])) < 1e-5
