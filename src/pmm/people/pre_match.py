"""Stage 3: the people each Pre person may be (spec 2026-11-21-lumps-design 5.5), worked out again by pmm pre.

A Pre person with no destination yet is compared with every person of the person roots (their 1b
representatives) and with every Pre person the owner made a new person, most alike first. The people its
members' retreated duplicates were with come first, alike or not (the owner's call: those are asked first).
People a member was said not to be are left out.
"""
from __future__ import annotations

import json
import sqlite3

import numpy as np

from pmm.config import Settings
from pmm.db import rows_in
from pmm.people.cluster import pick_reps
from pmm.people.decisions import Persons
from pmm.people.pre_people import destinations, is_new_key
from pmm.people.score import Unit, pair_score
from pmm.people.source import FaceSet, FolderKey, load_faces, load_targets


def _reps(faces: FaceSet, rows: list[int], n: int) -> list[int]:
    if len(rows) <= n:
        return rows
    picked = pick_reps(faces.vecs[rows], faces.quality[rows], faces.file_ids[rows], n)
    return [rows[i] for i in picked]


def _members(heads: dict[int, int], dest: dict[int, dict]) -> dict[int, list[int]]:
    """Head (or lone answered file) -> its files."""
    out: dict[int, list[int]] = {}
    for f, h in heads.items():
        out.setdefault(h, []).append(f)
    for g in dest:
        out.setdefault(g, [g])
    return {g: sorted(fs) for g, fs in out.items()}


def person_units(conn: sqlite3.Connection, settings: Settings, store, persons: Persons, *,
                 pre_faces: FaceSet | None = None, heads: dict[int, int] | None = None,
                 dest: dict[int, dict] | None = None) -> list[Unit]:
    """What a Pre person is matched against: one unit per 1b person of the person roots (its people_reps faces,
    up to reps_per_folder picked with pick_reps, as build_units does), and one per Pre person the owner made a
    new person (new_key; its members' faces). `pre_faces`, `heads` (link_heads) and `dest` (destinations): when
    the caller has them already, so the Pre faces are not read twice."""
    from pmm.people.pre_decisions import link_heads
    from pmm.people.pre import pre_roots

    ps = settings.people
    person_roots = {r.name for r in settings.roots if r.kind == "person"}
    reps: dict[FolderKey, list[tuple[FolderKey, int]]] = {}
    kinds: dict[FolderKey, str] = {}
    for root, rel, kind, face_id in conn.execute(
            "SELECT f.root, f.rel_dir, f.est_kind, r.face_id FROM people_reps r JOIN people_folders f"
            " ON f.id=r.folder_id ORDER BY f.root, f.rel_dir, r.face_id"):
        if root in person_roots:
            key = (root, rel)
            kinds[key] = kind
            reps.setdefault(persons.person_of(key), []).append((key, face_id))
    units: list[Unit] = []
    if reps and store is not None:
        ids = sorted({f for v in reps.values() for _, f in v})
        files = {r[0] for r in rows_in(conn, "SELECT DISTINCT file_id FROM faces WHERE id IN ({marks})", ids)}
        faces = load_faces(conn, store, ps, files)
        row_of = {int(f): i for i, f in enumerate(faces.face_ids.tolist())}
        for pkey, got in sorted(reps.items()):
            rows = [row_of[f] for _, f in got if f in row_of]
            owner = {row_of[f]: k for k, f in got if f in row_of}
            if not rows:
                continue
            rows = _reps(faces, rows, ps.reps_per_folder)
            folders = sorted({k for k, _ in got})
            units.append(Unit(key=pkey, folders=folders, rep_vecs=faces.vecs[rows],
                              rep_face_ids=[int(faces.face_ids[r]) for r in rows], rep_folder=[owner[r] for r in rows],
                              has_few=len(folders) == 1 and kinds.get(folders[0]) == "few"))

    if heads is None:
        roots = pre_roots(settings)
        heads = link_heads(conn, {t.file_id for t in load_targets(conn) if t.folder[0] in roots})
    if dest is None:
        dest = destinations(conn, settings, heads, persons)
    new = {g: d["key"] for g, d in dest.items() if d["key"] is not None and is_new_key(d["key"])}
    if not new:
        return units
    members = _members(heads, dest)
    if pre_faces is None:
        pre_faces = load_faces(conn, store, ps, {f for g in new for f in members.get(g, [g])})
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(pre_faces.file_ids.tolist()):
        rows_of.setdefault(int(fid), []).append(row)
    by_key: dict[FolderKey, list[int]] = {}
    for g, key in new.items():
        by_key.setdefault(key, []).extend(r for f in members.get(g, [g]) for r in rows_of.get(f, []))
    for key, all_rows in sorted(by_key.items()):
        if not all_rows:
            continue
        rows = _reps(pre_faces, sorted(all_rows), ps.reps_per_folder)
        units.append(Unit(key=key, folders=[key], rep_vecs=pre_faces.vecs[rows],
                          rep_face_ids=[int(pre_faces.face_ids[r]) for r in rows], rep_folder=[key] * len(rows),
                          has_few=False))
    return units


