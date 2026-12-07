"""The rules that turn probabilities into tags (no database, no model)."""
from __future__ import annotations

import numpy as np

from pmm.tags.judge import file_scene_hits, look_tags, scene_tags, share_label
from pmm.tags.vocab import Tag, Vocab


def tag(tid, kind, group, threshold=None):
    return Tag(tid, tid, kind, group, ("x",), threshold, kind == "look")


VOCAB = Vocab(
    tags=(
        tag("black", "look", "color"), tag("blonde", "look", "color"), tag("glasses", "look", "extra"),
        tag("beach", "scene", "place"), tag("indoor", "scene", "place"), tag("uniform", "scene", "wear"),
    ),
    exclusive=frozenset({"color", "place"}),
)


def thr(t: Tag) -> float:
    return t.threshold if t.threshold is not None else 0.5


def look(rows, common=0.6):
    """rows: one list of (black, blonde, glasses) per rep."""
    return {t.id: round(v, 4) for t, v in look_tags(np.array(rows, dtype=np.float32), VOCAB, thr, common)}


def test_look_common_rule():
    hit, miss = [0.9, 0.0, 0.0], [0.1, 0.0, 0.0]
    assert "black" in look([hit] * 3 + [miss] * 2)  # n=5: 3 of 5 is enough
    assert "black" not in look([hit] * 2 + [miss] * 3)  # 2 of 5 is not
    assert "black" in look([hit] * 2)  # n=2: both needed ...
    assert "black" not in look([hit, miss])  # ... one is not
    assert "black" in look([hit])  # n=1: the one
    assert look([]) == {}


def test_look_never_a_single_rep_unless_alone():
    hit, miss = [0.9, 0.0, 0.0], [0.1, 0.0, 0.0]
    assert "black" not in look([hit, miss, miss], common=0.3)  # n=3: 1 hit is not enough even at 0.3
    assert "black" in look([hit, hit, miss], common=0.3)


def test_exclusive_keeps_highest_mean():
    # both colours pass the common rule; blonde has the higher mean
    got = look([[0.6, 0.9, 0.0], [0.7, 0.8, 0.0], [0.6, 0.7, 0.0]])
    assert set(got) == {"blonde"}
    # a non-exclusive group keeps both
    both = look([[0.9, 0.0, 0.9]] * 2)
    assert set(both) == {"black", "glasses"}


def test_look_sorted_by_mean():
    out = look_tags(np.array([[0.6, 0.0, 0.9], [0.6, 0.0, 0.9]], dtype=np.float32), VOCAB, thr, 0.6)
    assert [t.id for t, _ in out] == ["glasses", "black"]


def test_threshold_of_a_tag_is_used():
    v = Vocab(tags=(tag("a", "look", "g", threshold=0.8), tag("b", "look", "h")), exclusive=frozenset())
    out = look_tags(np.array([[0.7, 0.7]], dtype=np.float32), v, thr, 0.6)
    assert [t.id for t, _ in out] == ["b"]


def test_video_needs_min_cells():
    cells = np.array([0] * 9)
    probs = np.zeros((9, 3))
    probs[:3, 0] = 0.9
    probs[:2, 1] = 0.9
    hits = file_scene_hits(probs, cells, np.array([0.5, 0.5, 0.5]), 3)
    assert hits.shape == (1, 3) and hits[0].tolist() == [True, False, False]
    # a photo (one row) needs only that row, whatever min_cells says
    one = file_scene_hits(np.array([[0.9, 0.1, 0.1]]), np.array([0]), lambda j: 0.5, 3)
    assert one[0].tolist() == [True, False, False]


def test_scene_share_threshold_and_exclusive():
    # 10 files: beach 4, indoor 5, uniform 2
    hits = np.zeros((10, 3), dtype=bool)
    hits[:4, 0] = True
    hits[:5, 1] = True
    hits[:2, 2] = True
    out = scene_tags(hits, VOCAB, 0.3)
    assert [(t.id, round(s, 2)) for t, s in out] == [("indoor", 0.5)]  # beach loses the exclusive pair, uniform < 0.3
    out = scene_tags(hits, VOCAB, 0.2)
    assert [t.id for t, _ in out] == ["indoor", "uniform"]
    assert scene_tags(np.zeros((0, 3), dtype=bool), VOCAB, 0.3) == []


def test_share_label_rounding():
    assert share_label(0.55) == "6割"
    assert share_label(1.0) == "10割"
    assert share_label(0.04) == "0割"
    assert share_label(0.45) == "5割"
    assert share_label(0.3) == "3割"
