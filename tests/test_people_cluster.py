from __future__ import annotations

import numpy as np
import pytest

from pmm.config import FolderSettings, PeopleSettings
from pmm.people.cluster import condense_videos, group_faces, pick_reps
from pmm.people.folders import apply_kind_override, classify_folder
from pmm.people.source import FaceSet
from tests.people_fixtures import person_vec

RNG = np.random.default_rng(7)


def faceset(seeds_per_file: list[list[int]], quality: float = 0.9) -> FaceSet:
    """File i (id i+1) has one face per seed in seeds_per_file[i]."""
    vecs, files = [], []
    for i, seeds in enumerate(seeds_per_file):
        for s in seeds:
            vecs.append(person_vec(s, rng=RNG))
            files.append(i + 1)
    n = len(vecs)
    return FaceSet(np.arange(1, n + 1, dtype=np.int64), np.array(files, np.int64),
                   np.full(n, quality, np.float32), np.array(vecs, np.float32).reshape(n, 512))


def test_group_faces_separates_two_people():
    v = np.array([person_vec(1, rng=RNG) for _ in range(5)] + [person_vec(2, rng=RNG) for _ in range(5)])
    labels = group_faces(v, 0.45)
    assert len(set(labels[:5])) == 1 and len(set(labels[5:])) == 1 and labels[0] != labels[5]


def test_group_faces_small_inputs():
    assert group_faces(np.zeros((0, 512), np.float32), 0.45).tolist() == []
    assert group_faces(person_vec(1)[None, :], 0.45).tolist() == [0]


def test_condense_keeps_five_per_person_per_video():
    fs = faceset([[1] * 20 + [2] * 8, [3, 3, 3, 3, 3, 3, 3]])  # file 1 a video, file 2 an image
    out = condense_videos(fs, {1: "video", 2: "image"}, per_person=5, sim=0.45)
    assert (out.file_ids == 1).sum() == 10
    assert (out.file_ids == 2).sum() == 7


def test_pick_reps_spreads_and_skips_same_file():
    a = person_vec(1, 0.0)
    b = person_vec(1, 0.0)
    drift = person_vec(9, 0.0)
    side = (a + 0.6 * drift) / np.linalg.norm(a + 0.6 * drift)
    vecs = np.array([a, a, a, side, side], np.float32)
    quality = np.array([0.9, 0.8, 0.7, 0.6, 0.5], np.float32)
    files = np.array([1, 1, 2, 3, 4])
    rows = pick_reps(vecs, quality, files, 2)
    assert rows[0] == 0 and rows[1] in (3, 4)
    rows = pick_reps(vecs, quality, files, 8)
    assert len(rows) == 4 and not ({0, 1} <= set(rows))
    assert b is not None


FS, PS = FolderSettings(), PeopleSettings()


def classify(seeds_per_file, root_kind="person"):
    fs = faceset([s for s in seeds_per_file if s])
    files = list(range(1, len(seeds_per_file) + 1))
    # files without faces get ids after the faced ones
    return classify_folder(("person", "d"), root_kind, files, np.arange(len(fs)), fs, FS, PS)


@pytest.mark.parametrize("seeds,kind", [
    ([[1]] * 8 + [[2], [3]], "single"),
    ([[1]] * 5 + [[2]] * 5, "multi"),
    ([[1], [2], [3], [4]] * 2, "mixed"),
    ([[1], [1], []], "few"),
    ([[], []], "none"),
])
def test_kinds(seeds, kind):
    r = classify(seeds)
    assert r.kind == kind


def test_genre_is_always_mixed():
    assert classify([[1]] * 10, root_kind="genre").kind == "mixed"


def test_single_has_reps_from_majority_and_counts():
    r = classify([[1]] * 8 + [[2], [3]] + [[], []])
    assert r.kind == "single" and 1 <= len(r.rep_rows) <= 8
    assert (r.n_files, r.n_faced, r.n_faceless) == (12, 10, 2)
    assert r.majority_files == set(range(1, 9))


def test_override_to_single_picks_reps():
    fs = faceset([[1], [2], [3], [4], [1], [1]])
    r = classify_folder(("person", "d"), "person", list(range(1, 7)), np.arange(len(fs)), fs, FS, PS)
    assert r.kind == "mixed" and r.rep_rows == []
    o = apply_kind_override(r, "single", fs, PS)
    assert o.kind == "single" and len(o.rep_rows) >= 1 and o.majority_files == {1, 5, 6}


def test_face_cap_does_not_make_files_faceless():
    from dataclasses import replace
    capped = replace(PS, max_faces_per_folder=4)
    fs = faceset([[1]] * 6)
    r = classify_folder(("person", "d"), "person", list(range(1, 7)), np.arange(len(fs)), fs, FS, capped)
    assert (r.n_faced, r.n_faceless) == (6, 0) and r.kind == "single"
