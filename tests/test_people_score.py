from __future__ import annotations

import numpy as np
import pytest

from pmm.config import FolderSettings, PeopleSettings
from pmm.people.decisions import Persons
from pmm.people.folders import classify_folder
from pmm.people.score import (Proposal, build_units, file_proposals, kind_proposals, mix_proposals, order,
                              pair_proposals, pair_score, top_k)
from pmm.people.source import FaceSet, Target
from tests.people_fixtures import person_vec

FS, PS = FolderSettings(), PeopleSettings()


class World:
    """Folders of made-up files: {key: [seed or None per file]}; one face per file."""

    def __init__(self, folders: dict, genre: tuple = ()):
        rng = np.random.default_rng(3)
        vecs, files, self.targets = [], [], []
        fid = 0
        self.files_of: dict = {}
        for key, seeds in folders.items():
            ids = []
            for s in seeds:
                fid += 1
                ids.append(fid)
                self.targets.append(Target(fid, key, "image", f"fp{fid}"))
                if s is not None:
                    vecs.append(person_vec(s, rng=rng))
                    files.append(fid)
            self.files_of[key] = ids
        n = len(vecs)
        self.faces = FaceSet(np.arange(100, 100 + n, dtype=np.int64), np.array(files, np.int64),
                             np.full(n, 0.9, np.float32), np.array(vecs, np.float32).reshape(n, 512))
        self.results = {}
        for key, ids in self.files_of.items():
            rows = np.flatnonzero(np.isin(self.faces.file_ids, ids))
            self.results[key] = classify_folder(key, "genre" if key in genre else "person", ids, rows,
                                                self.faces, FS, PS)

    def units(self, persons=None):
        return build_units(self.results, self.faces, persons or Persons([], []), PS)


def k(name):
    return ("person", name)


def test_pair_score_same_person_high_other_low():
    rng = np.random.default_rng(5)
    a = np.array([person_vec(1, rng=rng) for _ in range(8)])
    b = np.array([person_vec(1, rng=rng) for _ in range(5)])
    c = np.array([person_vec(2, rng=rng) for _ in range(5)])
    s, n_matched, n_reps, matches = pair_score(a, b, 0.35)
    assert s > 0.6 and n_reps == 5 and n_matched == 5
    assert matches[0][2] >= matches[-1][2] and all(0 <= i < 8 and 0 <= j < 5 for i, j, _ in matches)
    assert pair_score(a, c, 0.35)[0] < 0.3


def test_pair_score_single_rep():
    s, _, n_reps, _ = pair_score(person_vec(1)[None, :], person_vec(1)[None, :], 0.35)
    assert n_reps == 1 and s > 0.5


def test_pairs_found_and_skip_same_person_and_different():
    w = World({k("A"): [1] * 6, k("B"): [1] * 5, k("C"): [1] * 4, k("D"): [2] * 5})
    props = pair_proposals(w.units(), Persons([], []), PS, use_gpu=False)
    got = {frozenset((p.a, p.b)) for p in props}
    assert got == {frozenset((k("A"), k("B"))), frozenset((k("A"), k("C"))), frozenset((k("B"), k("C")))}
    persons = Persons([(k("A"), k("B"))], [(k("C"), k("A"))])
    assert pair_proposals(w.units(persons), persons, PS, use_gpu=False) == []


def test_person_level_records_best_folder():
    w = World({k("A"): [1] * 6, k("B"): [1] * 5, k("C"): [1] * 4})
    persons = Persons([(k("A"), k("B"))], [])
    props = pair_proposals(w.units(persons), persons, PS, use_gpu=False)
    assert len(props) == 1
    p = props[0]
    assert p.person_level and k("C") in (p.a, p.b) and {p.a, p.b} - {k("C")} <= {k("A"), k("B")}


def test_few_folder_goes_to_attention():
    w = World({k("A"): [1] * 6, k("B"): [1, 1, None]})
    assert w.results[k("B")].kind == "few"
    props = pair_proposals(w.units(), Persons([], []), PS, use_gpu=False)
    assert len(props) == 1 and props[0].sub == "attention" and props[0].score >= PS.propose_threshold


def test_partners_capped():
    w = World({k(f"F{i:02d}"): [1] * 3 for i in range(15)})
    props = pair_proposals(w.units(), Persons([], []), PS, use_gpu=False)
    per = {}
    for p in props:
        for x in (p.a, p.b):
            per[x] = per.get(x, 0) + 1
    assert props and max(per.values()) <= PS.partners_per_folder


