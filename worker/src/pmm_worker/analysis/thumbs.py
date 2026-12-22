"""Thumbnails: one JPEG per file under data_dir/thumbs/<id // 1000>/<id>.jpg (tool data, safe to overwrite). And the
face crops a re-analysis makes stale (`drop_crops`)."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

import cv2
import numpy as np

IMAGE_LONG_SIDE = 256
GRID_COLS = 3
GRID_CELLS = 9
CELL_WIDTH = 160
JPEG_QUALITY = 80


def thumb_path(data_dir: Path, file_id: int) -> Path:
    return Path(data_dir) / "thumbs" / str(file_id // 1000) / f"{file_id}.jpg"


def _encode(rgb: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise ValueError("JPEG encoding failed")
    return buf.tobytes()


def _resize(rgb: np.ndarray, width: int, height: int) -> np.ndarray:
    return cv2.resize(rgb, (max(1, width), max(1, height)), interpolation=cv2.INTER_AREA)


def image_thumb_jpeg(rgb: np.ndarray) -> bytes:
    """Long side 256 px (never enlarged)."""
    h, w = rgb.shape[:2]
    scale = min(1.0, IMAGE_LONG_SIDE / max(h, w))
    return _encode(_resize(rgb, round(w * scale), round(h * scale)))


def video_grid_jpeg(frames: list[np.ndarray]) -> bytes:
    """3x3 contact sheet, cells 160 px wide. 9 frames are picked evenly from `frames`;
    with fewer than 9 frames the even pick repeats frames, so no cell stays empty."""
    if not frames:
        raise ValueError("no frames for a video thumbnail")
    h0, w0 = frames[0].shape[:2]
    cell_h = max(1, round(CELL_WIDTH * h0 / w0))
    picks = np.round(np.linspace(0, len(frames) - 1, GRID_CELLS)).astype(int)
    cells = [_resize(frames[i], CELL_WIDTH, cell_h) for i in picks]
    rows = [np.concatenate(cells[r * GRID_COLS : (r + 1) * GRID_COLS], axis=1) for r in range(GRID_CELLS // GRID_COLS)]
    return _encode(np.concatenate(rows, axis=0))


def write_thumb(data_dir: Path, file_id: int, jpeg: bytes) -> Path:
    path = thumb_path(data_dir, file_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(jpeg)
    os.replace(tmp, path)
    return path


def drop_crops(data_dir: Path, face_ids: Iterable[int]) -> None:
    """Delete the crops of these faces, of every size (crops.crop_path; tool data, `crops` makes them again). SQLite
    gives the id of a deleted face to a new one: a crop left behind would show another face under it."""
    by_dir: dict[int, set[str]] = {}
    for i in face_ids:
        by_dir.setdefault(i // 1000, set()).add(str(i))
    for d, ids in by_dir.items():
        try:
            names = os.listdir(Path(data_dir) / "crops" / str(d))
        except FileNotFoundError:
            continue  # no crop was ever made there
        for name in names:
            if name.partition("_")[0] in ids:
                (Path(data_dir) / "crops" / str(d) / name).unlink(missing_ok=True)
