"""The rules that turn model probabilities into tags. No database here: arrays in, tags out.

Columns of ``probs`` follow the vocabulary order of the look tags (or of the scene tags).
"""
from __future__ import annotations

import math
from collections.abc import Callable

import numpy as np

from pmm.tags.vocab import Tag, Vocab


def _of_kind(vocab: Vocab, kind: str) -> list[Tag]:
    return [t for t in vocab.tags if t.kind == kind]


def _keep_best_per_exclusive(vocab: Vocab, found: list[tuple[Tag, float]]) -> list[tuple[Tag, float]]:
    """In each exclusive group only the tag with the highest value stays (the earlier one on a tie)."""
    best: dict[str, tuple[Tag, float]] = {}
    for tag, value in found:
        if tag.group in vocab.exclusive and (tag.group not in best or value > best[tag.group][1]):
            best[tag.group] = (tag, value)
    out = [(t, v) for t, v in found if t.group not in vocab.exclusive or best[t.group][0] is t]
    return sorted(out, key=lambda tv: -tv[1])  # stable: ties keep the vocabulary order


def look_tags(probs: np.ndarray, vocab: Vocab, threshold_of: Callable[[Tag], float],
              common: float) -> list[tuple[Tag, float]]:
    """probs: (reps, look tags). A tag stays when at least `common` of the reps reach its threshold (at least
    two reps when there are two or more); its value is the mean probability over all reps."""
    tags = _of_kind(vocab, "look")
    probs = np.asarray(probs, dtype=np.float64)
    n = probs.shape[0]
    if n == 0 or not tags:
        return []
    if probs.shape[1] != len(tags):
        raise ValueError(f"probs has {probs.shape[1]} columns, the vocabulary has {len(tags)} look tags")
    need = 1 if n == 1 else max(2, math.ceil(common * n - 1e-9))  # a lone rep decides; otherwise never a single one
    found = []
    for j, tag in enumerate(tags):
        if int((probs[:, j] >= threshold_of(tag)).sum()) >= need:
            found.append((tag, float(probs[:, j].mean())))
    return _keep_best_per_exclusive(vocab, found)


def file_scene_hits(probs: np.ndarray, cells: np.ndarray, threshold_of: np.ndarray | Callable[[int], float],
                    min_cells: int) -> np.ndarray:
    """probs: (rows, scene tags); cells: the file number of each row (a photo has one row, a video up to nine).
    `threshold_of` gives the threshold of each scene column: an array, or a function of the column number.
    Returns a bool (files, scene tags): a file has a tag when at least `min_cells` of its rows reach the
    threshold (a file with fewer rows needs all of its rows)."""
    probs = np.asarray(probs, dtype=np.float64)
    cells = np.asarray(cells, dtype=np.int64)
    n_files = int(cells.max()) + 1 if cells.size else 0
    n_tags = probs.shape[1] if probs.ndim == 2 else 0
    thr = (np.asarray(threshold_of, dtype=np.float64) if isinstance(threshold_of, np.ndarray)
           else np.array([threshold_of(j) for j in range(n_tags)], dtype=np.float64))
    if n_files == 0:
        return np.zeros((0, n_tags), dtype=bool)
    over = probs >= thr[None, :]
    rows = np.bincount(cells, minlength=n_files)
    count = np.zeros((n_files, n_tags), dtype=np.int64)
    np.add.at(count, cells, over.astype(np.int64))
    need = np.minimum(min_cells, np.maximum(rows, 1))[:, None]
    return (count >= need) & (rows[:, None] > 0)


def scene_tags(hits: np.ndarray, vocab: Vocab, min_share: float) -> list[tuple[Tag, float]]:
    """hits: (files, scene tags). A tag stays when its share of the files is at least `min_share`."""
    tags = _of_kind(vocab, "scene")
    hits = np.asarray(hits, dtype=bool)
    if hits.shape[0] == 0 or not tags:
        return []
    if hits.shape[1] != len(tags):
        raise ValueError(f"hits has {hits.shape[1]} columns, the vocabulary has {len(tags)} scene tags")
    shares = hits.mean(axis=0)
    found = [(tag, float(shares[j])) for j, tag in enumerate(tags) if shares[j] >= min_share - 1e-9]
    return _keep_best_per_exclusive(vocab, found)


def share_label(share: float) -> str:
    """0.55 -> "6割", 1.0 -> "10割", 0.04 -> "0割" (half rounds up)."""
    return f"{int(share * 10 + 0.5 + 1e-9)}割"
