"""Spec 2026-11-23-pre-tiles 5.1: the asks of pmm pre grouped into questions of tiles (pure function)."""
from __future__ import annotations

import numpy as np

from pmm.people.pre_tiles import Tile, make_questions

D = 140


def unit(**parts: float) -> np.ndarray:
    """A unit vector from named axes: unit(e0=0.7, e1=0.71) -> 0.7*e0 + 0.71*e1, normalised."""
    v = np.zeros(D, np.float32)
    for k, x in parts.items():
        v[int(k[1:])] = x
    return v / np.linalg.norm(v)


def tile(key, files, approved=False, first=True, anchor=None):
    """Tile `key` is group `key`; its anchor is its first file unless given."""
    files = tuple(files)
    return Tile(key=key, group=key, anchor=files[0] if anchor is None else anchor, approved=approved,
                files=files, first=first)


def means(*vecs):
    return np.stack(vecs).astype(np.float32)


def ask(tiles, m, rejected=None, join=0.55, max_tiles=60):
    return make_questions(tiles, m, rejected or {}, join, max_tiles)


def test_tiles_join_their_most_alike_group():
    # 0: b (4 files), 1: a ~ b 0.7, 2: c ~ b 0.6 (a~c 0.42), 3: d far
    m = means(unit(e0=1), unit(e0=0.7, e1=0.714), unit(e0=0.6, e2=0.8), unit(e3=1))
    tiles = [tile(0, [10, 11, 12, 13]), tile(1, [20, 21, 22]), tile(2, [30, 31]), tile(3, [40, 41])]
    assert ask(tiles, m) == [[0, 1, 2], [3]]


def test_a_weak_chain_does_not_join():
    # a~b 0.56 (each other's best), c's best is b at 0.50 -> c stands alone
    m = means(unit(e0=1), unit(e0=0.56, e1=0.828), unit(e0=0.5, e2=0.866))
    tiles = [tile(0, [10, 11, 12]), tile(1, [20, 21]), tile(2, [30, 31])]
    assert ask(tiles, m) == [[0, 1], [2]]


def test_a_chain_of_strong_links_does_not_reach_an_unlike_tile():  # 2026-11-23: questions chained across people
    # a (4 files) ~ b 0.70, b ~ c 0.71, but a ~ c 0: c is not asked with a
    m = means(unit(e0=1), unit(e0=0.7, e1=0.714), unit(e1=1))
    tiles = [tile(0, [10, 11, 12, 13]), tile(1, [20, 21, 22]), tile(2, [30, 31])]
    assert ask(tiles, m) == [[0, 1], [2]]


def test_every_tile_is_alike_its_question_anchor():
    # a long chain, each step 0.8: only the tiles within `join` of each question's anchor share it
    rng = np.random.default_rng(1)
    v = [unit(e0=1)]
    for i in range(1, 30):
        w = 0.8 * v[-1] + 0.6 * unit(**{f"e{i}": 1})
        v.append(w / np.linalg.norm(w))
    m = means(*v)
    tiles = [tile(i, [100 * i + k for k in range(2 + int(rng.integers(0, 3)))]) for i in range(30)]
    qs = ask(tiles, m)
    assert sorted(k for q in qs for k in q) == list(range(30))
    for q in qs:
        assert all(float(m[k] @ m[q[0]]) >= 0.55 for k in q)


def test_one_file_tiles_join_only_bigger_groups():
    m = means(unit(e0=1), unit(e0=0.9, e1=0.436))
    assert ask([tile(0, [10]), tile(1, [20])], m) == []  # one-file tiles alike 0.9: no question
    m = means(unit(e0=1), unit(e0=0.9, e1=0.436), unit(e0=0.7, e2=0.714))
    tiles = [tile(0, [10]), tile(1, [20]), tile(2, [30, 31, 32])]
    assert ask(tiles, m) == [[2, 0, 1]]  # each joins the 3-file group (0.70 and 0.63), the most alike first


def test_two_approved_people_never_share_a_question():  # Review Focus 3
    m = means(unit(e0=1), unit(e0=0.9, e1=0.436), unit(e0=0.95, e2=0.312))
    tiles = [tile(0, [10, 11], approved=True), tile(1, [20, 21], approved=True), tile(2, [30, 31, 32])]
    qs = ask(tiles, m)
    assert sorted(k for q in qs for k in q) == [0, 1, 2]
    assert not any(0 in q and 1 in q for q in qs)