def _scores(reps: np.ndarray, vecs: np.ndarray, owner: np.ndarray, starts: np.ndarray,
            sizes: np.ndarray) -> np.ndarray:
    """pair_score's score of `reps` against every unit at once (units' faces stacked in `vecs`, unit i's rows
    from starts[i], sizes[i] of them, owner[row] = its unit)."""
    k = len(starts)
    s = reps @ vecs.T
    best_b = s.max(0)
    best_a = np.maximum.reduceat(s, starts, axis=1)  # (faces of reps, units)
    top = np.full((6, k), -np.inf, np.float32)
    ta = -np.sort(-best_a, axis=0)[:3]
    top[:len(ta)] = ta
    order = np.lexsort((-best_b, owner))
    pos = np.arange(len(order)) - starts[owner[order]]
    keep = pos < 3
    top[3 + pos[keep], owner[order][keep]] = best_b[order][keep]
    top = -np.sort(-top, axis=0)
    m = np.minimum(np.minimum(3, len(reps)), sizes)
    return np.cumsum(top, axis=0)[m - 1, np.arange(k)] / m


def match_pre(pre_reps: dict[int, np.ndarray], person_units: list[Unit], rejected: dict[int, set[FolderKey]],
              dups: dict[int, list[FolderKey]], top: int, review_threshold: float,
              scenes: dict[int, list[FolderKey]] | None = None) -> list[tuple]:
    """Candidate rows per Pre person (head -> its representative faces): the people of its members' retreated
    duplicates first (`dups`: head -> people, via_dup=1, alike or not, not counted in `top`), then the `top` most
    alike other people by pair_score. Right after the dup people come the people of the files its members' scenes
    are alike (`scenes`: head -> people, via_scene=1, also not counted in `top`; a person both dup and scene has
    both flags). People in `rejected` (head -> people a member was said not to be) are left
    out. Rows: (head_file_id, rank, person_root, person_dir, score, n_matched, n_reps, via_dup, via_scene)."""
    units = [u for u in person_units if len(u.rep_vecs)]
    by_key = {u.key: u for u in units}
    if units:
        vecs = np.concatenate([u.rep_vecs for u in units]).astype(np.float32)
        sizes = np.array([len(u.rep_vecs) for u in units], np.int64)
        starts = np.concatenate([[0], np.cumsum(sizes)[:-1]]).astype(np.int64)
        owner = np.repeat(np.arange(len(units)), sizes)
    out: list[tuple] = []
    for head in sorted(pre_reps):
        reps = np.asarray(pre_reps[head], np.float32)
        no = rejected.get(head, set())

        def row(key: FolderKey, rank: int, via: int, via_scene: int = 0) -> tuple:
            u = by_key.get(key)
            if u is None or not len(reps):  # noqa: B023 -- row() is called in this same iteration
                return head, rank, key[0], key[1], None, 0, 0, via, via_scene  # noqa: B023 -- row() is called in this same iteration
            s, m, n, _ = pair_score(reps, u.rep_vecs, review_threshold)  # noqa: B023 -- row() is called in this same iteration
            return head, rank, key[0], key[1], s, m, n, via, via_scene  # noqa: B023 -- row() is called in this same iteration

        by_dup = [k for k in dict.fromkeys(dups.get(head, [])) if k not in no]
        by_scene = [k for k in dict.fromkeys((scenes or {}).get(head, [])) if k not in no]
        first = by_dup + [k for k in by_scene if k not in by_dup]
        out += [row(k, i, int(k in by_dup), int(k in by_scene)) for i, k in enumerate(first)]
        if not len(reps) or not units:
            continue
        skip = no | set(first)
        scores = _scores(reps, vecs, owner, starts, sizes)
        ranked = sorted((-float(scores[i]), u.key) for i, u in enumerate(units) if u.key not in skip)
        out += [row(k, len(first) + i, 0) for i, (_, k) in enumerate(ranked[:top])]
    return out


