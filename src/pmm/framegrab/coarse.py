"""Frame-grab coarse search: for each unprocessed image, the video frames whose DINOv2 vector is most similar."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

import logging

import faiss
import numpy as np

from pmm.analysis.store import FeatureStore
from pmm.dims import DINO_DIM
from pmm.dup.knn import GpuSearchUnavailable, gpu_top_k

log = logging.getLogger(__name__)

_BATCH = 1024


@dataclass(frozen=True)
class Candidate:
    image_id: int
    video_id: int
    pts: float
    sim: float


def _queries(conn: sqlite3.Connection, store: FeatureStore) -> tuple[list[int], np.ndarray]:
    rows = conn.execute(
        """SELECT f.id, fr.dino_shard, fr.dino_row FROM files f JOIN frames fr ON fr.file_id=f.id AND fr.idx=0
           WHERE f.kind='image' AND f.present=1 AND f.analysis_state='done' AND fr.dino_shard IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM framegrab_matches m WHERE m.image_id=f.id)
             AND NOT EXISTS (SELECT 1 FROM framegrab_checked c WHERE c.image_id=f.id AND c.fp IS f.fp)
           ORDER BY f.id"""
    ).fetchall()
    ids = [r[0] for r in rows]
    if not ids:
        return [], np.zeros((0, DINO_DIM), np.float32)
    q, found = store.gather((r[1], r[2]) for r in rows)  # one memory map per shard, not one open per image
    if not found.all():
        r = rows[int(np.flatnonzero(~found)[0])]
        raise IndexError(f"no committed row ({r[1]}, {r[2]})")
    return ids, np.ascontiguousarray(q)


def _targets(conn: sqlite3.Connection) -> dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """shard -> (rows, video_ids, pts) of the frames of present, analyzed videos."""
    rows = conn.execute(
        """SELECT fr.dino_shard, fr.dino_row, f.id, fr.pts FROM frames fr JOIN files f ON f.id=fr.file_id
           WHERE f.kind='video' AND f.present=1 AND f.analysis_state='done' AND fr.dino_shard IS NOT NULL
           ORDER BY fr.dino_shard, fr.dino_row"""
    ).fetchall()
    per: dict[int, list] = {}
    for s, r, vid, pts in rows:
        per.setdefault(s, []).append((r, vid, 0.0 if pts is None else float(pts)))
    return {
        s: (
            np.array([x[0] for x in lst], np.int64),
            np.array([x[1] for x in lst], np.int64),
            np.array([x[2] for x in lst], np.float64),
        )
        for s, lst in per.items()
    }


def _keep_map(conn: sqlite3.Connection) -> dict[int, int]:
    """retreat video id -> keep video id, from live exact/video groups with exactly one keep member."""
    rows = conn.execute(
        """SELECT m.group_id, m.file_id, m.role FROM dup_members m JOIN dup_groups g ON g.id=m.group_id
           WHERE g.kind IN ('exact','video') AND g.status != 'dismissed' AND m.role IN ('keep','retreat')
           ORDER BY m.group_id, m.file_id"""
    ).fetchall()
    keeps: dict[int, list[int]] = {}
    retreats: dict[int, list[int]] = {}
    for gid, fid, role in rows:
        (keeps if role == "keep" else retreats).setdefault(gid, []).append(fid)
    out: dict[int, int] = {}
    for gid, rs in retreats.items():
        if len(keeps.get(gid, [])) == 1:
            for r in rs:
                out.setdefault(r, keeps[gid][0])
    return out


def _dedupe(cands: list[Candidate]) -> list[Candidate]:
    best: dict[tuple[int, int], Candidate] = {}
    for c in cands:
        k = (c.image_id, c.video_id)
        if k not in best or c.sim > best[k].sim:
            best[k] = c
    return sorted(best.values(), key=lambda c: (c.image_id, -c.sim, c.video_id))


def _gpu_top(store: FeatureStore, targets: dict, queries: np.ndarray, k: int):
    """(top_sim, top_vid, top_pts) from an exact search of all video frames on the GPU (GpuSearchUnavailable
    when the GPU cannot be used). Inner products as in the CPU search below: the vectors are not normalized."""
    vecs_all, vids_all, pts_all = [], [], []
    for shard in sorted(targets):  # only the video frames are read, never a whole shard
        rows, vids, ptss = targets[shard]
        vecs, ok = store.rows(shard, rows)
        vecs_all.append(vecs[ok])
        vids_all.append(vids[ok])
        pts_all.append(ptss[ok])
    if not vecs_all or sum(len(v) for v in vecs_all) == 0:
        nq = len(queries)
        return np.full((nq, k), -np.inf, np.float32), np.full((nq, k), -1, np.int64), np.zeros((nq, k))
    vids_all, pts_all = np.concatenate(vids_all), np.concatenate(pts_all)
    sims, idx = gpu_top_k(queries, np.concatenate(vecs_all), k)
    found = idx >= 0
    safe = np.where(found, idx, 0)
    return sims, np.where(found, vids_all[safe], -1), np.where(found, pts_all[safe], 0.0)


def find_candidates(conn: sqlite3.Connection, settings, store: FeatureStore) -> list[Candidate]:
    k = settings.framegrab.coarse_top_k
    image_ids, queries = _queries(conn, store)
    if not image_ids:
        return []
    targets = _targets(conn)
    if settings.dup.gpu_search:
        try:
            top_sim, top_vid, top_pts = _gpu_top(store, targets, queries, k)
        except GpuSearchUnavailable as e:
            log.warning("framegrab candidates: searching on the CPU (GPU not available: %s)", e)
        else:
            return _collect(conn, settings, image_ids, top_sim, top_vid, top_pts)
    nq = len(image_ids)
    top_sim = np.full((nq, k), -np.inf, np.float32)
    top_vid = np.full((nq, k), -1, np.int64)
    top_pts = np.zeros((nq, k), np.float64)

    for shard in sorted(targets):  # one shard's video frames at a time, read by row
        rows, vids, ptss = targets[shard]
        vecs, rows_ok = store.rows(shard, rows)
        if not rows_ok.all():
            vecs, vids, ptss = vecs[rows_ok], vids[rows_ok], ptss[rows_ok]
        if len(vecs) == 0:
            continue
        index = faiss.IndexFlatIP(DINO_DIM)
        index.add(np.ascontiguousarray(vecs))
        del vecs
        kk = min(k, index.ntotal)
        for a in range(0, nq, _BATCH):
            sims, idx = index.search(queries[a : a + _BATCH], kk)
            b = a + len(sims)
            valid = idx >= 0
            safe = np.where(valid, idx, 0)
            sims = np.where(valid, sims, -np.inf).astype(np.float32)
            all_sim = np.concatenate([top_sim[a:b], sims], axis=1)
            all_vid = np.concatenate([top_vid[a:b], vids[safe]], axis=1)
            all_pts = np.concatenate([top_pts[a:b], ptss[safe]], axis=1)
            order = np.argsort(-all_sim, axis=1, kind="stable")[:, :k]
            top_sim[a:b] = np.take_along_axis(all_sim, order, axis=1)
            top_vid[a:b] = np.take_along_axis(all_vid, order, axis=1)
            top_pts[a:b] = np.take_along_axis(all_pts, order, axis=1)

    return _collect(conn, settings, image_ids, top_sim, top_vid, top_pts)


def _collect(conn, settings, image_ids, top_sim, top_vid, top_pts) -> list[Candidate]:
    """Candidates from the top-k table: similar enough, retreat videos replaced by their keep, one per pair."""
    k = settings.framegrab.coarse_top_k
    min_sim = settings.framegrab.coarse_min_sim
    keep = _keep_map(conn)
    cands: list[Candidate] = []
    for i, image_id in enumerate(image_ids):
        for j in range(k):
            s = float(top_sim[i, j])
            if top_vid[i, j] < 0 or s < min_sim:
                continue
            vid = int(top_vid[i, j])
            cands.append(Candidate(image_id, keep.get(vid, vid), float(top_pts[i, j]), s))
    return _dedupe(cands)