def test_the_approved_tile_is_the_anchor():  # Review Focus 1
    m = means(unit(e0=1), unit(e0=0.8, e1=0.6))
    tiles = [tile(0, list(range(10, 20))), tile(1, [30], approved=True)]
    assert ask(tiles, m) == [[1, 0]]


def test_a_rejected_tile_stays_out_of_that_anchor():  # Review Focus 2: all its files rejected the anchor
    # 0: anchor tile (5 files); 1: alike 0.9 to it, both files said not to be file 10; 2: alike 0.7 to 1 only
    m = means(unit(e0=1), unit(e0=0.9, e1=0.436), unit(e0=0.3, e1=0.9, e2=0.316))
    tiles = [tile(0, [10, 11, 12, 13, 14]), tile(1, [20, 21]), tile(2, [30, 31])]
    qs = ask(tiles, m, rejected={20: {10}, 21: {10, 99}})
    assert [0] in qs and sorted(next(q for q in qs if 1 in q)) == [1, 2]
    # one file of the tile still open with the anchor: it may be asked there
    qs = ask(tiles, m, rejected={20: {10}})
    assert any(0 in q and 1 in q for q in qs)


def test_big_questions_are_split_and_lose_nothing():  # Review Focus 4
    # a star: 129 tiles each most alike the centre (0.8), alike each other 0.64
    m = means(unit(e0=1), *[unit(e0=0.8, **{f"e{i + 1}": 0.6}) for i in range(129)])
    tiles = [tile(0, [1000, 1001, 1002])] + [tile(i + 1, [2 * i + 10, 2 * i + 11]) for i in range(129)]
    qs = ask(tiles, m)
    assert [len(q) for q in qs] == [60, 60, 10]
    keys = [k for q in qs for k in q]
    assert sorted(keys) == list(range(130)) and qs[0][0] == 0


def test_later_asks_of_a_group_stand_alone():
    m = means(unit(e0=1))
    tiles = [tile(0, [10, 11, 12]), Tile(key=1, group=0, anchor=20, approved=False, files=(20, 21), first=False)]
    assert ask(tiles, m) == [[0], [1]]


def test_tiles_are_ordered_most_alike_the_anchor_first():
    m = means(unit(e0=1), unit(e0=0.6, e1=0.8), unit(e0=0.9, e2=0.436))
    tiles = [tile(0, [10, 11, 12, 13]), tile(1, [20, 21]), tile(2, [30, 31])]
    assert ask(tiles, m) == [[0, 2, 1]]


def test_tiles_of_one_approved_person_may_share_a_question():  # final review: one tile per (anchor, group)
    m = means(unit(e0=1), unit(e0=0.9, e1=0.436))
    tiles = [tile(0, [10, 11], approved=True, anchor=5), tile(1, [20, 21], approved=True, anchor=5)]
    assert ask(tiles, m) == [[0, 1]]


def test_an_approved_tile_without_files_anchors_but_is_not_asked_alone():  # final review, spec 5.1
    m = means(unit(e0=1), unit(e0=0.8, e1=0.6), unit(e3=1))
    tiles = [Tile(key=0, group=0, anchor=5, approved=True, files=(), first=True), tile(1, [20, 21]),
             Tile(key=2, group=2, anchor=6, approved=True, files=(), first=True)]
    assert ask(tiles, m) == [[0, 1]]


def test_a_cut_keeps_a_lone_one_file_tile():  # deferred minor 2: a piece of one one-file tile, a tile rejected there
    # C (3 files) with P 0.9, Q 0.85, R 0.8 (one file, said not to be Q's anchor): cut at 3 -> C P Q | R
    m = means(unit(e0=1), unit(e0=0.9, e1=0.436), unit(e0=0.85, e2=0.527), unit(e0=0.8, e3=0.6))
    tiles = [tile(0, [100, 101, 102]), tile(1, [200, 201]), tile(2, [300, 301]), tile(3, [400])]
    qs = ask(tiles, m, rejected={400: {300}}, max_tiles=3)
    assert sorted(k for q in qs for k in q) == [0, 1, 2, 3] and all(len(q) <= 3 for q in qs)
    assert not any(2 in q and 3 in q and q[0] == 2 for q in qs)  # never asked with the anchor it was said not to be
