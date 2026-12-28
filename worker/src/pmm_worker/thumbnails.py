"""`thumbs`: thumbnails for files the analysis has not done yet (design doc 4.2), so the app can show them early.

Same look as the analysis' thumbnails (analysis/thumbs.py: an image at long side 256, a video as a 3x3 sheet), on the
CPU, without the models. Reads the media, writes only data_dir/thumbs/.

A thumbnail that is already there is never replaced, and a file whose analysis is done is skipped. The analysis'
own thumbnail of a video is the sheet that face crops are cut from (the old pmm's people/face_crop.py), so a sheet
made here from other frames must not take its place. The new file goes in with a rename that fails when the name is
taken (not os.replace), so an analysis finishing at the same moment still wins.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from pmm_worker.analysis.pipeline import IMAGE_FORMATS, is_transient
from pmm_worker.analysis.thumbs import GRID_CELLS, IMAGE_LONG_SIDE, image_thumb_jpeg, thumb_path, video_grid_jpeg
from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.media.frames import iter_keyframes, probe_video, sample_times
from pmm_worker.protocol import Emitter


@dataclass
class ThumbsReport:
    made: int = 0
    skipped: int = 0  # analysed, already has one, or no such image/video file
    failed: int = 0

    def summary(self) -> dict[str, Any]:
        """The `result` line of `thumbs`."""
        return {"made": self.made, "skipped": self.skipped, "failed": self.failed}


class _Unreadable(Exception):
    """The file could not be made into a thumbnail; the message says why (Japanese, for the `item` line)."""


def _image_jpeg(path: str) -> bytes:
    """A JPEG is decoded at 1/2, 1/4 or 1/8 of its size (the decoder can, for a fraction of the work and memory), but
    to no less than twice the thumbnail: what is seen is as sharp as the analysis' own thumbnail."""
    with open(path, "rb") as f:
        data = f.read()
    try:
        with Image.open(io.BytesIO(data), formats=IMAGE_FORMATS) as im:
            f = 2 * IMAGE_LONG_SIDE / max(im.size)
            im.draft("RGB", (round(im.width * f), round(im.height * f)))  # other formats: nothing happens
            rgb = np.asarray(ImageOps.exif_transpose(im).convert("RGB"))
        return image_thumb_jpeg(rgb)
    except Exception as e:  # decoded from memory: whatever fails is the content
        raise _Unreadable(f"画像を読めませんでした: {type(e).__name__}: {e}"[:200]) from e


def _video_jpeg(path: str, settings: Settings) -> bytes:
    """The 3x3 sheet from 9 of the times the analysis would sample (not all of them: only 9 are shown)."""
    info = probe_video(path)
    _, times = sample_times(info.duration, settings.analysis.frame_interval_s, settings.analysis.max_frames_per_video)
    picks = sorted({times[i] for i in np.round(np.linspace(0, len(times) - 1, GRID_CELLS)).astype(int)})
    frames = [rgb for _, rgb in iter_keyframes(path, picks)]
    if not frames:
        raise _Unreadable("動画のコマを取り出せませんでした")
    return video_grid_jpeg(frames)


def _place_new(tmp: Path, path: Path) -> None:
    """Give `tmp` the name `path`, or raise FileExistsError when a file has that name already."""
    if os.name == "nt":
        os.rename(tmp, path)  # never replaces an existing file on Windows
    else:
        os.link(tmp, path)


def write_new_thumb(data_dir: Path, file_id: int, jpeg: bytes) -> bool:
    """Write the thumbnail unless one is there; False when it was (nothing is written then)."""
    path = thumb_path(data_dir, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{file_id}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(jpeg)
        try:
            _place_new(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        tmp.unlink(missing_ok=True)


def make_thumbs(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    file_ids: list[int],
    emit: Emitter,
    cancel: CancelWatch,
) -> ThumbsReport:
    report = ThumbsReport()
    roots = {r.name: r.path for r in settings.roots}
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    rows = {
        r["id"]: r
        for r in cur.execute(
            "SELECT id, root, rel_path, kind, present, analysis_state FROM files"
            " WHERE id IN (SELECT value FROM json_each(?)) AND kind IN ('image','video')",
            (json.dumps(file_ids),),
        )
    }
    ids = list(dict.fromkeys(file_ids))  # in the order asked (the app asks for what is on screen first), once each
    emit.phase("thumbs", "サムネ", len(ids))
    for n, file_id in enumerate(ids, 1):
        cancel.check()  # between two files: every thumbnail written so far is whole
        _one(rows.get(file_id), roots, settings, data_dir, emit, report)
        emit.progress(
            "thumbs",
            n,
            len(ids),
            counts={"made": report.made, "skipped": report.skipped, "failed": report.failed},
            force=n == len(ids),
        )
    return report


def _one(
    row: sqlite3.Row | None,
    roots: dict[str, str],
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    report: ThumbsReport,
) -> None:
    if row is None or row["analysis_state"] == "done" or thumb_path(data_dir, row["id"]).is_file():
        report.skipped += 1
        return
    base = roots.get(row["root"])
    path = os.path.join(base, row["rel_path"]) if base is not None else row["rel_path"]
    message, retry = "", False
    try:
        if base is None:
            raise _Unreadable(f"最上位フォルダ「{row['root']}」が設定にありません")
        if not row["present"]:
            raise _Unreadable("元のファイルがありません（走査で見つからなかったファイルです）")
        jpeg = _image_jpeg(path) if row["kind"] == "image" else _video_jpeg(path, settings)
    except _Unreadable as e:
        message = str(e)
    except Exception as e:  # noqa: BLE001 - one file that cannot be read does not stop the others
        message, retry = f"読めませんでした: {type(e).__name__}: {e}"[:200], is_transient(e.__cause__ or e)
    if message:
        report.failed += 1
        emit.item("warn", message, file_id=row["id"], path=path, retry=retry)
    elif write_new_thumb(data_dir, row["id"], jpeg):
        report.made += 1
    else:
        report.skipped += 1  # the analysis wrote one meanwhile: that one stays
