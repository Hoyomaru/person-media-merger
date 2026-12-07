"""`pmm people`: work out folder kinds, representative faces and all stage 1b proposals again.

Reads the database and the face features only. Rewrites the stage 1b working tables (folders, representatives,
members, proposals) in one transaction and adds a run; the owner's decisions are never touched, and nothing of
stage 1a is written.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime
from collections.abc import Callable

import numpy as np

from pmm.config import Settings
from pmm.people.cluster import condense_videos
from pmm.people.decisions import Persons, file_rejections, file_verdicts, kind_overrides, mix_verdicts
from pmm.people.folders import KINDS, FolderResult, apply_kind_override, classify_folder, reps_from_largest
from pmm.people.score import (LANE_ORDER, build_units, file_proposals, join_units, kind_proposals, mix_proposals,
                              order, pair_proposals, single_units)
from pmm.people.source import load_faces, load_targets


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def build(conn: sqlite3.Connection, settings: Settings, store, *, use_gpu: bool = True,
          note: Callable[[str], None] = print, now: Callable[[], str] = _now, prog=None) -> dict[str, int]:
    """`prog`, if given, is a pmm.progress.Progress told each of the five steps (it replaces the notes)."""
    ps = settings.people
    t0 = time.perf_counter()

    def done(name: str) -> None:
        nonlocal t0
        t = time.perf_counter()
        if prog is None:
            note(f"... {name} done ({t - t0:.0f}s)")
        t0 = t

    def step(i: int, label: str, total: int | None = None) -> None:
        if prog is not None:
            prog.phase(f"人物 {i}/5 {label}", total)

    step(1, "対象を読む")
    # Pre folders are mixed and not lumps: they go through stages 2 and 3, not 1b (lumps spec ch. 3)
    # the unknown-person place is nobody's person folder (spec lumps 5.5)
    from pmm.lumps.places import in_unknown_place, unknown_place

    onto = {r.name for r in settings.roots if r.kind in ("person", "genre")}
    place = unknown_place(settings)
    targets = [t for t in load_targets(conn) if t.folder[0] in onto
               and not (place is not None and in_unknown_place(settings, *t.folder, place))]
    kinds = {t.file_id: t.kind for t in targets}
    done("targets")
    step(2, "顔を読む")
    raw = load_faces(conn, store, ps, set(kinds))  # a video's main person goes by all its frames
    faces = condense_videos(raw, kinds, settings.faces.reps_per_person_per_video, ps.cluster_sim)
    done("faces")

    file_v, mix_v, overrides = file_verdicts(conn), mix_verdicts(conn), kind_overrides(conn)
    outsiders = {fid for fid, (v, _) in mix_v.items() if v == "outsider"}
    root_kind = {r.name: r.kind for r in settings.roots}
    genre_roots = {n for n, k in root_kind.items() if k == "genre"}
    files_in: dict = {}
    for t in targets:
        files_in.setdefault(t.folder, []).append(t.file_id)
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(fid, []).append(row)
    results: dict = {}
    step(3, "フォルダの判定", len(files_in))
    for key, fids in sorted(files_in.items()):
        if prog is not None:
            prog.advance()
        mine = [f for f in fids if f not in outsiders]
        rows = np.array([r for f in mine for r in rows_of.get(f, [])], np.int64)
        res = classify_folder(key, root_kind.get(key[0], "unsorted"), mine, rows, faces, settings.folder, ps)
        res = apply_kind_override(res, overrides.get(key), faces, ps)
        if root_kind.get(key[0]) == "person" and key not in overrides and res.kind in ("multi", "mixed"):
            # a person-root folder is one person's however mixed it looks (spec 2026-11-21-lumps 5.2): the
            # estimate stays, as a "may be mixed" mark, and the largest group stands for the folder's person
            res.rep_rows = reps_from_largest(res, faces, ps)
        results[key] = res
    done("folders")
    step(4, "提案を作る")

    persons = Persons.load(conn)
    units = join_units(build_units(results, faces, persons, ps), single_units(conn, faces, ps, persons))
    singles = {r[0] for r in conn.execute("SELECT file_id FROM person_files WHERE reason='single'")}
    proposals = pair_proposals(units, persons, ps, use_gpu)
    person_roots = {n for n, k in root_kind.items() if k == "person"}
    rejected = file_rejections(conn)
    proposals += file_proposals(targets, results, faces, units, file_v, mix_v, ps, use_gpu,
                                rejected=rejected, skip=singles, person_roots=person_roots, overrides=overrides)
    proposals += mix_proposals(results, faces, mix_v, ps, conn=conn, units=units, person_roots=person_roots,
                               file_v=file_v, overrides=overrides, fs=settings, raw=raw, rejected=rejected)
    proposals += kind_proposals(results, overrides, settings.folder, genre_roots)
    proposals = order(proposals, ps, settings.folder)
    done("proposals")

    step(5, "書き込み")
    stats = _stats(targets, faces, results, persons, rows_of, outsiders, proposals)
    # a one-file person's original folder is empty once its file has moved: it gets a row (kind none) and the
    # unit's faces as its representatives, so its proposals and its faces have a folder to point at
    places = {k: [fid for fid, f in zip(u.rep_face_ids, u.rep_folder, strict=True) if f == k]
              for u in units for k in u.folders if k not in results}
    _write(conn, results, faces, targets, rows_of, outsiders, proposals, stats, asdict(ps), now(), places)
    done("write")
    if prog is not None:
        prog.end_phase()
    return stats


def _inherits(r: FolderResult, persons: Persons) -> bool:
    """Faceless files follow this folder's person: one-person folders, and few-face folders once joined by "same"."""
    if r.kind == "single":
        return True
    return r.kind == "few" and len(persons.folders_of(persons.person_of(r.key))) > 1


