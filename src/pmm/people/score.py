"""Scores between folders (or people) and the four kinds of stage 1b proposals.

A unit is one person as the decisions stand: a folder on its own, or the folders joined by "same". Each unit has
up to `reps_per_folder` representative faces; units are compared by their representatives only.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

import sqlite3

from pmm.config import FolderSettings, PeopleSettings, Settings
from pmm.people.cluster import pick_reps
from pmm.people.decisions import Persons
from pmm.people.folders import FolderResult
from pmm.people.source import FaceSet, FolderKey, Target

LANE_ORDER = ("pairs", "files", "mix", "kinds")
_CPU_BLOCK = 1024  # query rows per block in the CPU search


@dataclass
class Unit:
    key: FolderKey
    folders: list[FolderKey]
    rep_vecs: np.ndarray
    rep_face_ids: list[int]
    rep_folder: list[FolderKey]
    has_few: bool


@dataclass
class Proposal:
    lane: str
    sub: str
    a: FolderKey
    b: FolderKey | None
    file_id: int | None
    score: float | None
    n_matched: int
    n_reps: int
    person_level: bool
    matches: list[tuple[int, int, float]] = field(default_factory=list)  # (face id, face id, similarity)


def pair_score(a: np.ndarray, b: np.ndarray, review_threshold: float):
    """(score, n_matched, n_reps, matches). Score: the mean of the m best "best match" similarities taken from
    both sides (m = min(3, |a|, |b|)). Matches: each face of the side with fewer faces with its best partner,
    as (row in a, row in b, similarity), most alike first."""
    s = a @ b.T
    best_a, best_b = s.max(1), s.max(0)
    m = min(3, len(a), len(b))
    score = float(np.sort(np.concatenate([best_a, best_b]))[::-1][:m].mean())
    if len(a) <= len(b):
        pairs = [(i, int(s[i].argmax()), float(best_a[i])) for i in range(len(a))]
    else:
        pairs = [(int(s[:, j].argmax()), j, float(best_b[j])) for j in range(len(b))]
    pairs.sort(key=lambda t: -t[2])
    n_matched = sum(1 for p in pairs if p[2] >= review_threshold)
    return score, n_matched, len(pairs), pairs


def top_k(queries: np.ndarray, targets: np.ndarray, k: int, use_gpu: bool = True, rescore_on_gpu: bool = False):
    """The k most alike target rows per query row (inner product), best first; same shape as gpu_top_k."""
    if use_gpu:
        from pmm.dup.knn import GpuSearchUnavailable, gpu_top_k
        try:
            return gpu_top_k(queries, targets, k, rescore_on_gpu=rescore_on_gpu)
        except GpuSearchUnavailable:
            pass
    q = np.ascontiguousarray(queries, np.float32)
    t = np.ascontiguousarray(targets, np.float32)
    sims = np.full((len(q), k), -np.inf, np.float32)
    idx = np.full((len(q), k), -1, np.int64)
    kk = min(k, len(t))
    if kk == 0:
        return sims, idx
    for s in range(0, len(q), _CPU_BLOCK):
        block = q[s:s + _CPU_BLOCK] @ t.T
        part = np.argpartition(-block, kk - 1, axis=1)[:, :kk]
        vals = np.take_along_axis(block, part, 1)
        o = np.argsort(-vals, axis=1, kind="stable")
        idx[s:s + len(block), :kk] = np.take_along_axis(part, o, 1)
        sims[s:s + len(block), :kk] = np.take_along_axis(vals, o, 1)
    return sims, idx


def build_units(results: dict[FolderKey, FolderResult], faces: FaceSet, persons: Persons,
                settings: PeopleSettings) -> list[Unit]:
    """One unit per person, from the folders that have representatives (one-person and few-face folders, and
    person-root folders that look mixed)."""
    groups: dict[FolderKey, list[FolderKey]] = {}
    for key, r in results.items():
        if r.rep_rows:
            groups.setdefault(persons.person_of(key), []).append(key)
    units = []
    for pkey, folders in sorted(groups.items()):
        folders.sort()
        rows = [row for f in folders for row in results[f].rep_rows]
        owner = {row: f for f in folders for row in results[f].rep_rows}
        if len(rows) > settings.reps_per_folder:
            picked = pick_reps(faces.vecs[rows], faces.quality[rows], faces.file_ids[rows], settings.reps_per_folder)
            rows = [rows[i] for i in picked]
        units.append(Unit(
            key=pkey, folders=folders, rep_vecs=faces.vecs[rows], rep_face_ids=[int(faces.face_ids[r]) for r in rows],
            rep_folder=[owner[r] for r in rows], has_few=len(folders) == 1 and results[folders[0]].kind == "few",
        ))
    return units


SINGLE_REPS = 5  # faces of a one-file person used as its representatives (spec 1c-3 2.4)


def single_units(conn: sqlite3.Connection, faces: FaceSet, settings: PeopleSettings,
                 persons: Persons | None = None) -> list[Unit]:
    """One unit per fixed one-file person (persons.single=1, not merged): its representatives are the faces of its
    'single' file (after the cut-offs, best quality first, at most SINGLE_REPS); its place is the original folder
    kept in person_folders, so the pair and file lanes can propose a second file to it."""
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(int(fid), []).append(row)
    units = []
    for (pid,) in conn.execute("SELECT id FROM persons WHERE single=1 AND merged_into IS NULL ORDER BY number").fetchall():
        place = conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=? ORDER BY root, rel_dir",
                             (pid,)).fetchone()
        if place is None:
            continue
        key = (place[0], place[1])
        rows = [r for (fid,) in conn.execute(
            "SELECT file_id FROM person_files WHERE person_id=? AND reason='single' ORDER BY file_id", (pid,)).fetchall()
            for r in rows_of.get(fid, [])]
        if not rows:
            continue
        rows.sort(key=lambda r: (-float(faces.quality[r]), r))
        rows = rows[:SINGLE_REPS]
        units.append(Unit(
            key=persons.person_of(key) if persons is not None else key, folders=[key], rep_vecs=faces.vecs[rows],
            rep_face_ids=[int(faces.face_ids[r]) for r in rows], rep_folder=[key] * len(rows), has_few=True,
        ))
    return units


def join_units(units: list[Unit], extra: list[Unit]) -> list[Unit]:
    """Add the one-file units: one joined by "same" to a unit already there adds its faces and folder to it."""
    by_key = {u.key: u for u in units}
    out = list(units)
    for e in extra:
        u = by_key.get(e.key)
        if u is None:
            out.append(e)
            by_key[e.key] = e
            continue
        if e.folders[0] in u.folders:
            continue
        u.folders = sorted([*u.folders, *e.folders])
        u.rep_vecs = np.concatenate([u.rep_vecs, e.rep_vecs])
        u.rep_face_ids = [*u.rep_face_ids, *e.rep_face_ids]
        u.rep_folder = [*u.rep_folder, *e.rep_folder]
        u.has_few = u.has_few and e.has_few
    return out


def _stack(units: list[Unit]) -> tuple[np.ndarray, np.ndarray]:
    if not units:
        return np.zeros((0, 512), np.float32), np.zeros(0, np.int64)
    vecs = np.concatenate([u.rep_vecs for u in units]).astype(np.float32)
    owner = np.concatenate([np.full(len(u.rep_vecs), i, np.int64) for i, u in enumerate(units)])
    return vecs, owner


def pair_proposals(units: list[Unit], persons: Persons, settings: PeopleSettings, use_gpu: bool = True) -> list[Proposal]:
    vecs, owner = _stack(units)
    if len(units) < 2:
        return []
    _, idx = top_k(vecs, vecs, min(settings.knn_k, len(vecs)), use_gpu)
    cands: set[tuple[int, int]] = set()
    for qi, row in enumerate(idx):
        for t in row:
            if t < 0 or owner[t] == owner[qi]:
                continue
            ua, ub = int(owner[qi]), int(owner[t])
            cands.add((min(ua, ub), max(ua, ub)))
    scored = []
    for ia, ib in cands:
        ua, ub = units[ia], units[ib]
        if persons.different(ua.key, ub.key):
            continue
        score, n_matched, n_reps, pairs = pair_score(ua.rep_vecs, ub.rep_vecs, settings.review_threshold)
        if score >= settings.review_threshold:
            scored.append((score, ia, ib, n_matched, n_reps, pairs))
    scored.sort(key=lambda t: (-t[0], t[1], t[2]))
    per: dict[int, int] = {}
    out = []
    for score, ia, ib, n_matched, n_reps, pairs in scored:
        if per.get(ia, 0) >= settings.partners_per_folder or per.get(ib, 0) >= settings.partners_per_folder:
            continue
        per[ia] = per.get(ia, 0) + 1
        per[ib] = per.get(ib, 0) + 1
        ua, ub = units[ia], units[ib]
        i, j, _ = pairs[0]
        normal = score >= settings.propose_threshold and not ua.has_few and not ub.has_few
        out.append(Proposal(
            "pairs", "normal" if normal else "attention", ua.rep_folder[i], ub.rep_folder[j], None, score,
            n_matched, n_reps, len(ua.folders) > 1 or len(ub.folders) > 1,
            [(ua.rep_face_ids[x], ub.rep_face_ids[y], s) for x, y, s in pairs],
        ))
    return out


def file_proposals(targets: list[Target], results: dict[FolderKey, FolderResult], faces: FaceSet,
                   units: list[Unit], file_v: dict, mix_v: dict, settings: PeopleSettings,
                   use_gpu: bool = True, rejected: dict | None = None, skip: set[int] | None = None,
                   person_roots: set[str] = frozenset(), overrides: dict | None = None) -> list[Proposal]:
    """Files of multi / mixed folders (genre folders are mixed) and files decided not to belong to their folder:
    each against every unit, proposed to the best one when alike enough. A file decided to belong somewhere is
    not proposed; a person the file was decided not to be is left out, so the next most alike one is proposed.
    Files in `skip` (one-file people's own files) are not proposed."""
    rejected = rejected or {}
    vecs, owner = _stack(units)
    if not len(vecs):
        return []
    folder_of = {t.file_id: t.folder for t in targets}
    outsiders = {fid for fid, (v, _) in mix_v.items() if v == "outsider"}
    skip = skip or set()
    overrides = overrides or {}
    # files of a person-root folder that stands for one person go by the mix lane, with the person named
    wanted = [t.file_id for t in targets if t.file_id not in file_v and t.file_id not in skip and (
        t.file_id in outsiders or (t.folder in results and results[t.folder].kind in ("multi", "mixed")
                                   and not _person_folder(t.folder, results[t.folder], person_roots, overrides)))]
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(fid, []).append(row)
    wanted = [f for f in wanted if f in rows_of]
    if not wanted:
        return []
    qrows = [r for f in wanted for r in rows_of[f]]
    kq = min(len(vecs), max(settings.knn_k, 1))
    sims, idx = top_k(faces.vecs[qrows], vecs, kq, use_gpu)
    pos = {r: i for i, r in enumerate(qrows)}
    out = []
    for fid in wanted:
        own = folder_of[fid]
        best: dict[int, tuple[float, int, int]] = {}  # unit -> (sim, face row, rep index)
        for r in rows_of[fid]:
            for s, t in zip(sims[pos[r]], idx[pos[r]], strict=True):
                if t < 0:
                    continue
                u = int(owner[t])
                if own in units[u].folders or rejected.get(fid, set()) & set(units[u].folders):
                    continue
                if u not in best or s > best[u][0]:
                    best[u] = (float(s), r, int(t))
        if not best:
            continue
        u, (score, frow, trow) = max(best.items(), key=lambda kv: kv[1][0])
        if score < settings.review_threshold:
            continue
        start = int(np.flatnonzero(owner == u)[0])
        unit = units[u]
        n_faces = len(rows_of[fid])
        n_matched = sum(1 for r in rows_of[fid] if float((unit.rep_vecs @ faces.vecs[r]).max()) >= settings.review_threshold)
        out.append(Proposal(
            "files", "normal" if score >= settings.propose_threshold else "attention", own,
            unit.rep_folder[trow - start], fid, score, n_matched, n_faces, len(unit.folders) > 1,
            [(int(faces.face_ids[frow]), unit.rep_face_ids[trow - start], score)],
        ))
    return out


MIXED = ("multi", "mixed")


def _person_folder(key: FolderKey, r: FolderResult, person_roots: set[str], overrides: dict) -> bool:
    """A person-root folder that stands for one person: it has representatives and the owner did not set it
    to several people / a mix (spec 2026-11-21-lumps 5.2)."""
    return key[0] in person_roots and bool(r.rep_rows) and overrides.get(key) not in MIXED


def mix_proposals(results: dict[FolderKey, FolderResult], faces: FaceSet, mix_v: dict,
                  settings: PeopleSettings, *, conn: sqlite3.Connection | None = None, units: list[Unit] | None = None,
                  person_roots: set[str] = frozenset(), file_v: dict | None = None, overrides: dict | None = None,
                  fs: Settings | None = None, raw: FaceSet | None = None,
                  rejected: dict | None = None) -> list[Proposal]:
    """Person-root folders: files whose main person is someone else are proposed with that person (the folder
    `b` of the most alike representative); files unlike everyone, without one. Other one-person folders: files
    with a face, outside the majority, unlike every representative (no person named). `raw` are the faces
    before videos were condensed, so a video's main person goes by its frames."""
    out = []
    overrides = overrides or {}
    if conn is not None and units and fs is not None:
        out += _move_proposals(results, faces, raw if raw is not None else faces, mix_v, file_v or {}, overrides,
                               conn, units, person_roots, settings, fs, rejected)
    for key, r in sorted(results.items()):
        if r.kind != "single" or not r.rep_rows or _person_folder(key, r, person_roots, overrides):
            continue
        reps = faces.vecs[r.rep_rows]
        rows_of: dict[int, list[int]] = {}
        for row in r.face_rows.tolist():
            rows_of.setdefault(int(faces.file_ids[row]), []).append(row)
        for fid, rows in sorted(rows_of.items()):
            if fid in r.majority_files or fid in mix_v:
                continue
            sims = faces.vecs[rows] @ reps.T
            best = float(sims.max())
            if best < settings.review_threshold:
                i, j = np.unravel_index(int(sims.argmax()), sims.shape)
                out.append(Proposal("mix", "normal", key, None, fid, best, 0, len(rows), False,
                                    [(int(faces.face_ids[rows[i]]), int(faces.face_ids[r.rep_rows[j]]), best)]))
    return out


def _move_proposals(results, grouped: FaceSet, faces: FaceSet, mix_v: dict, file_v: dict, overrides: dict, conn,
                    units: list[Unit], person_roots: set[str], settings: PeopleSettings, fs: Settings,
                    rejected: dict | None = None) -> list[Proposal]:
    """`grouped`: the faces the folders were grouped with (their face_rows point into it); `faces`: every face,
    videos not condensed. A person the file was decided not to be (`rejected`: file -> folders) is not named."""
    from pmm.structure import members

    rejected = rejected or {}

    vecs, owner = _stack(units)
    unit_of = {f: i for i, u in enumerate(units) for f in u.folders}
    start = {i: int(np.flatnonzero(owner == i)[0]) for i in range(len(units))}
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(int(fid), []).append(row)
    todo: list[tuple[FolderKey, int, set[int]]] = []
    for key, r in sorted(results.items()):
        if not _person_folder(key, r, person_roots, overrides) or key not in unit_of:
            continue
        files = {int(f) for f in grouped.file_ids[r.face_rows].tolist()} if len(r.face_rows) else set()
        todo.append((key, unit_of[key], {f for f in files if f not in mix_v and f not in file_v}))
    wanted = set().union(*(f for _, _, f in todo)) if todo else set()
    mains = members.main_by_vecs(conn, faces, wanted, vecs, owner.tolist(), fs)  # once: the same representatives
    out = []
    for key, own, files in todo:
        own_reps = vecs[owner == own]
        for fid in sorted(files):
            m = mains.get(fid)
            if (m and len(m["people"]) == 1 and m["people"][0] != own and not m["borderline"]
                    and not set(units[m["people"][0]].folders) & rejected.get(fid, set())):
                u = m["people"][0]
                score, frow, j = m["best"][u]
                unit = units[u]
                out.append(Proposal(
                    "mix", "normal" if score >= settings.propose_threshold else "attention", key,
                    unit.rep_folder[j - start[u]], fid, score, 1, len(rows_of.get(fid, [])), len(unit.folders) > 1,
                    [(int(faces.face_ids[frow]), unit.rep_face_ids[j - start[u]], score)]))
                continue
            rows = rows_of.get(fid, [])
            if not rows:
                continue
            sims = faces.vecs[rows] @ own_reps.T
            best = float(sims.max())
            if best < settings.review_threshold:
                i, j = np.unravel_index(int(sims.argmax()), sims.shape)
                out.append(Proposal("mix", "normal", key, None, fid, best, 0, len(rows), False,
                                    [(int(faces.face_ids[rows[i]]), units[own].rep_face_ids[j], best)]))
    return out


KIND_BAND = 0.1  # how close to the one-person line a folder's share must be to ask the owner (my call; spec 8)


def kind_proposals(results: dict[FolderKey, FolderResult], overrides: dict, folder_s: FolderSettings,
                   genre_roots: set[str]) -> list[Proposal]:
    """Folders whose largest group is close to the one-person line, unless the owner already set the kind."""
    out = []
    for key, r in sorted(results.items()):
        if key in overrides or key[0] in genre_roots or r.n_faced < folder_s.min_faced_files:
            continue
        if abs(r.majority_share - folder_s.cluster_majority) <= KIND_BAND:
            out.append(Proposal("kinds", "normal", key, None, None, r.majority_share, 0, r.n_faced, False, []))
    return out


def order(props: list[Proposal], people_s: PeopleSettings, folder_s: FolderSettings) -> list[Proposal]:
    """Lanes in LANE_ORDER, normal before attention. Normal: highest score first. Attention: closest to the
    proposal line first (spec 5). Mix-ins: least alike first. Kinds: closest to the one-person line first."""
    def key(p: Proposal):
        s = p.score or 0.0
        if p.lane == "mix":  # a person named: most alike first, before those without one (least alike first)
            k = (0, -s) if p.b is not None else (1, s)
        elif p.lane == "kinds":
            k = (0, abs(s - folder_s.cluster_majority))
        elif p.sub == "attention":
            k = (0, abs(s - people_s.propose_threshold))
        else:
            k = (0, -s)
        return (LANE_ORDER.index(p.lane), p.sub != "normal", k)
    return sorted(props, key=key)
