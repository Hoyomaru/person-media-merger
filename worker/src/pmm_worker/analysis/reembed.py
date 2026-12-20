"""`reembed` (models plan 3.18): give the files analyzed before the newer models their vectors.

The files are read, decoded and searched for faces exactly as `analyze` does, through the same stages. What differs is
the writing: the rows of `frames` and `faces` stay as they are (persons' covers and the owner's decisions hang on
their ids), and only the vectors that are missing are added. Each frame is matched to its row by order and time, each
face by its box; if any does not match one to one, nothing is written for the file and it is counted as `unmatched`.
Nothing here changes a file's analysis_state, so a file that cannot be read keeps its old analysis.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

from pmm_worker import db
from pmm_worker.analysis import pipeline
from pmm_worker.analysis.pipeline import AnalyzeReport, DecodeOut, Models
from pmm_worker.dims import FACE_VEC_DIMS, FRAME_VEC_DIMS
from pmm_worker.fs.fingerprint import video_fp
from pmm_worker.media.frames import remove_letterbox

if TYPE_CHECKING:
    from pmm_worker.analysis.models import RawFace
    from pmm_worker.cancel import CancelWatch
    from pmm_worker.config import Settings
    from pmm_worker.protocol import Emitter

PTS_TOLERANCE_S = 0.001
SAME_FACE_IOU = 0.7  # the detector never keeps two boxes of one frame that overlap this much


def load_models(models_dir: Path) -> Models:
    """The new models, and of buffalo_l only what finds the faces."""
    from pmm_worker.analysis.models import load_face_model

    face = load_face_model(models_dir, recognition=False, pose=False)
    return Models(face, old_face=False, new=pipeline.load_new_models(models_dir))


@dataclass
class ReembedReport(AnalyzeReport):
    unmatched: int = 0  # left alone: the frames or faces found now are not the ones in the DB

    def summary(self) -> dict[str, Any]:
        return {**super().summary(), "unmatched": self.unmatched}

    def counts(self) -> dict[str, int]:
        return {**super().counts(), "unmatched": self.unmatched}


@dataclass
class _Found(pipeline._Result):
    pts: list[float | None] = field(default_factory=list)  # per frame
    boxes: list[np.ndarray] = field(default_factory=list)  # per frame: a row (x1, y1, x2, y2) per face, original pixels


class _Pipeline(pipeline._Pipeline):
    def _video_fp(self, job: pipeline._Job, size: int) -> str:
        """The stored one while the file looks untouched, else of what is there now: the writer compares them."""
        if job.fp and job.stat == (job.size, job.mtime_ns):
            return job.fp
        s = self.settings
        return video_fp(job.path, size, s.video_fp_points, s.video_fp_chunk_bytes)

    def _analyze_frames(self, job: pipeline._Job, fp, fh, out: DecodeOut) -> _Found:
        crops: list[np.ndarray] = []
        found: list[tuple[np.ndarray, RawFace]] = []
        boxes: list[np.ndarray] = []
        for fr in out.frames:
            crops.append(remove_letterbox(fr.rgb)[0])
            faces = self._detect(fr.rgb)
            found += [(fr.rgb, f) for f in faces]
            boxes.append(np.array([f.bbox for f in faces], np.float64).reshape(-1, 4) * fr.scale)
        vecs = self._vectors(crops, found)
        return _Found(job, "ok", fp=fp, vecs=vecs, pts=[fr.pts for fr in out.frames], boxes=boxes)


def _same_pts(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= PTS_TOLERANCE_S


def match_boxes(found: np.ndarray, rows: np.ndarray) -> list[int] | None:
    """For each found box the index of its row, or None unless every box and every row has exactly one partner."""
    if len(found) != len(rows):
        return None
    if not len(found):
        return []
    a, b = found[:, None], rows[None]
    inter = np.prod(np.clip(np.minimum(a[..., 2:], b[..., 2:]) - np.maximum(a[..., :2], b[..., :2]), 0, None), axis=-1)
    area = lambda x: np.prod(x[..., 2:] - x[..., :2], axis=-1)
    same = inter >= SAME_FACE_IOU * np.maximum(area(a) + area(b) - inter, 1e-9)
    if not ((same.sum(axis=0) == 1).all() and (same.sum(axis=1) == 1).all()):
        return None
    return [int(i) for i in same.argmax(axis=1)]


class _Writer(pipeline._Writer):
    state = "done"

    def write(self, r: pipeline._Result, report: ReembedReport) -> None:
        job = r.job
        try:
            if r.status == "ok":
                self._begin()
                if self._changed(r):
                    self.conn.rollback()
                    report.retried += 1
                    self._retry(
                        job, "解析のあとでファイルが変わっているので、足しませんでした（走査と解析をしてください）"
                    )
                elif reason := self._fill(r):
                    self.conn.rollback()
                    report.unmatched += 1
                    self.emit.item("warn", reason, file_id=job.id, path=job.path)
                else:
                    self.conn.commit()
                    report.done += 1
            elif r.status == "error":  # the file keeps the analysis it has
                report.errors += 1
                self._error(job, r.reason)
            else:
                report.retried += 1
                self._retry(job, r.reason)
        except BaseException as e:
            self._abort()
            if not isinstance(e, Exception):
                raise
            reason = pipeline._reason("write failed", e)
            if isinstance(e, (OSError, sqlite3.Error)):
                report.retried += 1
                self._retry(job, reason)
            else:
                report.errors += 1
                self._error(job, reason)

    def _changed(self, r: pipeline._Result) -> bool:
        """Is the file not the one that was analyzed? Its fingerprint says so; the times alone do not, as the scan's
        can lag behind the file's (pipeline._Writer._unchanged)."""
        job = r.job
        same = r.fp == job.fp if job.fp else job.stat == (job.size, job.mtime_ns)
        return not same or not self._unchanged(job)

    def _fill(self, r: _Found) -> str | None:
        """Add the vectors the file's rows lack, inside the open transaction; or say why they do not fit."""
        conn, job = self.conn, r.job
        frames = conn.execute("SELECT id, pts FROM frames WHERE file_id=? ORDER BY idx", (job.id,)).fetchall()
        if len(frames) != len(r.pts) or not all(_same_pts(row[1], p) for row, p in zip(frames, r.pts, strict=True)):
            return "コマが解析のときと合わないので、足しませんでした"
        frame_ids = [row[0] for row in frames]
        face_ids: list[int] = []  # in the order of the vectors
        for frame_id, boxes in zip(frame_ids, r.boxes, strict=True):
            rows = conn.execute("SELECT id, x1, y1, x2, y2 FROM faces WHERE frame_id=?", (frame_id,)).fetchall()
            at = match_boxes(boxes, np.array([tuple(row)[1:] for row in rows], np.float64).reshape(-1, 4))
            if at is None:
                return "見つけた顔が解析のときと合わないので、足しませんでした"
            face_ids += [rows[i][0] for i in at]
        for kinds, table, key, ids in (
            (FRAME_VEC_DIMS, "frame_vecs", "frame_id", frame_ids),
            (FACE_VEC_DIMS, "face_vecs", "face_id", face_ids),
        ):
            for kind in kinds:
                self._add(kind, table, key, ids, r.vecs[kind])
        for store in self.stores.values():
            store.commit()
        # it works now: forget old strikes (a file that keeps failing the models is reported, not marked)
        conn.execute("UPDATE files SET model_failures=0 WHERE id=? AND model_failures<>0", (job.id,))
        return None

    def _add(self, kind: str, table: str, key: str, ids: list[int], vecs: np.ndarray) -> None:
        sql = f"SELECT 1 FROM {table} WHERE {key}=? AND kind=?"
        lacking = [i for i, owner in enumerate(ids) if self.conn.execute(sql, (owner, kind)).fetchone() is None]
        if lacking:
            self.conn.executemany(
                f"INSERT INTO {table} ({key}, kind, shard, row) VALUES (?,?,?,?)",
                [(ids[i], kind, *loc) for i, loc in zip(lacking, self.stores[kind].append(vecs[lacking]), strict=True)],
            )


def reembed(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    models: Models | None,
    emit: Emitter,
    cancel: CancelWatch,
    limit: int | None = None,
) -> ReembedReport:
    """Files whose vectors are all there are not read again, so a stopped run goes on where it was. `models` may be
    None when there is nothing to do."""
    report = ReembedReport()
    jobs = pipeline._select(conn, settings, limit, None, db.LACKS_NEW_VECTORS)
    emit.phase("reembed", "新しいモデルの特徴を足す", len(jobs))
    if jobs:
        if models is None:
            raise ValueError("no models")
        pipeline.run_jobs(conn, settings, data_dir, models, emit, cancel, jobs, report, "reembed", _Pipeline, _Writer)
    return report
