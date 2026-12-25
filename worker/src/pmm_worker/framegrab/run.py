"""`framegrab` (M4 plan 4.3): find the images that are frames cut from a video (the old pmm's run_framegrab).

1. coarse (coarse.py): each image to check (coarse.TO_CHECK) gets the `coarse_top_k` video frames nearest by DINOv3; the
   videos of those at least `coarse_min_sim` alike are its candidates (one per video, at its best frame)
2. fine (fine.py): the image is read from the NAS and checked against each candidate video around that frame, in the
   process pool of `[analysis] decode_workers`. The images most alike first, so a run cut short (`--limit`, cancel)
   has done the likeliest ones
3. one transaction per image: a match is a `framegrab_matches` row (`open`) with the matched frame's thumbnail at
   thumbs/framegrab/<id>.jpg; matched or not, the image goes into `framegrab_checked` (kind 'dinov3', with its `fp`),
   so it is not checked again unless its content changes. An image or a video that could not be read is not
   recorded: tried again next run. An image with no candidate is not recorded either: a lower threshold later finds
   it again

Reads the media, never writes to them. The summary has how fast the fine step went (seconds per image and per pair)."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from pmm_worker.analysis.pipeline import is_transient
from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.errors import disk_full
from pmm_worker.framegrab import coarse
from pmm_worker.framegrab.fine import Candidate, check_image
from pmm_worker.pool import run_jobs
from pmm_worker.protocol import Emitter

THUMB_DIR = Path("thumbs") / "framegrab"


@dataclass
class Report:
    images: int = 0  # images to check (coarse.TO_CHECK) with a DINOv3 vector
    candidates: int = 0  # of them, with at least one candidate video
    pairs: int = 0  # (image, video) pairs of those
    processed: int = 0  # images the fine step went through in this run
    processed_pairs: int = 0
    matched: int = 0
    not_grab: int = 0
    nomatch: int = 0
    errors: int = 0  # not recorded: tried again next run
    skipped: int = 0  # changed while it was checked: not recorded
    fine_s: float = 0.0
    phases: dict[str, float] = field(default_factory=dict)

    def summary(self, settings: Settings) -> dict[str, Any]:
        """The `result` line of `framegrab`."""
        return {
            "min_sim": settings.framegrab.coarse_min_sim,
            "k": settings.framegrab.coarse_top_k,
            "images": self.images,
            "candidates": self.candidates,
            "pairs": self.pairs,
            "processed": self.processed,
            "processed_pairs": self.processed_pairs,
            "matched": self.matched,
            "not_grab": self.not_grab,
            "nomatch": self.nomatch,
            "errors": self.errors,
            "skipped": self.skipped,
            "left": self.candidates - self.processed,
            "left_pairs": self.pairs - self.processed_pairs,
            "fine_s": round(self.fine_s, 3),
            "s_per_image": round(self.fine_s / self.processed, 3) if self.processed else None,
            "s_per_pair": round(self.fine_s / self.processed_pairs, 3) if self.processed_pairs else None,
            "timings": {k: round(v, 3) for k, v in self.phases.items()},
        }

    def counts(self) -> dict[str, int]:
        return {"match": self.matched, "nomatch": self.nomatch, "error": self.errors}


def candidates(
    image_ids: list[int], frames: coarse.Frames, sims, idx, min_sim: float
) -> dict[int, list[tuple[int, float, float]]]:
    """Image id -> its candidate (video id, pts, likeness), one per video at its most alike frame, best first. Images
    with none are left out."""
    out: dict[int, list[tuple[int, float, float]]] = {}
    for row, image in enumerate(image_ids):
        best: dict[int, tuple[float, float]] = {}
        for s, i in zip(sims[row].tolist(), idx[row].tolist(), strict=True):
            if i < 0 or s < min_sim:
                continue
            video = int(frames.file_ids[i])
            if video not in best or s > best[video][1]:
                best[video] = (float(frames.pts[i]), float(s))
        if best:
            out[image] = sorted(((v, p, s) for v, (p, s) in best.items()), key=lambda c: (-c[2], c[0]))
    return out


def _write_thumb(data_dir: Path, match_id: int, jpeg: bytes) -> str:
    """thumbs/framegrab/<id>.jpg through a temporary file (tool data: a leftover of a rolled back row is replaced)."""
    rel = THUMB_DIR / f"{match_id}.jpg"
    path = data_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{match_id}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(jpeg)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return rel.as_posix()


def _checked(conn: sqlite3.Connection, image_id: int, fp: str | None, matched: bool) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO framegrab_checked (image_id, fp, checked_at, matched, kind)"
        " VALUES (?, ?, ?, ?, 'dinov3')",
        (image_id, fp, datetime.now().isoformat(timespec="seconds"), int(matched)),
    )


class Changed(Exception):
    """The image is not the one that was read any more (a scan saw new content, or it is gone): nothing is written."""


@contextmanager
def _transaction(conn: sqlite3.Connection, image_id: int, fp: str | None) -> Iterator[None]:
    """One image's writes (the worker's connections are in autocommit mode, db.connect), after checking inside the
    transaction, so a scan cannot slip in between, that the image is still present, analysed and of the same `fp`."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT present, analysis_state, fp FROM files WHERE id = ?", (image_id,)).fetchone()
        if row is None or (row[0], row[1], row[2]) != (1, "done", fp):
            raise Changed
        # what was found for the picture that was there before (coarse.TO_CHECK); what the owner decided stays
        conn.execute("DELETE FROM framegrab_matches WHERE image_id = ? AND status = 'open'", (image_id,))
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def store_match(conn: sqlite3.Connection, data_dir: Path, res: dict[str, Any], fp: str | None) -> int:
    """The match, its thumbnail and the check, all or nothing. Returns the match id."""
    with _transaction(conn, res["image_id"], fp):
        mid = conn.execute(
            "INSERT INTO framegrab_matches (image_id, video_id, pts, coarse_sim, ncc, inliers, scale, not_grab)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                res["image_id"],
                res["video_id"],
                res["pts"],
                res["coarse_sim"],
                res["ncc"],
                res["inliers"],
                res["scale"],
                int(res["not_grab"]),
            ),
        ).lastrowid
        rel = _write_thumb(data_dir, mid, res["thumb"])  # a failure rolls the row back
        conn.execute("UPDATE framegrab_matches SET frame_thumb = ? WHERE id = ?", (rel, mid))
        _checked(conn, res["image_id"], fp, True)
    return mid