def _scene_people(conn: sqlite3.Connection, settings: Settings, persons: Persons, undecided: set[int],
                  members: dict[int, list[int]], rejected: dict[int, set[FolderKey]]) -> dict[int, list[FolderKey]]:
    """Pre person head -> the people (1b keys) of the sources its members' scenes are alike (scene_sources at
    [scene] ask), best likeness first, less the people the head was said not to be. A source's destination is read
    from the lumps as last assembled (pmm pre reassembles right after)."""
    from pmm.lumps.scene import _pairs_of, scene_sources

    targets = {f for h in undecided for f in members.get(h, [])}
    if not targets:
        return {}
    others = sorted({o for got in _pairs_of(conn, targets).values() for o, _ in got})
    cache: dict[int, tuple] = {}
    for i in range(0, len(others), 900):
        chunk = others[i:i + 900]
        for r in conn.execute(
                "SELECT f.file_id, l.dest, l.person_root, l.person_dir, l.combo, l.why FROM lump_files f"
                " JOIN lumps l ON l.id=f.lump_id JOIN files x ON x.id=f.file_id"
                f" WHERE x.present=1 AND f.file_id IN ({','.join('?' * len(chunk))})", chunk):
            if r[5] != "scene":
                cache[r[0]] = tuple(r[1:5])
    sources = scene_sources(conn, settings, persons, targets, cache.get)
    out: dict[int, list[FolderKey]] = {}
    for h in sorted(undecided):
        got = sorted(((-sim, d) for f in members.get(h, []) for _, sim, d in sources.get(f, [])),
                     key=lambda x: x[0])
        keys: list[FolderKey] = []
        for _, d in got:
            people = ([(d[1], d[2])] if d[0] == "person"
                      else [(str(k[0]), str(k[1])) for k in json.loads(d[3])])
            keys += [k for k in people if k not in rejected.get(h, set())]
        if keys:
            out[h] = list(dict.fromkeys(keys))
    return out


def build_matches(conn: sqlite3.Connection, settings: Settings, store, faces: FaceSet, present: set[int],
                  run_id: int, units_out: list[Unit] | None = None) -> dict[str, int]:
    """Write pre_match_candidates again for `run_id` (no commit). `faces`: the Pre faces build_pre loaded;
    `present`: the Pre files it worked on. Returns match_heads and match_dup. `units_out`: given, the
    person_units worked out here are added to it (build_pre asks the main people of Pre files against them)."""
    from pmm.lumps.dups import dup_people
    from pmm.people.pre_decisions import link_heads

    ps = settings.people
    persons = Persons.load(conn)
    heads = link_heads(conn, present)
    dest = destinations(conn, settings, heads, persons)
    units = None
    if units_out is not None:
        units = person_units(conn, settings, store, persons, pre_faces=faces, heads=heads, dest=dest)
        units_out.extend(units)
    undecided = {h for h in set(heads.values()) if h not in dest}
    conn.execute("DELETE FROM pre_match_candidates")
    if not undecided:
        return {"match_heads": 0, "match_dup": 0}
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(int(fid), []).append(row)
    members = _members(heads, {})
    pre_reps: dict[int, np.ndarray] = {}
    for h in sorted(undecided):
        rows = sorted(r for f in members.get(h, []) for r in rows_of.get(f, []))
        rows = _reps(faces, rows, ps.reps_per_folder)
        pre_reps[h] = faces.vecs[rows] if rows else np.zeros((0, faces.vecs.shape[1]), np.float32)
    rejected: dict[int, set[FolderKey]] = {}
    for fid, root, rel in conn.execute(
            "SELECT file_id, person_root, person_dir FROM pre_person_links WHERE verdict='different'"):
        h = heads.get(fid)
        if h in undecided:
            key = (root, rel)
            rejected.setdefault(h, set()).add(key if is_new_key(key) else persons.person_of(key))
    dups: dict[int, list[FolderKey]] = {}
    for fid, keys in dup_people(conn, settings, persons).items():
        h = heads.get(fid)
        if h in undecided:
            dups.setdefault(h, []).extend(keys)
    if units is None:
        units = person_units(conn, settings, store, persons, pre_faces=faces, heads=heads, dest=dest)
    scenes = _scene_people(conn, settings, persons, undecided, members, rejected)
    rows = match_pre(pre_reps, units, rejected, dups, settings.pre.match_top, ps.review_threshold, scenes)
    conn.executemany(
        "INSERT INTO pre_match_candidates(run_id, head_file_id, rank, person_root, person_dir, score, n_matched,"
        " n_reps, via_dup, via_scene) VALUES (?,?,?,?,?,?,?,?,?,?)", [(run_id, *r) for r in rows])
    return {"match_heads": len({r[0] for r in rows}), "match_dup": len({r[0] for r in rows if r[7]})}
