"""Spec 2026-12-03-lookup-accuracy: how often the Pre lookup would name the right person, measured on the person
folders themselves (each file against the others, its own faces left out)."""
from __future__ import annotations

import numpy as np
import pytest

from pmm.lookup.accuracy import measure
from pmm.lookup.build import build_lookup, load_reference
from tests.structure_fixtures import NOW, StructureEnv

DIM = 8
MID = 0.6


def e(i: int) -> np.ndarray:
    v = np.zeros(DIM, np.float32)
    v[i] = 1.0
    return v


def unit(v: np.ndarray) -> np.ndarray:
    return (v / np.linalg.norm(v)).astype(np.float32)


def run(files: list[tuple[int, int, list[np.ndarray]]]):
    """files: (person, folder, faces) per file; file ids are 1, 2, ... in order."""
    vecs, fids, person, folder = [], [], [], []
    for n, (p, d, faces) in enumerate(files, 1):
        for v in faces:
            vecs.append(v)
            fids.append(n)
            person.append(p)
            folder.append(d)
    return measure(np.array(vecs, np.float32), np.array(fids, np.int64), np.array(person, np.int64),
                   np.array(folder, np.int64), MID)


def test_counts_right_wrong_none():
    near0 = unit(e(0) + 0.3 * e(5))  # a photo of person 0, filed in person 1's folder
    m = run([(0, 0, [e(0)]), (0, 0, [e(0)]), (0, 0, [e(0)]),
             (1, 1, [e(1)]), (1, 1, [e(1)]), (1, 1, [near0]),
             (2, 2, [e(2)]), (2, 2, [e(2)]), (2, 2, [e(3)])])  # the last one is like no one
    assert (m.n_files, m.n_right, m.n_wrong, m.n_none) == (9, 7, 1, 1)
    assert list(m.pairs) == [(1, 0)]
    n, best = m.pairs[(1, 0)]
    assert n == 1 and best == pytest.approx(float(near0 @ e(0)), abs=1e-4)
    assert m.single_files_of_folder == {0: 3, 1: 3, 2: 3}


def test_own_file_is_left_out():
    m = run([(0, 0, [e(0)]), (0, 0, [e(0)]), (1, 1, [e(4), e(4)])])  # file 3 is alike only to itself
    assert (m.n_right, m.n_wrong, m.n_none) == (2, 0, 1)


def test_folders_of_one_person_count_as_right():
    m = run([(0, 0, [e(0)]), (0, 1, [e(0)]), (1, 2, [e(1)]), (1, 2, [e(1)])])
    assert (m.n_right, m.n_wrong, m.n_none) == (4, 0, 0)
    assert m.pairs == {}


def test_pairs_count_single_face_files_only():
    m = run([(0, 0, [e(0)]), (0, 0, [e(0)]), (1, 1, [e(1)]), (1, 1, [e(1)]),
             (1, 1, [e(0), e(6)])])  # someone of person 0 in the corner of a person-1 photo
    assert (m.n_right, m.n_wrong, m.n_none) == (4, 1, 0)
    assert m.pairs == {}
    assert m.single_files_of_folder == {0: 2, 1: 2}


def test_nothing_to_measure():
    m = measure(np.zeros((0, DIM), np.float32), np.zeros(0, np.int64), np.zeros(0, np.int64), np.zeros(0, np.int64),
                MID)
    assert (m.n_files, m.n_right, m.n_wrong, m.n_none, m.pairs) == (0, 0, 0, 0, {})


@pytest.fixture
def env(tmp_path):
    x = StructureEnv(tmp_path)
    yield x
    x.face_store.close()


def test_load_reference_matches_build_lookup(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 3)
    env.build()
    env.folder("unsorted", "X", [2])
    st = build_lookup(env.conn, env.settings, env.face_store, now=lambda: NOW, use_gpu=False)
    ref = load_reference(env.conn, env.settings, env.face_store)
    assert len(ref.faces.file_ids) == st["ref_faces"] == 7
    assert len(set(ref.person_of_face.tolist())) == st["ref_people"] == 2
    assert set(ref.folder_of_file.values()) == {("person", "A"), ("person", "B")}


def _world(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 3)
    env.build()
    env.add_media("person", "B\\extra.jpg", faces=[env.vec(1)])  # A's person, filed in B (after build: still B)


def test_record_adds_a_run_and_replaces_pairs(env):
    from pmm.lookup.accuracy import record_accuracy

    _world(env)
    clock = iter(["2026-12-01T03:00:00", "2026-12-02T03:00:00"])
    st = record_accuracy(env.conn, env.settings, env.face_store, now=lambda: next(clock), use_gpu=False)
    assert st is not None and st["n_people"] == 2 and st["n_folders"] == 2
    assert st["n_files"] == st["n_right"] + st["n_wrong"] + st["n_none"] == 8
    assert st["n_wrong"] >= 1
    pairs = env.conn.execute("SELECT a_root, a_dir, b_root, b_dir, n, a_files FROM lookup_accuracy_pairs").fetchall()
    assert [tuple(r) for r in pairs] == [("person", "B", "person", "A", 1, 4)]
    record_accuracy(env.conn, env.settings, env.face_store, now=lambda: next(clock), use_gpu=False)
    runs = env.conn.execute("SELECT created_at, mid FROM lookup_accuracy_runs ORDER BY id").fetchall()
    assert [r[0] for r in runs] == ["2026-12-01T03:00:00", "2026-12-02T03:00:00"]
    assert runs[0][1] == env.settings.lookup.mid
    assert env.conn.execute("SELECT COUNT(*) FROM lookup_accuracy_pairs").fetchone()[0] == 1


def test_no_reference_records_nothing(env):
    from pmm.lookup.accuracy import record_accuracy

    _world(env)
    assert record_accuracy(env.conn, env.settings, None, now=lambda: NOW, use_gpu=False) is None
    assert env.conn.execute("SELECT COUNT(*) FROM lookup_accuracy_runs").fetchone()[0] == 0


def test_a_file_with_many_faces_does_not_widen_every_search(monkeypatch):
    import pmm.lookup.accuracy as acc

    calls = []
    real = acc.top_k

    def spy(q, t, k, *a, **kw):
        calls.append((len(q), k))
        return real(q, t, k, *a, **kw)

    monkeypatch.setattr(acc, "top_k", spy)
    files = [(0, 0, [e(0)] * 6), (0, 0, [e(0)])] + [(p, p, [e(p)]) for p in range(1, 5) for _ in range(2)]
    vecs, fids, person, folder = [], [], [], []
    for n, (p, d, faces) in enumerate(files, 1):
        for v in faces:
            vecs.append(v)
            fids.append(n)
            person.append(p)
            folder.append(d)
    m = acc.measure(np.array(vecs, np.float32), np.array(fids), np.array(person), np.array(folder), MID, k=2)
    assert calls[0] == (len(vecs), 3)  # k + 1 for every face
    assert calls[1:] == [(6, 7)]  # wider only for the faces of the one file that can fill the k + 1 places
    assert (m.n_right, m.n_wrong, m.n_none) == (10, 0, 0)