def store_nomatch(conn: sqlite3.Connection, image_id: int, fp: str | None) -> None:
    with _transaction(conn, image_id, fp):
        _checked(conn, image_id, fp, False)


def _progress(emit: Emitter, cancel: CancelWatch, phase: str):
    def progress(done: int, total: int) -> None:
        cancel.check()
        emit.progress(phase, done, total, force=done == total)

    return progress


def framegrab(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    cancel: CancelWatch,
    use_gpu: bool = True,
    limit: int | None = None,
) -> Report:
    cfg = settings.framegrab
    report = Report()
    t0 = time.perf_counter()
    emit.phase("read", "動画のコマと特徴を読む", None)
    images = coarse.pictures(conn, data_dir, coarse.images_to_check(conn))
    # every frame of every video: only when there is an image to look for
    frames = coarse.video_frames(conn, data_dir) if len(images) else images
    report.images = len(images)
    cancel.check()
    t1 = time.perf_counter()
    report.phases["read"] = t1 - t0

    emit.phase("coarse", "似ている動画のコマを探す", len(images))
    sims, idx = coarse.nearest(
        images, frames, cfg.coarse_top_k, cfg.gpu_search and use_gpu, _progress(emit, cancel, "coarse")
    )
    image_ids = [int(i) for i in images.file_ids.tolist()]
    found = candidates(image_ids, frames, sims, idx, cfg.coarse_min_sim)
    del sims, idx, images, frames
    report.candidates = len(found)
    report.pairs = sum(len(c) for c in found.values())
    t2 = time.perf_counter()
    report.phases["coarse"] = t2 - t1

    order = sorted(found, key=lambda i: (-found[i][0][2], i))  # the most alike first
    if limit is not None:
        order = order[:limit]
    jobs = _jobs(conn, settings, found, order, emit, report)
    cancel.check()

    emit.phase("fine", "候補を NAS から読んで確かめる", len(order))
    fps = _fps(conn, order)
    done_before = report.processed  # images left out by _jobs (no path) count as processed errors already

    def handle(job: tuple, res: dict[str, Any]) -> None:
        image_id = job[0]
        try:
            if res["status"] == "match":
                store_match(conn, data_dir, res, fps.get(image_id))
                report.matched += 1
                report.not_grab += int(res["not_grab"])
            elif res["status"] == "nomatch":
                store_nomatch(conn, image_id, fps.get(image_id))
                report.nomatch += 1
            else:
                report.errors += 1
                emit.item("warn", f"読めませんでした: {res['reason']}", file_id=image_id, path=job[1], retry=True)
        except sqlite3.Error:
            raise  # the DB itself: stop (what was written stays)
        except Changed:
            report.skipped += 1  # read before a scan saw it change: checked as it is now on the next run
        except Exception as e:  # this image only (its thumbnail...): not recorded, tried again
            if disk_full(e):
                raise  # so will be every other one's
            report.errors += 1
            emit.item(
                "warn",
                f"書けませんでした: {type(e).__name__}: {e}"[:200],
                file_id=image_id,
                path=job[1],
                retry=is_transient(e),
            )
        report.processed += 1
        report.processed_pairs += len(job[2])
        report.fine_s = time.perf_counter() - t2
        done = report.processed - done_before
        rate = done / report.fine_s if report.fine_s > 0 else None
        emit.progress(
            "fine",
            report.processed,
            len(order),
            rate=rate,
            eta_s=(len(order) - report.processed) / rate if rate else None,
            counts=report.counts(),
            force=report.processed == len(order),
        )
        cancel.check()  # between two images: every image recorded so far is whole

    def failed(job: tuple, e: Exception) -> dict[str, Any]:
        return {"image_id": job[0], "status": "error", "reason": f"{type(e).__name__}: {e}"[:200]}

    def crashed(job: tuple) -> dict[str, Any]:
        return {"image_id": job[0], "status": "error", "reason": "the worker process died on it"}

    run_jobs(check_image, jobs, settings.analysis.decode_workers, handle, failed, crashed)
    report.fine_s = time.perf_counter() - t2
    report.phases["fine"] = report.fine_s
    return report


