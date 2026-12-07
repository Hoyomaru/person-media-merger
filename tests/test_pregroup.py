"""Stage 2: grouping Pre faces across folders (centroid assignment, then joining alike group means)."""
from __future__ import annotations

import numpy as np

from pmm.people.pregroup import group_pre
from tests.people_fixtures import person_vec


def two_people(n, rng):
    """n faces near each of two far-apart centres."""
    return np.stack([person_vec(1, 0.6, rng) for _ in range(n)] + [person_vec(2, 0.6, rng) for _ in range(n)])


def test_two_people_make_two_groups():
    v = two_people(30, np.random.default_rng(3))
    labels = group_pre(v, 0.45, 0.60, 300)
    assert len(set(labels[:30])) == 1 and len(set(labels[30:])) == 1 and labels[0] != labels[30]


def test_join_puts_split_halves_of_one_person_together():
    rng = np.random.default_rng(4)
    v = np.stack([person_vec(5, 1.3, rng) for _ in range(60)])  # noisy (faces ~0.37 alike): the first pass splits it
    assert len(set(group_pre(v, 0.45, 0.60, 300))) < len(set(group_pre(v, 0.45, 1.01, 300)))


def test_empty_and_one():
    assert len(group_pre(np.zeros((0, 512), np.float32), 0.45, 0.6, 300)) == 0
    assert group_pre(np.ones((1, 512), np.float32) / np.sqrt(512), 0.45, 0.6, 300).tolist() == [0]


def test_labels_are_dense_from_zero():
    v = two_people(10, np.random.default_rng(5))
    labels = group_pre(v, 0.45, 0.60, 300)
    assert sorted(set(labels.tolist())) == list(range(len(set(labels.tolist()))))


def test_a_joined_group_over_max_group_files_keeps_its_groups_before_joining():
    v = two_people(30, np.random.default_rng(6))
    assert len(set(group_pre(v, 0.45, -1.0, 300).tolist())) == 1  # everything joins
    assert len(set(group_pre(v, 0.45, -1.0, 10).tolist())) == 2  # 60 files > 10: not joined


def test_max_group_counts_files_not_faces():
    v = two_people(30, np.random.default_rng(6))
    files = np.arange(60) // 10  # six files of ten faces each (a video's frames)
    assert len(set(group_pre(v, 0.45, -1.0, 10, owners=files).tolist())) == 1
    assert len(set(group_pre(v, 0.45, -1.0, 5, owners=files).tolist())) == 2
