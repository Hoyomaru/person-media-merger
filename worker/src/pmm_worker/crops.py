"""`crops`: faces cut from their original files (design doc 4.2), as data_dir/crops/<id // 1000>/<id>_<size>.jpg.

Carried over from the old pmm's people/face_crop.py (crop_original and _cut: the same framing, a square with a margin
round the box). What changed: many faces in one run, each file decoded once for all its faces, and the crop written
to data_dir instead of handed back. Reads the media, writes only data_dir/crops/.

A face is cut only when its file is analysed (analysis_state 'done'): a file that changed since is pending again, and
its boxes describe the old content. A face whose file is gone, unreadable or no longer has the frame counts as failed;
a face id that is not in the DB (re-analysis gives faces new ids) is skipped.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pillow_heif
from PIL import Image, ImageOps

from pmm_worker.analysis.pipeline import IMAGE_FORMATS, is_transient
from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.media.frames import SEEK_TOLERANCE_S, decode_window, iter_keyframes
from pmm_worker.protocol import Emitter

pillow_heif.register_heif_opener()

DEFAULT_SIZE = 160
MAX_SIZE = 1024
JPEG_QUALITY = 90
PTS_TOLERANCE_S = 0.05  # the very frame the analysis took, never a neighbour
_NUDGE_S = 1e-6  # far above a float's error on pts, far below a tick of any usual time base


def crop_path(data_dir: Path, face_id: int, size: int) -> Path:
    return Path(data_dir) / "crops" / str(face_id // 1000) / f"{face_id}_{size}.jpg"


@dataclass
class CropsReport:
    made: int = 0
    skipped: int = 0  # no such face
    failed: int = 0

    def summary(self) -> dict[str, Any]:
        """The `result` line of `crops`."""
        return {"made": self.made, "skipped": self.skipped, "failed": self.failed}


class _Failed(Exception):
    """This face (or its whole file) cannot be cut; the message says why (Japanese, for the `item` line)."""

    def __init__(self, message: str, retry: bool = False):
        super().__init__(message)
        self.retry = retry


def cut(rgb: np.ndarray, box: tuple[float, float, float, float], size: int) -> bytes | None:
    """The box with a margin round it, as a size x size JPEG; None when it is outside the picture.
    face_crop._cut of the old pmm, on RGB."""
    x1, y1, x2, y2 = box
    cx, cy, half = (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1) * 0.65
    left, top = int(max(0, cx - half)), int(max(0, cy - half))
    right, bottom = int(min(rgb.shape[1], cx + half)), int(min(rgb.shape[0], cy + half))
    if right - left < 2 or bottom - top < 2:
        return None
    crop = rgb[top:bottom, left:right]
    shrink = crop.shape[0] > size or crop.shape[1] > size
    crop = cv2.resize(crop, (size, size), interpolation=cv2.INTER_AREA if shrink else cv2.INTER_CUBIC)
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(crop, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    return buf.tobytes() if ok else None


def _image(path: str) -> np.ndarray:
    with Image.open(path, formats=IMAGE_FORMATS) as im:  # decoded as the analysis decoded it (analysis.pipeline.decode_image)
        return np.asarray(ImageOps.exif_transpose(im).convert("RGB"))


def _video_frame(path: str, pts: float) -> np.ndarray:
    """The frame the analysis took at `pts` (a keyframe, as iter_keyframes gave it).

    First the cheap way: seek to that keyframe. The seek is nudged past `pts` because `pts` is a float of
    ticks * time base, and turning it back into ticks truncates; about a third of the time (time base 1/90000,
    1/30000, 1/600) that lands one tick early, and the seek then finds the keyframe before. Containers that seek
    imprecisely (MPEG-TS) still land on an earlier keyframe; then decode on from it to the frame at `pts`."""
    for got, rgb in iter_keyframes(path, [pts + _NUDGE_S]):
        if abs(got - pts) < PTS_TOLERANCE_S:
            return rgb
    for _, rgb in decode_window(path, pts - SEEK_TOLERANCE_S, pts + SEEK_TOLERANCE_S):
        return rgb
    raise _Failed("解析したときのコマが動画から取り出せませんでした")


def _write(data_dir: Path, face_id: int, size: int, jpeg: bytes) -> None:
    """Tool data, safe to replace: a temporary file of its own, then os.replace."""
    path = crop_path(data_dir, face_id, size)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{face_id}_{size}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(jpeg)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class _Source:
    """Decodes a picture (an image, or one video frame) once for all the faces on it."""

    def __init__(self) -> None:
        self._key: tuple[str, float | None] | None = None
        self._rgb: np.ndarray | None = None
        self._error: _Failed | None = None

    def get(self, path: str, kind: str, pts: float | None) -> np.ndarray:
        key = (path, pts if kind == "video" else None)
        if key != self._key:
            self._key, self._rgb, self._error = key, None, None
            try:
                if kind == "video":
                    if pts is None:
                        raise _Failed("コマの時刻がありません")
                    self._rgb = _video_frame(path, pts)
                else:
                    self._rgb = _image(path)
            except _Failed as e:
                self._error = e
            except FileNotFoundError:
                self._error = _Failed("元のファイルがありません")
            except Exception as e:  # noqa: BLE001 - one file that cannot be read does not stop the others
                self._error = _Failed(f"読めませんでした: {type(e).__name__}: {e}"[:200], retry=is_transient(e))
        if self._error is not None:
            raise self._error
        assert self._rgb is not None
        return self._rgb


def make_crops(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    face_ids: list[int],
    size: int,
    emit: Emitter,
    cancel: CancelWatch,
) -> CropsReport:
    report = CropsReport()
    roots = {r.name: r.path for r in settings.roots}
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    ids = list(dict.fromkeys(face_ids))
    # one file (and one video frame) after another, so each is decoded once
    rows = cur.execute(
        "SELECT fc.id, fc.file_id, fc.x1, fc.y1, fc.x2, fc.y2, fr.pts, f.root, f.rel_path, f.kind, f.present,"
        " f.analysis_state FROM faces fc JOIN files f ON f.id=fc.file_id JOIN frames fr ON fr.id=fc.frame_id"
        " WHERE fc.id IN (SELECT value FROM json_each(?)) ORDER BY fc.file_id, fr.idx, fc.id",
        (json.dumps(ids),),
    ).fetchall()
    report.skipped = len(ids) - len(rows)
    emit.phase("crops", "顔の切り抜き", len(ids))
    source = _Source()
    for n, row in enumerate(rows, 1 + report.skipped):
        cancel.check()  # between two faces: every crop written so far is whole
        base = roots.get(row["root"])
        path = os.path.join(base, row["rel_path"]) if base is not None else row["rel_path"]
        try:
            if base is None:
                raise _Failed(f"最上位フォルダ「{row['root']}」が設定にありません")
            if not row["present"]:
                raise _Failed("元のファイルがありません（走査で見つからなかったファイルです）")
            if row["analysis_state"] != "done":
                raise _Failed("解析のあとでファイルが変わったので、顔の位置がわかりません", retry=True)
            rgb = source.get(path, row["kind"], row["pts"])
            jpeg = cut(rgb, (row["x1"], row["y1"], row["x2"], row["y2"]), size)
            if jpeg is None:
                raise _Failed("顔の位置が画像の外にあります")
            _write(data_dir, row["id"], size, jpeg)
            report.made += 1
        except _Failed as e:
            report.failed += 1
            emit.item("warn", f"顔 {row['id']}: {e}", file_id=row["file_id"], path=path, retry=e.retry)
        emit.progress(
            "crops",
            n,
            len(ids),
            counts={"made": report.made, "skipped": report.skipped, "failed": report.failed},
            force=n == len(ids),
        )
    if ids and not rows:  # only unknown faces: the loop wrote no progress
        emit.progress("crops", len(ids), len(ids), counts=report.summary(), force=True)
    return report