def _stats(targets, faces, results, persons, rows_of, outsiders, proposals) -> dict[str, int]:
    st: dict[str, int] = {"targets": len(targets), "faces": len(faces), "folders": len(results)}
    for k in KINDS:
        st[f"folders_{k}"] = sum(1 for r in results.values() if r.kind == k)
    for lane in LANE_ORDER:
        for sub in ("normal", "attention"):
            st[f"proposals_{lane}_{sub}"] = sum(1 for p in proposals if p.lane == lane and p.sub == sub)
    st["faceless_inherited"] = sum(
        1 for t in targets
        if t.file_id not in rows_of and t.file_id not in outsiders and _inherits(results[t.folder], persons)
    )
    return st


def _write(conn, results, faces, targets, rows_of, outsiders, proposals, stats, settings_json, now,
           places: dict | None = None) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        for t in ("people_proposals", "people_reps", "people_members", "people_folders"):
            conn.execute(f"DELETE FROM {t}")
        run_id = conn.execute(
            "INSERT INTO people_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
            (now, json.dumps(settings_json), json.dumps(stats)),
        ).lastrowid
        folder_id = {}
        for key, r in results.items():
            folder_id[key] = conn.execute(
                "INSERT INTO people_folders(root, rel_dir, n_files, n_faced, n_faceless, est_kind) VALUES (?,?,?,?,?,?)",
                (key[0], key[1], r.n_files, r.n_faced, r.n_faceless, r.kind),
            ).lastrowid
            conn.executemany("INSERT OR IGNORE INTO people_reps(folder_id, face_id) VALUES (?,?)",
                             [(folder_id[key], int(faces.face_ids[row])) for row in r.rep_rows])
        for key, face_ids in (places or {}).items():
            folder_id[key] = conn.execute(
                "INSERT INTO people_folders(root, rel_dir, n_files, n_faced, n_faceless, est_kind)"
                " VALUES (?,?,0,0,0,'none')", key).lastrowid
            conn.executemany("INSERT OR IGNORE INTO people_reps(folder_id, face_id) VALUES (?,?)",
                             [(folder_id[key], f) for f in face_ids])
        conn.executemany(
            "INSERT INTO people_members(file_id, folder_id, has_face, in_majority) VALUES (?,?,?,?)",
            [(t.file_id, folder_id[t.folder], int(t.file_id in rows_of),
              int(t.file_id not in outsiders and t.file_id in results[t.folder].majority_files)) for t in targets],
        )
        conn.executemany(
            "INSERT INTO people_proposals(run_id, lane, sub, a_folder_id, b_folder_id, file_id, score, n_matched,"
            " n_reps, person_level, matches) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(run_id, p.lane, p.sub, folder_id[p.a], folder_id.get(p.b) if p.b else None, p.file_id, p.score,
              p.n_matched, p.n_reps, int(p.person_level), json.dumps([[a, b, round(s, 4)] for a, b, s in p.matches]))
             for p in proposals],
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
