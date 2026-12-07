"""Stage 2 questions of tiles (spec 2026-11-23-pre-tiles 5.1): the asks of pmm pre grouped into questions.

A tile is one ask (an anchor and its open files). Each group's first ask joins the one most alike group (their
mean faces) at least `join` alike. Best links still chain (a ~ b, b ~ c, yet a and c unlike), so each joined tree
is split again: a question's tiles are all at least `join` alike its anchor tile (2026-11-23). A tile of one file joins only
a tile of two or more (or an approved person's). Two approved Pre people are never in one question (tiles of one
approved person may be: a tile is one group's ask, so one person can have several), and a tile whose open files were all said
not to be a question's anchor is never in that question: such a link is passed over for the tile's next most alike.
A question over `max_tiles` tiles is cut, the most alike its anchor tile first. Pure: no database, no files.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

TOP = 16  # links tried per tile, most alike first (no n x n of tiles is kept)
BLOCK = 1024  # tiles compared at once


@dataclass(frozen=True)
class Tile:
    key: int
    group: int  # the row of `means` for this tile
    anchor: int  # the file the tile's own ask is about
    approved: bool  # the anchor already has approved files (an approved Pre person)
    files: tuple[int, ...]  # open files; none: an approved person whose files are all answered (it only anchors)
    first: bool  # the group's first ask (later asks, around new anchors, stand alone)


def _rejected_by_all(files: tuple[int, ...], rejected: dict[int, set[int]]) -> frozenset[int]:
    """Anchors every one of `files` was said not to be."""
    out: set[int] | None = None
    for f in files:
        s = rejected.get(f)
        if not s:
            return frozenset()
        out = set(s) if out is None else out & s
        if not out:
            return frozenset()
    return frozenset(out or ())


def _links(vecs: np.ndarray, big: list[bool], join: float) -> list[tuple[float, int, int]]:
    """(likeness, from, to) for each tile's TOP most alike `big` tiles, at least `join` alike."""
    targets = np.array([i for i, b in enumerate(big) if b], np.int64)
    out: list[tuple[float, int, int]] = []
    if not len(targets):
        return out
    tv = vecs[targets]
    for lo in range(0, len(vecs), BLOCK):
        sims = vecs[lo:lo + BLOCK] @ tv.T
        for r in range(sims.shape[0]):
            row = sims[r]
            i = lo + r
            k = min(TOP + 1, len(targets))
            idx = np.argpartition(-row, k - 1)[:k] if k < len(targets) else np.arange(len(targets))
            for c in idx:
                j = int(targets[c])
                s = float(row[c])
                if j != i and s >= join:
                    out.append((s, i, j))
    out.sort(key=lambda e: (-e[0], e[1], e[2]))
    return out


def _lead(nodes: list[Tile], idx: list[int]) -> int:
    """The anchor tile: an approved one (the one with the most open files), else the one with the most open files."""
    return min(idx, key=lambda i: (not nodes[i].approved, -len(nodes[i].files), nodes[i].key))