def test_file_proposals_for_mixed_and_outsider():
    w = World({k("P1"): [1] * 6 + [3], k("P3"): [3] * 6, k("MIX"): [1, 2, 3, 4], k("G"): [3]}, genre=(k("G"),))
    assert w.results[k("MIX")].kind == "mixed" and w.results[k("G")].kind == "mixed"
    mix_files = w.files_of[k("MIX")]
    outsider = w.files_of[k("P1")][6]  # a seed-3 face decided not to belong to P1
    decided = mix_files[2]
    props = file_proposals(w.targets, w.results, w.faces, w.units(), {decided: ("same", k("P3"))},
                           {outsider: ("outsider", k("P1"))}, PS, use_gpu=False)
    by_file = {p.file_id: p for p in props}
    assert by_file[mix_files[0]].b == k("P1")
    assert by_file[w.files_of[k("G")][0]].b == k("P3")
    assert decided not in by_file and mix_files[1] not in by_file  # seed 2 has no person folder
    assert by_file[outsider].b == k("P3")
    assert all(p.b != p.a for p in props)  # never proposed back to its own folder


def test_mix_suspect():
    w = World({k("A"): [1] * 9 + [2]})
    assert w.results[k("A")].kind == "single"
    stray = w.files_of[k("A")][9]
    props = mix_proposals(w.results, w.faces, {}, PS)
    assert [p.file_id for p in props] == [stray] and props[0].lane == "mix"
    assert mix_proposals(w.results, w.faces, {stray: ("member", k("A"))}, PS) == []


def test_kind_proposals_near_the_line():
    w = World({k("A"): [1] * 7 + [2, 3, 4], k("B"): [1] * 10, k("C"): [1] * 6 + [2, 3, 4, 5]})
    props = kind_proposals(w.results, {}, FS, set())
    assert {p.a for p in props} == {k("A"), k("C")}
    assert kind_proposals(w.results, {k("A"): "single"}, FS, set())[0].a == k("C")


def P(lane, sub, score):
    return Proposal(lane, sub, k("x"), None, None, score, 0, 0, False, [])


def test_order_attention_closest_to_threshold_first():
    props = [P("pairs", "attention", s) for s in (0.36, 0.49, 0.42)] + [P("pairs", "normal", s) for s in (0.6, 0.9)]
    props += [P("mix", "normal", 0.3), P("mix", "normal", 0.1), P("files", "normal", 0.7)]
    out = order(props, PS, FS)
    assert [(p.lane, p.sub, p.score) for p in out] == [
        ("pairs", "normal", 0.9), ("pairs", "normal", 0.6),
        ("pairs", "attention", 0.49), ("pairs", "attention", 0.42), ("pairs", "attention", 0.36),
        ("files", "normal", 0.7), ("mix", "normal", 0.1), ("mix", "normal", 0.3),
    ]


def test_cpu_top_k_matches_exact():
    rng = np.random.default_rng(0)
    q = rng.standard_normal((5, 16)).astype(np.float32)
    t = rng.standard_normal((40, 16)).astype(np.float32)
    sims, idx = top_k(q, t, 3, use_gpu=False)
    exact = q @ t.T
    assert sims.shape == (5, 3) and idx.shape == (5, 3)
    assert np.array_equal(idx, np.argsort(-exact, axis=1)[:, :3])
    sims, idx = top_k(q, t[:2], 3, use_gpu=False)
    assert idx[0, 2] == -1 and sims[0, 2] == -np.inf


@pytest.mark.gpu
def test_gpu_top_k_agrees_with_cpu():
    rng = np.random.default_rng(1)
    q = rng.standard_normal((20, 512)).astype(np.float32)
    t = rng.standard_normal((300, 512)).astype(np.float32)
    assert np.array_equal(top_k(q, t, 5, use_gpu=True)[1], top_k(q, t, 5, use_gpu=False)[1])


def test_rejected_file_goes_to_the_next_person():
    w = World({k("P1"): [1] * 6, k("P1b"): [1] * 5, k("P9"): [9] * 5, k("MIX"): [1, 2, 3, 4]})
    f = w.files_of[k("MIX")][0]
    first = file_proposals(w.targets, w.results, w.faces, w.units(), {}, {}, PS, use_gpu=False)
    target = next(p.b for p in first if p.file_id == f)
    other = ({k("P1"), k("P1b")} - {target}).pop()
    again = file_proposals(w.targets, w.results, w.faces, w.units(), {}, {}, PS, use_gpu=False,
                           rejected={f: {target}})
    assert [p.b for p in again if p.file_id == f] == [other]