def _fps(conn: sqlite3.Connection, ids: list[int]) -> dict[int, str | None]:
    out: dict[int, str | None] = {}
    for a in range(0, len(ids), 500):
        chunk = ids[a : a + 500]
        out.update(
            conn.execute(f"SELECT id, fp FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        )
    return out


def _jobs(
    conn: sqlite3.Connection,
    settings: Settings,
    found: dict[int, list[tuple[int, float, float]]],
    order: list[int],
    emit: Emitter,
    report: Report,
) -> list[tuple]:
    """The fine step's jobs (fine.check_image) for the images of `order`. An image whose root is not in the settings
    is counted as an error (and processed) here; a video whose root is not is left out of its candidates."""
    roots = {r.name: r.path for r in settings.roots}
    ids = sorted(set(order) | {v for i in order for v, _, _ in found[i]})
    info: dict[int, tuple[str, str, float | None]] = {}
    for a in range(0, len(ids), 500):
        chunk = ids[a : a + 500]
        for fid, root, rel, interval in conn.execute(
            f"SELECT id, root, rel_path, frame_interval_s FROM files WHERE id IN ({','.join('?' * len(chunk))})",
            chunk,
        ):
            info[fid] = (root, rel, interval)

    def path_of(fid: int) -> str | None:
        root, rel, _ = info[fid]
        base = roots.get(root)
        return None if base is None else os.path.join(base, rel)

    jobs = []
    for image_id in order:
        ipath = path_of(image_id)
        cands = []
        for video_id, pts, sim in found[image_id]:
            vpath = path_of(video_id)
            if vpath is not None:
                window = info[video_id][2] or settings.analysis.frame_interval_s
                cands.append(Candidate(video_id, vpath, pts, float(window), sim))
        if ipath is None or not cands:
            report.errors += 1
            report.processed += 1
            report.processed_pairs += len(found[image_id])
            emit.item("warn", "画像か候補の動画の最上位フォルダが設定にありません", file_id=image_id)
            continue
        jobs.append((image_id, ipath, cands, settings.framegrab))
    return jobs
