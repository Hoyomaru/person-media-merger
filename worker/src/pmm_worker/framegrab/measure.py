"""`framegrab --measure` (M4 plan 4.2): how low `[framegrab] coarse_min_sim` has to be for the coarse step (DINOv3) to
find the frame grabs known so far, and how many images and pairs the fine step would then have to check. Nothing is
written but the run's own row in worker_runs, whose summary the 「処理」 screen shows: numbers only, no names, no paths.

- The known matches (`framegrab_matches`, every status; the old pmm's were confirmed by their geometry) are the right
  answers: an image's match is found when its video, or a video of the same content (`fp` or `full_hash`), is among
  the image's k nearest video frames, as alike as the threshold or more. Counted with `coarse_top_k` and with `WIDE`,
  to show whether a larger k would find more. A match whose image has no DINOv3 vector or whose video has no frame
  with one is left out (and counted).
- The images to check (coarse.TO_CHECK): for each threshold, those with at least one candidate and the (image, video)
  pairs the fine step would read from the NAS.
"""

import math
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.framegrab import coarse
from pmm_worker.match_people import _content_keys
from pmm_worker.protocol import Emitter

THRESHOLDS = tuple(round(0.30 + 0.05 * i, 2) for i in range(14))  # 0.30 .. 0.95
WIDE = 20  # the larger k the known matches are also looked for with
SHARES = (0.99, 0.95)  # the shares of the known matches the threshold to find them is looked up for


def _progress(emit: Emitter, cancel: CancelWatch, phase: str) -> Callable[[int, int], None]:
    def progress(done: int, total: int) -> None:
        cancel.check()
        emit.progress(phase, done, total, force=done == total)

    return progress


def known_pairs(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """The (image, video) of every known match whose files are both present."""
    return conn.execute(
        "SELECT DISTINCT m.image_id, m.video_id FROM framegrab_matches m"
        " JOIN files i ON i.id = m.image_id AND i.present = 1 JOIN files v ON v.id = m.video_id AND v.present = 1"
        " ORDER BY m.image_id, m.video_id"
    ).fetchall()


def content_groups(content: dict[int, tuple[str | None, str | None]]) -> dict[int, int]:
    """File id -> a file id standing for all the files of the same content (linked by fp or full_hash)."""
    parent = {f: f for f in content}

    def root(f: int) -> int:
        while parent[f] != f:
            parent[f] = parent[parent[f]]
            f = parent[f]
        return f

    first: dict[tuple[str, str], int] = {}
    for f, keys in content.items():
        for key in _content_keys(*keys):
            parent[root(f)] = root(first.setdefault(key, f))
    return {f: root(f) for f in content}


def video_groups(conn: sqlite3.Connection) -> dict[int, int]:
    """Video id -> a video id standing for every video of the same content."""
    return content_groups(
        {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, fp, full_hash FROM files WHERE kind = 'video'")}
    )


def found_likeness(
    pairs: list[tuple[int, int]],
    image_row: dict[int, int],
    sims: np.ndarray,
    idx: np.ndarray,
    frame_files: np.ndarray,
    group: dict[int, int],
    k: int,
) -> list[float]:
    """Each pair's likeness when its video (or one of the same content) is among the image's first k frames, the best
    of them; -inf when it is not."""
    out = []
    for image, video in pairs:
        row = image_row[image]
        want = group.get(video, video)
        best = -math.inf
        for s, i in zip(sims[row, :k].tolist(), idx[row, :k].tolist(), strict=True):
            if i >= 0 and group.get(int(frame_files[i]), int(frame_files[i])) == want:
                best = max(best, s)
        out.append(best)
    return out


def lowest_for(likeness: list[float], share: float) -> float | None:
    """The highest threshold (to two places, rounded down) that keeps `share` of the pairs found; None when that many
    are not found at all."""
    if not likeness:
        return None
    ordered = sorted(likeness, reverse=True)
    at = ordered[max(math.ceil(share * len(ordered)) - 1, 0)]
    return None if at == -math.inf else math.floor(at * 100) / 100


def measure(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    cancel: CancelWatch,
    use_gpu: bool = True,
) -> dict[str, Any]:
    k = settings.framegrab.coarse_top_k
    wide = max(k, WIDE)
    gpu = settings.framegrab.gpu_search and use_gpu
    emit.phase("read", "動画のコマと特徴を読む", None)
    frames = coarse.video_frames(conn, data_dir)
    with_frames = set(frames.file_ids.tolist())
    cancel.check()

    pairs = known_pairs(conn)
    images = coarse.pictures(conn, data_dir, {i for i, _ in pairs})
    image_row = {int(f): r for r, f in enumerate(images.file_ids.tolist())}
    usable = [(i, v) for i, v in pairs if i in image_row and v in with_frames]
    cancel.check()
    emit.phase("known", "見つかっている切り抜きを探し直す", len(images))
    sims, idx = coarse.nearest(images, frames, wide, gpu, _progress(emit, cancel, "known"))
    group = video_groups(conn)
    found = {kk: found_likeness(usable, image_row, sims, idx, frames.file_ids, group, kk) for kk in (k, wide)}
    del sims, idx, images

    emit.phase("read_todo", "調べる画像の特徴を読む", None)
    todo = coarse.pictures(conn, data_dir, coarse.images_to_check(conn))
    cancel.check()
    emit.phase("todo", "調べる画像の候補を数える", len(todo))
    sims, idx = coarse.nearest(todo, frames, k, gpu, _progress(emit, cancel, "todo"))
    # the best likeness of each (image, video) pair among the image's k frames, as the fine step would get them
    best: dict[tuple[int, int], float] = {}
    for row, image in enumerate(todo.file_ids.tolist()):
        for s, i in zip(sims[row].tolist(), idx[row].tolist(), strict=True):
            if i >= 0:
                key = (image, int(frames.file_ids[i]))
                best[key] = max(best.get(key, -math.inf), s)
    image_best: dict[int, float] = {}
    for (image, _), s in best.items():
        image_best[image] = max(image_best.get(image, -math.inf), s)

    return {
        "k": k,
        "wide": wide,
        "current": settings.framegrab.coarse_min_sim,
        "thresholds": list(THRESHOLDS),
        "known": {
            "pairs": len(usable),
            "excluded": len(pairs) - len(usable),
            "found": [sum(1 for s in found[k] if s >= t) for t in THRESHOLDS],
            "found_wide": [sum(1 for s in found[wide] if s >= t) for t in THRESHOLDS],
            "lowest": {f"{share:g}": lowest_for(found[k], share) for share in SHARES},
        },
        "to_check": {
            "images": len(todo),
            "videos": len(with_frames),
            "with_candidates": [sum(1 for s in image_best.values() if s >= t) for t in THRESHOLDS],
            "pairs": [sum(1 for s in best.values() if s >= t) for t in THRESHOLDS],
        },
    }
