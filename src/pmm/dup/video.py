"""Video duplicates (spec 7.7): full re-encodes ('video') and shared segments ('partial').

Two stages, like the frame-grab search:
1. Candidates (no file reads): stored keyframes of two videos that look alike, either by perceptual hash or
   by DINOv2 similarity. DINOv2 tolerates the 1-3 s shift between keyframes of two encodes of the same video
   (their keyframes sit at different instants); the hash alone does not. The hits of a pair are voted into
   one time offset.
2. Check (reads only around a few instants): for each candidate pair, frames at the same instant of both
   videos are decoded exactly (not the nearest keyframe) and compared by perceptual hash. Results are kept in
   video_pair_checks, so a later run reads a pair again only if one of the files changed.
"""
from __future__ import annotations

from itertools import pairwise
import logging
import math
import os
import sqlite3
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable

import cv2
import faiss
import numpy as np

from pmm.analysis.features import phash64
from pmm.config import Settings
from pmm.dims import DINO_DIM
from pmm.dup.bitrate import find_outliers as find_bitrate_outliers
from pmm.dup.detail import ensure as ensure_detail
from pmm.dup.groups import UnionFind, write_groups
from pmm.dup.knn import GpuSearchUnavailable, gpu_top_k
from pmm.dup.visual import phash_bytes
from pmm.media.frames import decode_window, iter_keyframes
from pmm.pool import run_jobs

log = logging.getLogger(__name__)


# Low-information frames (black, fades, uniform colour) hash to almost all-0 or all-1 bits and "match" unrelated
# videos, so frames whose phash has this few (or this many) set bits are ignored.
DEGENERATE_MAX_BITS = 4  # popcount <= 4 or >= 64 - 4 (i.e. >= 60)
# A frame that matches frames of more than this many distinct other videos is a generic image (logo, black
# card, ...), not evidence of a duplicate; it is ignored. Also keeps the pair table from growing O(videos^2).
MAX_FRAME_FANOUT = 50
DINO_MIN_SIM = 0.8  # cosine of two keyframes a few seconds apart in the same video (unrelated: about 0-0.3)
DINO_TOP_K = 16  # nearest frames of OTHER videos kept per frame
DINO_SEARCH_K = 64  # searched per frame: a long or static video's own frames crowd the nearest ones
DINO_MAX_FANOUT = 20  # a frame like frames of more than this many other videos (of DINO_SEARCH_K) is generic
FLAT_MAX = 200_000  # up to this many frames the DINOv2 search is exact; above it an approximate (IVF) index
MAX_PARTNERS = 5  # per video, only the strongest candidate partners are checked (bounds the reads)
CHECKS = 5  # instants compared per candidate pair
EXACT_PAD_S = 0.25  # once the offset is known, frames are decoded this close around the instant
MAX_WINDOW_S = 12.0  # the keyframes of two encodes are at most about one keyframe interval apart
HASH_SIDE = 640  # frames are shrunk to this before hashing in the check (the hash itself works on 32x32)


class _Clock:
    """Phase times of the candidate search, sent to `note` (pmm dups prints them) so a slow run shows where."""

    def __init__(self, note: Callable[[str], None] | None):
        self.note = note
        self.t = time.perf_counter()

    def lap(self, what: str) -> None:
        now = time.perf_counter()
        if self.note is not None:
            self.note(f"... candidates: {what} ({now - self.t:.0f}s)")
        self.t = now


def _is_degenerate(phash: int) -> bool:
    ones = bin(phash & 0xFFFFFFFFFFFFFFFF).count("1")
    return ones <= DEGENERATE_MAX_BITS or ones >= 64 - DEGENERATE_MAX_BITS


def _hamming(a: int, b: int) -> int:
    return bin((a ^ b) & 0xFFFFFFFFFFFFFFFF).count("1")


@dataclass
class _Video:
    id: int
    duration: float
    full_hash: str | None
    fp: str | None
    pts: list[float]
    gap: float  # smallest spacing of the stored frames (keyframes: at least one keyframe interval)
    keyframe_s: float | None  # keyframe interval measured on the first packets only (None: unknown)

    def shift(self) -> float:
        """How far this video's stored frame may sit from the instant it stands for (at most MAX_WINDOW_S)."""
        return min(MAX_WINDOW_S, max(self.keyframe_s or 0.0, self.gap))


