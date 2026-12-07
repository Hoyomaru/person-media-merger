"""Videos whose bit rate is far outside the norm of the collection itself (spec 7.7).

The yardstick is the collection, not fixed numbers: videos are grouped by codec and resolution class, and
in each group the data per pixel and second (bits / (width x height x seconds)) is compared with the group's
median. Only clear outliers are reported: at least MIN_RATIO times the median AND a robust z-score of at
least MIN_Z on the log scale (median and MAD), in groups of at least MIN_GROUP videos.

The file size includes the sound, so the sound's bit rate (files.audio_bps, from the analysis; a typical
value for the codec when the container does not report it) is taken off first: a small video with rich or
lossless sound is not called bloated. Without that value (not analyzed yet) AUDIO_ALLOWANCE is taken off,
at most half the file's rate. Videos smaller than MIN_SHORT_SIDE or shorter than MIN_SECONDS (mostly
keyframes and container overhead) are not judged.
"""
from __future__ import annotations

import math
import sqlite3
import statistics
from collections import defaultdict

MIN_RATIO = 3.0  # at least this many times the median of its group
MIN_Z = 4.0  # robust z-score (log scale, 1.4826 x MAD): far beyond the ordinary spread
MIN_GROUP = 50  # smaller groups are not judged
MIN_SECONDS = 5.0
MIN_SHORT_SIDE = 240
AUDIO_ALLOWANCE = 320_000  # bits per second taken off when the sound's own rate is unknown
_SHORT_SIDE = (240, 360, 480, 720, 1080, 1440)  # resolution classes by the short side; above 1440 is one


def _resolution_class(w: int, h: int) -> int:
    short = min(w, h)
    for i, limit in enumerate(_SHORT_SIDE):
        if short <= limit:
            return i
    return len(_SHORT_SIDE)


def find_outliers(conn: sqlite3.Connection) -> dict[int, float]:
    """file id -> how many times its group's median data per pixel and second, for the clear outliers."""
    groups: dict[tuple, list[tuple[int, float]]] = defaultdict(list)
    for r in conn.execute(
        "SELECT id, size, duration, width, height, codec, audio_bps FROM files WHERE kind='video' AND present=1 "
        "AND analysis_state='done' AND size > 0 AND duration >= ? AND width > 0 AND height > 0",
        (MIN_SECONDS,),
    ):
        if min(r["width"], r["height"]) < MIN_SHORT_SIDE:
            continue
        rate = r["size"] * 8 / r["duration"]
        audio = r["audio_bps"] if r["audio_bps"] is not None else min(AUDIO_ALLOWANCE, 0.5 * rate)
        video_rate = max(rate - audio, 0.1 * rate)  # never below a tenth: keeps the log finite
        density = video_rate / (r["width"] * r["height"])
        groups[((r["codec"] or "").lower(), _resolution_class(r["width"], r["height"]))].append(
            (r["id"], math.log(density)))
    out: dict[int, float] = {}
    for members in groups.values():
        if len(members) < MIN_GROUP:
            continue
        logs = [x for _, x in members]
        med = statistics.median(logs)
        mad = statistics.median(abs(x - med) for x in logs)
        spread = 1.4826 * mad if mad > 0 else None  # no spread at all: the ratio alone decides
        for fid, x in members:
            ratio = math.exp(x - med)
            if ratio >= MIN_RATIO and (spread is None or (x - med) / spread >= MIN_Z):
                out[fid] = round(ratio, 1)
    return out
