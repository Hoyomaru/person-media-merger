"""Real detail of an image or video, to tell a true high resolution from an enlarged (upscaled) copy.

A frame is shrunk by a factor s and enlarged back; the error is the detail finer than s. The ratio
q(s) = error(s) / error(s / 2) is high for real detail and very small when the frame was itself enlarged
from a resolution of about s: there is almost no detail between s and 1.

Calibration (2026-11-08). Detailed content (Mandelbrot): native 0.55-0.75, enlarged x2 0.05-0.13 (a 1080p
-> 4K HEVC re-encode: 0.10). Real photographs (14 Windows wallpapers, soft): native at s=0.5 0.12-0.36;
enlarged from 0.5 0.04-0.13 (cubic/Lanczos), up to 0.25 after JPEG; small enlargements (x1.33, x1.5) overlap
the native values completely, and so did a spectral "cliff" test. So only a clear case is called enlarged:
a size ratio of at most MAX_RATIO (about x1.67 per side or more) and q below UPSCALE_Q. Anything else keeps
its full size, as before; a blurred native photo may read as enlarged, but it then really holds little more.

The values for each scale are stored per file (files.detail_q, valid while files.detail_fp equals fp).
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from typing import Any
from collections.abc import Iterable, Mapping

import cv2
import numpy as np
import pillow_heif
from PIL import Image, ImageOps, UnidentifiedImageError

from pmm.analysis.pipeline import is_transient
from pmm.media.frames import iter_keyframes
from pmm.pool import run_jobs

pillow_heif.register_heif_opener()

SCALES = (0.85, 0.75, 0.667, 0.6, 0.5, 0.4, 0.333, 0.25)
UPSCALE_Q = 0.12  # q below this at the size ratio: the larger copy has no more detail than the smaller one
MAX_RATIO = 0.6  # only judged when the smaller copy is at most this size per side (small steps are unreliable)
ASPECT_TOL = 0.03  # the two copies must have the same aspect ratio (else the scale is not one number)
CROP = 2048  # the measure looks at the centre at most this big (frequency content does not need the whole)
_BORDER = 8
_VIDEO_AT = (0.25, 0.5, 0.75)  # parts of the duration whose keyframes are measured


def _round_trip_error(g: np.ndarray, s: float) -> float:
    h, w = g.shape
    d = cv2.resize(g, (max(8, round(w * s)), max(8, round(h * s))), interpolation=cv2.INTER_AREA)
    r = (g - cv2.resize(d, (w, h), interpolation=cv2.INTER_CUBIC))[_BORDER:-_BORDER, _BORDER:-_BORDER]
    return float(np.mean(r * r))


def qcurve(gray: np.ndarray) -> dict[float, float] | None:
    """q(s) for SCALES, or None for a frame too small or too flat to say anything."""
    h, w = gray.shape
    if min(h, w) < 64:
        return None
    y, x = max(0, (h - CROP) // 2), max(0, (w - CROP) // 2)
    g = gray[y : y + CROP, x : x + CROP].astype(np.float32)
    out = {}
    for s in SCALES:
        low = _round_trip_error(g, s / 2)
        if low < 1e-3:
            return None  # a flat picture
        out[s] = _round_trip_error(g, s) / low
    return out


def _gray_image(path: str) -> np.ndarray:
    with Image.open(path) as im:
        upright = ImageOps.exif_transpose(im)
        return np.asarray(upright.convert("L"))


def measure(job: tuple) -> dict:
    """Process-pool worker: (file_id, path, kind, duration) -> {'id', 'q' (dict or None), 'error'}."""
    fid, path, kind, duration = job
    try:
        if kind == "image":
            curves = [qcurve(_gray_image(path))]
        else:
            times = [duration * f for f in _VIDEO_AT] if duration and duration > 0 else [0.0]
            curves = [qcurve(cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)) for _, rgb in iter_keyframes(path, times)]
        curves = [c for c in curves if c]
        if not curves:
            return {"id": fid, "q": None, "error": ""}
        return {"id": fid, "q": {str(s): float(np.median([c[s] for c in curves])) for s in SCALES}, "error": ""}
    except Exception as e:  # noqa: BLE001 - I/O is tried again next run, the rest is recorded
        if _io_trouble(e):  # the NAS: try again next run
            return {"id": fid, "q": None, "error": f"{type(e).__name__}: {e}"[:200]}
        return {"id": fid, "q": None, "error": ""}  # the file itself: remembered as "not measurable"


def _io_trouble(e: BaseException) -> bool:
    """Reading trouble (retry later) as opposed to a file that cannot be decoded. Pillow reports a corrupt or
    unknown image as OSError (UnidentifiedImageError, "image file is truncated" without errno)."""
    if isinstance(e, UnidentifiedImageError) or (type(e) is OSError and e.errno is None):
        return False
    return is_transient(e)


def ensure(conn: sqlite3.Connection, settings, file_ids: Iterable[int], workers: int | None = None) -> dict:
    """Measure the files among file_ids whose stored measure is missing or stale. Returns counts."""
    ids = sorted(set(file_ids))
    roots = {r.name: r.path for r in settings.roots}
    jobs = []
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in conn.execute(
            "SELECT id, root, rel_path, kind, duration, fp, detail_fp FROM files "
            f"WHERE id IN ({','.join('?' * len(chunk))})", chunk,
        ):
            if r["fp"] is None or r["detail_fp"] == r["fp"] or r["root"] not in roots:
                continue
            jobs.append(((r["id"], os.path.join(roots[r["root"]], r["rel_path"]), r["kind"], r["duration"]), r["fp"]))
    stats = {"measured": 0, "errors": 0}

    def store(res: dict, fp: str) -> None:
        if res["error"]:
            stats["errors"] += 1  # NAS trouble: not stored, measured again next time
            return
        with conn:
            conn.execute("UPDATE files SET detail_q=?, detail_fp=? WHERE id=?",
                         (None if res["q"] is None else json.dumps(res["q"]), fp, res["id"]))
        stats["measured"] += 1

    workers = settings.analysis.decode_workers if workers is None else workers
    fp_of = {job[0]: fp for job, fp in jobs}
    run_jobs(
        measure, [job for job, _ in jobs], workers if len(jobs) > 1 else 0,
        handle=lambda job, res: store(res, fp_of[job[0]]),
        failed=lambda job, e: {"id": job[0], "q": None, "error": f"{type(e).__name__}: {e}"},  # tried next time
        crashed=lambda job: {"id": job[0], "q": None, "error": ""},  # kills the decoder: not measurable, remembered
    )
    return stats


def _get(m: Any, key: str) -> Any:
    if isinstance(m, Mapping) or hasattr(m, "keys"):
        try:
            return m[key]
        except (KeyError, IndexError):
            return None
    return getattr(m, key, None)


def _q_at(q: dict, s: float) -> float | None:
    """q at the smallest measured scale not below s (never a scale finer than the smaller copy)."""
    at = min((x for x in SCALES if x >= s - 0.01), default=None)
    if at is None:
        return None
    return q.get(str(at), q.get(at))


def effective_pixels(members: Iterable[Any]) -> dict[int, int]:
    """id -> pixels the file really carries. A larger member whose detail stops at a smaller member's size
    counts as that smaller size (the smallest such member)."""
    ms = list(members)
    pix = {_get(m, "id"): (_get(m, "width") or 0) * (_get(m, "height") or 0) for m in ms}
    out = dict(pix)
    for b in ms:
        raw = _get(b, "detail_q")
        if not raw or _get(b, "detail_fp") != _get(b, "fp"):
            continue  # not measured, not measurable, or measured on an older content of the file
        q = json.loads(raw) if isinstance(raw, str) else raw
        pb = pix[_get(b, "id")]
        wb, hb = _get(b, "width"), _get(b, "height")
        for a in sorted(ms, key=lambda m: pix[_get(m, "id")]):
            pa = pix[_get(a, "id")]
            if pa <= 0 or pa >= pb:
                continue
            if abs(_get(a, "width") / _get(a, "height") - wb / hb) > ASPECT_TOL * (wb / hb):
                continue  # cropped or letterboxed copy: no single scale
            s = math.sqrt(pa / pb)
            if s > MAX_RATIO or s < SCALES[-1] - 0.01:
                continue  # too close to judge, or smaller than measured
            v = _q_at(q, s)
            if v is not None and v < UPSCALE_Q:
                out[_get(b, "id")] = pa
                break
    return out