@dataclass
class Candidate:
    a: int  # the video with fewer stored frames (its keyframes are the instants checked)
    b: int
    offset: float  # b time = a time + offset
    window: float  # how far the true offset may be from `offset`
    hits: int
    share: float  # hits / frames of the shorter video: a short true duplicate ranks above long look-alikes


def _load(conn: sqlite3.Connection, stats: dict) -> tuple[list[sqlite3.Row], dict[int, _Video]]:
    all_rows = conn.execute(
        "SELECT f.id AS fid, f.duration, f.full_hash, f.fp, f.keyframe_interval_s, fr.idx, fr.pts, fr.phash, fr.dino_shard, fr.dino_row "
        "FROM files f JOIN frames fr ON fr.file_id=f.id WHERE f.kind='video' AND f.present=1 "
        "AND f.analysis_state='done' AND fr.phash IS NOT NULL AND fr.pts IS NOT NULL ORDER BY f.id, fr.idx"
    ).fetchall()
    rows = [r for r in all_rows if not _is_degenerate(r["phash"])]
    stats["skipped_degenerate"] = len(all_rows) - len(rows)
    videos: dict[int, _Video] = {}
    for r in rows:
        v = videos.get(r["fid"])
        if v is None:
            v = videos[r["fid"]] = _Video(r["fid"], r["duration"] or 0.0, r["full_hash"], r["fp"], [], 0.0,
                                          r["keyframe_interval_s"])
        v.pts.append(float(r["pts"]))
    for v in videos.values():
        gaps = [b - a for a, b in pairwise(v.pts) if b > a]
        v.gap = min(gaps) if gaps else 0.0
    return rows, videos


def _same_bytes(ra, rb) -> bool:
    return bool(ra["full_hash"]) and ra["full_hash"] == rb["full_hash"]  # an exact group, not a video group


def _phash_hits(rows, settings: Settings, stats: dict, pairs: dict, clock: _Clock) -> None:
    index = faiss.IndexBinaryFlat(64)
    codes = phash_bytes(r["phash"] for r in rows)
    index.add(codes)
    lims, _, labels = index.range_search(codes, settings.dup.video_phash_max_distance + 1)  # < radius
    clock.lap(f"phash search, {int(lims[-1])} frame matches")
    fids = np.array([r["fid"] for r in rows])
    ignored = set()
    for i, r in enumerate(rows):
        others = {int(f) for f in fids[labels[lims[i]:lims[i + 1]]]} - {r["fid"]}
        if len(others) > MAX_FRAME_FANOUT:
            ignored.add(i)
    stats["skipped_fanout"] += len(ignored)
    for i, ra in enumerate(rows):
        if i in ignored:
            continue
        for j in map(int, labels[lims[i]:lims[i + 1]]):
            rb = rows[j]
            if j in ignored or not ra["fid"] < rb["fid"] or _same_bytes(ra, rb):
                continue
            pairs[(ra["fid"], rb["fid"])].add((float(ra["pts"]), float(rb["pts"])))
    clock.lap(f"phash pairs, {len(pairs)} video pairs so far")


