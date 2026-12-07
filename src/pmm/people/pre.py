"""Stage 2 (spec 2026-11-21-lumps-design 5.2, 6): Pre candidates for B, worked out again in full by pmm pre.

Pre faces are grouped across folders (pmm.people.pregroup). Each file goes to the group mainly in it; a file
with two or more main people, or a borderline one, is marked instead. A group's candidate is asked about one
anchor file: the file its approved files were approved with, or the file nearest the group's mean face. The
owner's answers (pre_links) are never touched here. The asks are then joined into questions of tiles
(pmm.people.pre_tiles, spec 2026-11-23-pre-tiles): one pre_questions row each, its asks the pre_candidates rows.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime
from statistics import median
from collections.abc import Callable

import numpy as np

from pmm.config import Settings
from pmm.people.pre_main import build_main
from pmm.people.pre_match import build_matches
from pmm.people.pre_tiles import Tile, make_questions
from pmm.people.pregroup import group_pre
from pmm.people.source import load_faces, load_targets
from pmm.structure.members import main_by_vecs


def pre_roots(settings: Settings) -> set[str]:
    return {r.name for r in settings.roots if r.kind == "unsorted"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _ask_group(files: dict[int, float], same: dict[int, int], rejected: dict[int, set[int]],
               approved_anchors: set[int], asks: list[tuple[int, int, dict[int, float], bool]],
               group: int = 0) -> None:
    """Questions for one group (file -> likeness to its mean), added to `asks` as (anchor, group, open files,
    first): one tile each (pre-tiles 5.1). `first`: the group's first ask with open files (only those are joined
    into questions). A group whose files are all answered with an approved anchor adds that anchor with no files:
    it is no tile, but it can be a question's anchor (pre-tiles 5.1).

    The anchor: the one most of the group's approved files were approved with; with none, the one most of its
    open files were said not to be (an answer the owner gave stays tied to its question, so a group rejected
    with X is not asked again around a new anchor); else the file nearest the mean. Files said not to be an
    approved person's are asked again on their own, around a new anchor; files rejected against a group's own
    anchor are not. Files said not to be another group's anchor that is not approved (all tiles unchecked in a
    question about that anchor) are asked again around their own anchor too."""
    made = False
    pool = {f: s for f, s in files.items() if f not in same}
    counts: dict[int, int] = {}
    for f in files:
        if f in same:
            counts[same[f]] = counts.get(same[f], 0) + 1
    if not pool and counts:
        asks.append((min(counts, key=lambda a: (-counts[a], a)), group, {}, True))
        return
    tried: set[int] = set()
    while pool:
        if counts and not tried:
            anchor = min(counts, key=lambda a: (-counts[a], a))
        else:
            said: dict[int, int] = {}
            for f in pool:
                for a in rejected.get(f, ()):
                    if a not in tried:
                        said[a] = said.get(a, 0) + 1
            if said:
                anchor = min(said, key=lambda a: (-said[a], a))
            else:
                left = [f for f in pool if f not in tried]
                if not left:
                    return
                anchor = min(left, key=lambda f: (-pool[f], f))
        tried.add(anchor)
        open_files = {f: s for f, s in pool.items() if anchor not in rejected.get(f, ())}
        if open_files:
            asks.append((anchor, group, open_files, not made))
            made = True
        if anchor not in approved_anchors and anchor in files:
            return  # the group's own anchor: what was said not to be it stays undecided
        pool = {f: s for f, s in pool.items() if anchor in rejected.get(f, ())}


def build_pre(conn: sqlite3.Connection, settings: Settings, store,
              now: Callable[[], str] = _now, scene_store=None, bar=None) -> dict[str, int]:
    roots = pre_roots(settings)
    targets = [t for t in load_targets(conn) if t.folder[0] in roots]
    faces = load_faces(conn, store, settings.people, {t.file_id for t in targets})
    st = {"faces": len(faces), "groups": 0, "candidates": 0, "candidates_more": 0, "open_files": 0,
          "combo": 0, "pending": 0}
    marks: dict[int, str] = {}
    means = np.zeros((0, 1), np.float32)
    members: dict[int, dict[int, float]] = {}  # group -> file -> likeness of its main face to the group mean
    if len(faces):
        p = settings.pre
        labels = group_pre(faces.vecs, p.group_sim, p.join_sim, p.max_group, owners=faces.file_ids)
        k = int(labels.max()) + 1
        st["groups"] = k
        sums = np.zeros((k, faces.vecs.shape[1]), np.float64)
        np.add.at(sums, labels, faces.vecs)
        means = (sums / np.maximum(np.linalg.norm(sums, axis=1, keepdims=True), 1e-12)).astype(np.float32)
        file_ids = {int(f) for f in faces.file_ids.tolist()}
        got = main_by_vecs(conn, faces, file_ids, means, list(range(k)), settings)
        for fid in sorted(file_ids):
            m = got.get(fid)
            if m is None or m["borderline"] or not m["people"]:
                marks[fid] = "pending"
            elif len(m["people"]) >= 2:
                marks[fid] = "combo"
            else:
                g = m["people"][0]
                members.setdefault(g, {})[fid] = m["best"][g][0]
    same: dict[int, int] = {}  # file -> its anchor (the latest 'same')
    for fid, anchor in conn.execute(
            "SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='same' ORDER BY decided_at, rowid"):
        same[fid] = anchor
    different = {(f, a) for f, a in conn.execute("SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='different'")}
    approved_anchors = set(same.values())
    # (anchor, group, open file -> likeness, first): one tile each, even when two groups point at one anchor
    asks: list[tuple[int, int, dict[int, float], bool]] = []
    rejected: dict[int, set[int]] = {}  # file -> anchors it was said not to be
    for f, a in different:
        rejected.setdefault(f, set()).add(a)
    for g, files in sorted(members.items()):
        _ask_group(files, same, rejected, approved_anchors, asks, g)
    # pre-tiles 5.1: the asks are the tiles, joined into questions. A file not in a question stays undecided
    tiles = [Tile(key=i, group=g, anchor=a, approved=a in approved_anchors, files=tuple(sorted(fs)), first=first)
             for i, (a, g, fs, first) in enumerate(asks)]
    qs = make_questions(tiles, means, rejected, settings.pre.ask_join, settings.pre.ask_max_tiles) if tiles else []
    quality: dict[int, float] = {}
    for f, q in zip(faces.file_ids.tolist(), faces.quality.tolist(), strict=True):
        quality[int(f)] = max(quality.get(int(f), 0.0), float(q))
    rows = []  # (question anchor, [(anchor, approved, files, representative)])
    for q in qs:
        out = []
        for i in q:
            files = asks[i][2]
            if not files:
                continue  # an approved person with nothing open: the question's anchor, no tile
            rep = min(files, key=lambda f: (-files[f], -quality.get(f, 0.0), f))  # nearest its group mean
            out.append((tiles[i].anchor, int(tiles[i].approved), files, rep))
        rows.append((tiles[q[0]].anchor, out))
    st["questions"] = len(rows)
    st["tiles"] = st["candidates"] = sum(len(r[1]) for r in rows)
    st["candidates_more"] = sum(t[1] for r in rows for t in r[1])
    st["open_files"] = sum(len(t[2]) for r in rows for t in r[1])
    st["combo"] = sum(1 for v in marks.values() if v == "combo")
    st["pending"] = sum(1 for v in marks.values() if v == "pending")
    conn.execute("DELETE FROM pre_candidate_files")
    conn.execute("DELETE FROM pre_candidates")
    conn.execute("DELETE FROM pre_questions")
    conn.execute("DELETE FROM pre_file_marks")
    run = conn.execute("INSERT INTO pre_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                       (now(), json.dumps(asdict(settings.pre)), json.dumps(st))).lastrowid
    from pmm.lumps.scene import build_scene_pairs

    if bar is not None:  # the scene pairs and the matching show as their own phases (pmm pre)
        bar.phase("シーンの組")
    t0 = time.monotonic()
    st["scene_pairs"] = build_scene_pairs(conn, settings, scene_store, run)
    st["scene_seconds"] = round(time.monotonic() - t0, 1)
    if bar is not None:
        bar.phase("Pre の照合")
    for q_anchor, tiles_of in rows:
        qid = conn.execute("INSERT INTO pre_questions(run_id, anchor_file_id, n_tiles, n_files) VALUES (?,?,?,?)",
                           (run, q_anchor, len(tiles_of), sum(len(t[2]) for t in tiles_of))).lastrowid
        for rank, (anchor, approved, files, rep) in enumerate(tiles_of):
            cid = conn.execute(
                "INSERT INTO pre_candidates(run_id, anchor_file_id, approved, n_open, score, question_id, rep_file_id,"
                " tile_rank) VALUES (?,?,?,?,?,?,?,?)",
                (run, anchor, approved, len(files), float(median(files.values())), qid, rep, rank)).lastrowid
            conn.executemany("INSERT INTO pre_candidate_files(candidate_id, file_id, sim) VALUES (?,?,?)",
                             [(cid, f, float(s)) for f, s in files.items()])
    conn.executemany("INSERT INTO pre_file_marks(file_id, mark) VALUES (?,?)", sorted(marks.items()))
    # stage 3: the people each Pre person may be, and who is mainly in the marked files, in the same transaction
    units: list = []
    st.update(build_matches(conn, settings, store, faces, {t.file_id for t in targets}, run, units_out=units))
    st.update(build_main(conn, settings, faces, units))
    conn.execute("UPDATE pre_runs SET stats_json=? WHERE id=?", (json.dumps(st), run))
    conn.commit()
    return st