def make_questions(tiles: list[Tile], means: np.ndarray, rejected: dict[int, set[int]], join: float,
                   max_tiles: int) -> list[list[int]]:
    """Questions as lists of tile keys, the anchor tile first, then the most alike the anchor's group first.
    `means[group]`: unit mean faces. `rejected[file]`: anchors the file was said not to be. A question with only
    one open file in all (and no approved tile), or with none, is not made: that file stays undecided."""
    nodes = [t for t in tiles if t.first]
    rej = [_rejected_by_all(t.files, rejected) for t in nodes]
    vecs = np.asarray(means, np.float32)[[t.group for t in nodes]] if nodes else np.zeros((0, 1), np.float32)
    parent = list(range(len(nodes)))
    members = [[i] for i in range(len(nodes))]
    lead = list(range(len(nodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    used = [False] * len(nodes)
    for _s, i, j in _links(vecs, [len(t.files) >= 2 or t.approved for t in nodes], join):
        if used[i]:
            continue
        ri, rj = find(i), find(j)
        if ri == rj:
            used[i] = True
            continue
        li, lj = nodes[lead[ri]], nodes[lead[rj]]
        if li.approved and lj.approved and li.anchor != lj.anchor:
            continue  # two approved Pre people
        both = members[ri] + members[rj]
        new = _lead(nodes, [lead[ri], lead[rj]])
        anchor = nodes[new].anchor
        if any(anchor in rej[m] for m in both):
            continue  # a tile said not to be this anchor
        if len(members[ri]) < len(members[rj]):
            ri, rj = rj, ri
        parent[rj] = ri
        members[ri] = both
        members[rj] = []
        lead[ri] = new
        used[i] = True

    def askable(idx: list[int]) -> bool:
        return sum(len(nodes[i].files) for i in idx) >= (1 if any(nodes[i].approved for i in idx) else 2)

    def stars(comp: list[int]) -> list[list[int]]:
        """A joined tree split so every tile is at least `join` alike its question's anchor tile: best links chain
        (a ~ b, b ~ c, yet a and c unlike), so on a large Pre a tree reaches across many people. The anchor tile
        takes the tiles alike it (not another approved person's, not one said not to be it; only a tile of two or
        more files, or an approved one, takes others); the rest are split again around their own anchor tile."""
        out, left = [], list(comp)
        while left:
            top = _lead(nodes, left)
            t = nodes[top]
            takes = len(t.files) >= 2 or t.approved
            mine = [top] + [i for i in left if i != top and takes and float(vecs[i] @ vecs[top]) >= join
                            and not (nodes[i].approved and t.approved and nodes[i].anchor != t.anchor)
                            and t.anchor not in rej[i]]
            out.append(mine)
            left = [i for i in left if i not in set(mine)]
        return out

    comps: list[list[list[int]]] = []  # per question around one anchor tile: its pieces (node indexes), cut to max_tiles
    for r in range(len(nodes)):
        if find(r) != r:
            continue
        for star in stars(members[r]):
            if len(star) <= max_tiles:
                comps.append([star])
                continue
            top = star[0]
            order = [top] + sorted(star[1:], key=lambda i: (-float(vecs[i] @ vecs[top]), nodes[i].key))
            pieces = [order[k:k + max_tiles] for k in range(0, len(order), max_tiles)]
            if len(pieces[-2]) > 1 and not askable(pieces[-1]):
                pieces[-1].insert(0, pieces[-2].pop())  # a last piece of one lone file would not be asked
            comps.append(pieces)

    questions: list[list[Tile]] = []
    for pieces in comps:
        tops = [_lead(nodes, p) for p in pieces]
        kept = [[i for i in p if i == top or nodes[top].anchor not in rej[i]] for p, top in zip(pieces, tops, strict=True)]
        for p, top in zip(pieces, tops, strict=True):
            for i in p:
                if i != top and nodes[top].anchor in rej[i]:  # only after a cut: another piece with room, else alone
                    home = next((q for q, t in zip(kept, tops, strict=True) if len(q) < max_tiles and nodes[t].anchor not in rej[i]),
                                None)
                    if home is None:
                        kept.append([i])
                        tops.append(i)
                    else:
                        home.append(i)
        for keep, top in zip(kept, tops, strict=True):
            sims = {i: float(vecs[i] @ vecs[top]) for i in keep}
            rest = sorted((i for i in keep if i != top), key=lambda i: (-sims[i], nodes[i].key))
            questions.append([nodes[top]] + [nodes[i] for i in rest])
    questions += [[t] for t in tiles if not t.first]
    questions = [q for q in questions if sum(len(t.files) for t in q) >= (1 if any(t.approved for t in q) else 2)]
    questions.sort(key=lambda q: (-sum(len(t.files) for t in q), q[0].key))
    return [[t.key for t in q] for q in questions]