def _dino_hits(rows, store, stats: dict, pairs: dict, clock: _Clock, gpu: bool = True) -> None:
    """Pairs of frames of different videos whose DINOv2 cosine is at least DINO_MIN_SIM.

    With `gpu`, the nearest frames are found exactly on the GPU (pmm.dup.knn); if the GPU cannot be used or
    fails, the CPU search below runs from the start instead (an IVF index above FLAT_MAX frames)."""
    keyed = [(r["dino_shard"], r["dino_row"], i) for i, r in enumerate(rows) if r["dino_shard"] is not None]
    if len(keyed) < 2:
        return
    x, have = store.gather((s, row) for s, row, _ in keyed)  # only the video frames are read
    idx = np.array([i for _, _, i in keyed], np.int64)
    if not have.all():
        x, idx = np.ascontiguousarray(x[have]), idx[have]
    if len(idx) < 2:
        return
    clock.lap(f"read {len(idx)} DINOv2 vectors")
    faiss.normalize_L2(x)
    n = len(x)
    k = min(DINO_SEARCH_K, n)
    fids = np.array([rows[i]["fid"] for i in idx])

    def use(a: int, sims: np.ndarray, nb: np.ndarray) -> None:
        """Turn the search results of frames a, a+1, ... into frame pairs of different videos."""
        for q in range(len(sims)):
            qi = a + q
            ra = rows[idx[qi]]
            good = [int(j) for s, j in zip(sims[q], nb[q], strict=True)
                    if j >= 0 and s >= DINO_MIN_SIM and fids[j] != fids[qi]]
            if len({int(fids[j]) for j in good}) > DINO_MAX_FANOUT:
                stats["skipped_fanout"] += 1
                continue
            for j in good[:DINO_TOP_K]:
                rb = rows[idx[j]]
                if _same_bytes(ra, rb):
                    continue
                if ra["fid"] < rb["fid"]:
                    pairs[(ra["fid"], rb["fid"])].add((float(ra["pts"]), float(rb["pts"])))
                else:
                    pairs[(rb["fid"], ra["fid"])].add((float(rb["pts"]), float(ra["pts"])))

    step = max(4096, (n // 20 + 4095) // 4096 * 4096)  # progress about every 5 %
    if gpu:
        t0 = time.perf_counter()
        shown = [0]

        def progress(done: int, total: int) -> None:
            if clock.note is not None and (done - shown[0] >= step or done == total):
                shown[0] = done
                left = (time.perf_counter() - t0) / done * (total - done)
                clock.note(f"... candidates: DINOv2 {done}/{total} frames (GPU), about {left / 60:.0f} min left")

        try:
            sims, nb = gpu_top_k(x, x, k, progress)
        except GpuSearchUnavailable as e:
            if clock.note is not None:
                clock.note(f"... candidates: DINOv2 search on CPU (GPU not available: {e})")
        else:
            clock.lap("DINOv2 GPU search")
            del x
            t0 = time.perf_counter()
            for a in range(0, n, 4096):
                use(a, sims[a:a + 4096], nb[a:a + 4096])
                done = min(n, a + 4096)
                if clock.note is not None and (done % step == 0 or done == n):
                    left = (time.perf_counter() - t0) / done * (n - done)
                    clock.note(f"... candidates: DINOv2 pairing {done}/{n} frames, about {left / 60:.0f} min left")
            clock.lap(f"DINOv2 search (GPU), {len(pairs)} video pairs so far")
            return

    if n <= FLAT_MAX:
        index = faiss.IndexFlatIP(DINO_DIM)
    else:
        nlist = max(1, min(int(4 * math.sqrt(n)), n // 39))  # faiss wants >= 39 points per list
        index = faiss.IndexIVFFlat(faiss.IndexFlatIP(DINO_DIM), DINO_DIM, nlist, faiss.METRIC_INNER_PRODUCT)
        rng = np.random.default_rng(0)
        index.train(x[rng.choice(n, min(n, 64 * nlist), replace=False)])
        index.nprobe = 16
        clock.lap(f"DINOv2 index trained, {nlist} lists")
    index.add(x)
    del x  # the index holds its own copy; the queries are read back from it in chunks
    if isinstance(index, faiss.IndexIVF):
        index.make_direct_map()
    clock.lap("DINOv2 index built")
    t_search = t_py = 0.0
    for a in range(0, n, 4096):
        t0 = time.perf_counter()
        sims, nb = index.search(index.reconstruct_n(a, min(4096, n - a)), k)
        t1 = time.perf_counter()
        t_search += t1 - t0
        use(a, sims, nb)
        t_py += time.perf_counter() - t1
        done = min(n, a + 4096)
        if clock.note is not None and (done % step == 0 or done == n):
            left = (t_search + t_py) / done * (n - done)
            clock.note(f"... candidates: DINOv2 {done}/{n} frames, search {t_search:.0f}s + pairing {t_py:.0f}s,"
                       f" about {left / 60:.0f} min left")
    clock.lap(f"DINOv2 search, {len(pairs)} video pairs so far")


def _vote(hits: set[tuple[float, float]], window: float) -> tuple[float, int]:
    """(offset, support): the offset (tb - ta) agreed on by the most hits, counting each frame once per side."""
    offs = sorted((tb - ta, ta, tb) for ta, tb in hits)
    best = (0.0, 0)
    j = 0
    for i in range(len(offs)):
        while offs[i][0] - offs[j][0] > 2 * window:
            j += 1
        group = offs[j : i + 1]
        n = min(len({ta for _, ta, _ in group}), len({tb for _, _, tb in group}))
        if n > best[1]:
            best = (statistics.median(o for o, _, _ in group), n)
    return best


def _choose_offset(hits: set[tuple[float, float]], window: float, same_length: bool,
                   need_full: int) -> tuple[float, int] | None:
    """(offset, support) for a pair, or None. Two videos of the same length are first taken as the same
    video from the start (offset about 0): a re-encode almost always is, and in a video that repeats
    similar scenes the free vote can pick a wrong offset by a hit or two."""
    if same_length:
        near = [(ta, tb) for ta, tb in hits if abs(tb - ta) <= window]
        support = min(len({ta for ta, _ in near}), len({tb for _, tb in near}))
        if support >= need_full:
            return statistics.median(tb - ta for ta, tb in near), support
    offset, support = _vote(hits, window)
    return (offset, support) if support > 0 else None


def find_candidates(conn: sqlite3.Connection, settings: Settings, store=None, stats: dict | None = None,
                    note: Callable[[str], None] | None = None) -> tuple[list[Candidate], dict[int, _Video]]:
    """`note`, if given, receives one line per phase with its time (and DINOv2 search progress)."""
    d = settings.dup
    stats = stats if stats is not None else {}
    stats["skipped_fanout"] = 0
    clock = _Clock(note)
    rows, videos = _load(conn, stats)
    clock.lap(f"loaded {len(rows)} frames of {len(videos)} videos")
    pairs: dict[tuple[int, int], set] = defaultdict(set)
    if rows:
        _phash_hits(rows, settings, stats, pairs, clock)
        if store is not None:
            _dino_hits(rows, store, stats, pairs, clock, d.gpu_search)
    scored: list[Candidate] = []
    for (x, y), hits in pairs.items():
        vx, vy = videos[x], videos[y]
        # the stored frames of two encodes may sit up to about one keyframe interval apart
        window = max(d.video_time_tolerance_s, min(MAX_WINDOW_S, max(vx.shift(), vy.shift())))
        n_short = min(len(vx.pts), len(vy.pts))
        lo, hi = sorted((vx.duration, vy.duration))
        same_length = hi > 0 and lo / hi >= d.full_duration_ratio
        need_full = max(1, min(3, n_short))
        need_partial = max(3, min(d.partial_min_frames, n_short))
        chosen = _choose_offset(hits, window, same_length, need_full)
        if chosen is None:
            continue
        offset, support = chosen
        full_like = same_length and abs(offset) <= window
        if support < (need_full if full_like else need_partial):
            continue
        if len(vx.pts) <= len(vy.pts):
            scored.append(Candidate(x, y, offset, window, support, support / n_short))
        else:
            scored.append(Candidate(y, x, -offset, window, support, support / n_short))
    top: dict[int, list[Candidate]] = defaultdict(list)
    for c in scored:
        top[c.a].append(c)
        top[c.b].append(c)
    keep: set[tuple[int, int]] = set()
    for lst in top.values():
        lst.sort(key=lambda c: (-c.share, -c.hits))
        keep.update((c.a, c.b) for c in lst[:MAX_PARTNERS])
    cands = sorted((c for c in scored if (c.a, c.b) in keep), key=lambda c: (c.a, c.b))
    stats["candidates"] = len(cands)
    clock.lap(f"scored {len(pairs)} video pairs, {len(cands)} candidates")
    return cands, videos


# ---------------------------------------------------------------- stage 2: exact-instant check

def _check_times(pts_a: list[float], offset: float, dur_b: float, n: int) -> list[float]:
    """Up to n of a's stored frame times, evenly spread, whose instant also exists in b."""
    inside = [t for t in pts_a if t + offset >= 0.0 and (dur_b <= 0 or t + offset <= dur_b)]
    if len(inside) <= n:
        return inside
    return [inside[round(i * (len(inside) - 1) / (n - 1))] for i in range(n)] if n > 1 else inside[:1]


def _hash(rgb: np.ndarray) -> int:
    h, w = rgb.shape[:2]
    if max(h, w) > HASH_SIDE:
        f = HASH_SIDE / max(h, w)
        rgb = cv2.resize(rgb, (max(1, round(w * f)), max(1, round(h * f))), interpolation=cv2.INTER_AREA)
    return phash64(rgb)


def _best_in_window(path: str, ph_a: int, start: float, end: float, expected: float) -> tuple[int, float] | None:
    best = None
    for t, rgb in decode_window(path, max(0.0, start), end):
        key = (_hamming(ph_a, _hash(rgb)), abs(t - expected))
        if best is None or key < best[0]:
            best = (key, t)
    return None if best is None else (best[0][0], best[1])


def check_pair(job: tuple) -> dict:
    """Process-pool worker. Compares frames of both videos at the same instants. Plain data in and out."""
    a, b, path_a, path_b, times, offset, window, max_dist = job
    try:
        frames_a = list(iter_keyframes(path_a, times))
    except Exception as e:  # noqa: BLE001 - reported per pair
        return {"a": a, "b": b, "status": "error", "reason": f"{type(e).__name__}: {e}"[:200]}
    checked = passed = 0
    refined = False
    for ta, rgb in frames_a:
        ph_a = _hash(rgb)
        pad = EXACT_PAD_S if refined else window
        try:
            got = _best_in_window(path_b, ph_a, ta + offset - pad, ta + offset + pad, ta + offset)
        except Exception as e:  # noqa: BLE001 - reported per pair
            return {"a": a, "b": b, "status": "error", "reason": f"{type(e).__name__}: {e}"[:200]}
        checked += 1
        if got is not None and got[0] <= max_dist:
            passed += 1
            if not refined:  # the exact offset, from the first instant that matches
                offset, refined = got[1] - ta, True
    return {"a": a, "b": b, "status": "ok", "checked": checked, "passed": passed, "offset": offset}


def _verdict(res: dict, ratio: float) -> bool:
    checked, passed = res["checked"], res["passed"]
    return checked > 0 and passed >= max(1, math.ceil(ratio * checked))


def _cached(conn: sqlite3.Connection, c: Candidate, videos: dict[int, _Video], max_dist: int) -> dict | None:
    """The remembered result, if it was checked on the same files, threshold and (about) the same offset."""
    if videos[c.a].fp is None or videos[c.b].fp is None:
        return None
    r = conn.execute(
        "SELECT matched, cand_offset_s, max_dist, offset_s, checked, passed FROM video_pair_checks"
        " WHERE a_id=? AND b_id=? AND a_fp=? AND b_fp=?", (c.a, c.b, videos[c.a].fp, videos[c.b].fp)
    ).fetchone()
    if r is None or r["max_dist"] != max_dist or r["cand_offset_s"] is None:
        return None
    if abs(r["cand_offset_s"] - c.offset) > c.window:
        return None
    return {"a": c.a, "b": c.b, "status": "ok", "checked": r["checked"], "passed": r["passed"],
            "offset": r["offset_s"] if r["offset_s"] is not None else c.offset}


def _remember(conn: sqlite3.Connection, res: dict, c: Candidate, videos: dict[int, _Video], matched: bool,
              max_dist: int) -> None:
    if res["checked"] == 0 or videos[c.a].fp is None or videos[c.b].fp is None:
        return  # nothing was compared, or a file without fingerprint: check again next time
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO video_pair_checks (a_id, b_id, a_fp, b_fp, matched, cand_offset_s, max_dist,"
            " offset_s, checked, passed, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (c.a, c.b, videos[c.a].fp, videos[c.b].fp, int(matched), c.offset, max_dist, res["offset"],
             res["checked"], res["passed"], datetime.now().isoformat(timespec="seconds")),
        )


def _paths(conn: sqlite3.Connection, settings: Settings, ids: set[int]) -> dict[int, str]:
    roots = {r.name: r.path for r in settings.roots}
    out: dict[int, str] = {}
    lst = sorted(ids)
    for i in range(0, len(lst), 500):
        chunk = lst[i : i + 500]
        for r in conn.execute(
            f"SELECT id, root, rel_path FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk
        ):
            if r["root"] in roots:
                out[r["id"]] = os.path.join(roots[r["root"]], r["rel_path"])
    return out


def _check_failed(job: tuple, why: str) -> dict:
    return {"a": job[0], "b": job[1], "status": "error", "reason": why[:200]}


def _run_checks(jobs: list[tuple], workers: int, handle: Callable[[dict], None]) -> None:
    """check_pair for every job in worker processes. A pair whose check fails or kills the worker comes back as
    an error (not remembered: checked again next run); the other pairs go on."""
    run_jobs(check_pair, jobs, workers, handle=lambda job, res: handle(res),
             failed=lambda job, e: _check_failed(job, f"{type(e).__name__}: {e}"),
             crashed=lambda job: _check_failed(job, "the worker process died on this pair"))


def find_video_dups(conn: sqlite3.Connection, settings: Settings, stats: dict[str, int] | None = None,
                    store=None, progress: Callable[[dict], None] | None = None,
                    note: Callable[[str], None] | None = None) -> int:
    """Rebuild the 'video' and 'partial' groups; returns groups created.

    `store` is the DINOv2 FeatureStore (read-only); without it only the perceptual hash finds candidates.
    `stats`, if given, receives skipped_degenerate / skipped_fanout / candidates / checked / matched /
    errors. A pair that could not be read is left out this time and checked again on the next run.
    `note` receives the candidate search's phase times (see find_candidates).
    """
    d = settings.dup
    stats = stats if stats is not None else {}
    cands, videos = find_candidates(conn, settings, store, stats, note)
    if stats["skipped_degenerate"] or stats["skipped_fanout"]:
        log.info("video dups: skipped %d degenerate and %d high-fanout frames",
                 stats["skipped_degenerate"], stats["skipped_fanout"])
    stats.update(checked=0, matched=0, errors=0)
    by_pair = {(c.a, c.b): c for c in cands}
    results: dict[tuple[int, int], dict] = {}
    jobs = []
    paths = _paths(conn, settings, {c.a for c in cands} | {c.b for c in cands})
    for c in cands:
        hit = _cached(conn, c, videos, d.video_phash_max_distance)
        if hit is not None:
            results[(c.a, c.b)] = hit
            continue
        if c.a not in paths or c.b not in paths:
            stats["errors"] += 1
            continue
        times = _check_times(videos[c.a].pts, c.offset, videos[c.b].duration, CHECKS)
        jobs.append((c.a, c.b, paths[c.a], paths[c.b], times, c.offset, c.window, d.video_phash_max_distance))

    def handle(res: dict) -> None:
        stats["checked"] += 1
        if res["status"] != "ok":
            stats["errors"] += 1
            log.warning("video check %s-%s failed: %s", res["a"], res["b"], res.get("reason"))
        else:
            results[(res["a"], res["b"])] = res
            _remember(conn, res, by_pair[(res["a"], res["b"])], videos, _verdict(res, d.video_match_ratio),
                      d.video_phash_max_distance)
        if progress is not None:
            progress({**stats, "to_check": len(jobs)})

    _run_checks(jobs, settings.analysis.decode_workers, handle)

    full_pairs: dict[tuple[int, int], dict] = {}
    partial_pairs: dict[tuple[int, int], dict] = {}
    for key, res in results.items():
        if not _verdict(res, d.video_match_ratio):
            continue
        c = by_pair[key]
        va, vb = videos[c.a], videos[c.b]
        lo, hi = sorted((va.duration, vb.duration))
        st = {"matched_frames": c.hits, "checked": res["checked"], "passed": res["passed"],
              "ratio": round(res["passed"] / res["checked"], 4), "offset": round(res["offset"], 3)}
        x, y = sorted(key)
        if x != c.a:
            st = {**st, "offset": -st["offset"]}
        if hi > 0 and lo / hi >= d.full_duration_ratio and abs(res["offset"]) <= d.video_time_tolerance_s:
            full_pairs[(x, y)] = st
        else:
            partial_pairs[(x, y)] = st
        stats["matched"] += 1

    uf = UnionFind()
    for a, b in full_pairs:
        uf.union(a, b)

    def details(pair_stats: dict) -> dict[int, dict]:
        out: dict[int, dict] = defaultdict(lambda: {"matches": []})
        for (a, b), st in pair_stats.items():
            out[a]["matches"].append({"other": b, **st})
            out[b]["matches"].append({"other": a, **st, "offset": -st["offset"]})
        return out

    video_clusters = []
    full_detail = details(full_pairs)
    for ids in uf.clusters():
        video_clusters.append((ids, {i: full_detail[i] for i in ids}))
    partial_clusters = []
    for (a, b), st in sorted(partial_pairs.items()):
        if uf.find(a) == uf.find(b):
            continue  # already one full-duplicate group
        partial_clusters.append(([a, b], {a: {"matches": [{"other": b, **st}]},
                                          b: {"matches": [{"other": a, **st, "offset": -st["offset"]}]}}))
    ensure_detail(conn, settings, [i for ids, _ in video_clusters for i in ids])  # real detail, for the keep choice
    outliers = find_bitrate_outliers(conn)  # abnormally high bit rates: labelled, and not kept when avoidable
    stats["bitrate_outliers"] = len(outliers)
    n = write_groups(conn, settings, "video", video_clusters, bitrate_outliers=outliers)
    n += write_groups(conn, settings, "partial", partial_clusters, suggest=False, bitrate_outliers=outliers)
    return n
