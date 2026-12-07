"""A face as a square JPEG. face_jpeg cuts it from the local thumbnail the analysis made (data_dir\\thumbs) and never
reads the media: the review app's people screens, and the lookup window at first. crop_original cuts it from the
original file itself, sharper: the lookup window, off its own thread (the owner's decision of 2026-11-23, which
replaces 「顔を出すために NAS を読まない」 of spec 2026-11-23-lookup-move 5.1 for that window only)."""
from __future__ import annotations

import ntpath
import sqlite3
from dataclasses import dataclass

import cv2
import numpy as np

from pmm.analysis.thumbs import CELL_WIDTH, GRID_CELLS, GRID_COLS, thumb_path

FACE_PX = 112


def _grey(size: int = FACE_PX) -> bytes:
    return cv2.imencode(".jpg", np.full((size, size, 3), 70, np.uint8))[1].tobytes()


def _cell(conn: sqlite3.Connection, face: sqlite3.Row) -> tuple[int, int] | None:
    """For a video face: the (column, row) of its frame in the 3x3 contact sheet, if that frame is in it."""
    n = conn.execute("SELECT COUNT(*) FROM frames WHERE file_id=?", (face["file_id"],)).fetchone()[0]
    idx = conn.execute("SELECT idx FROM frames WHERE id=?", (face["frame_id"],)).fetchone()[0]
    picks = np.round(np.linspace(0, max(n - 1, 0), GRID_CELLS)).astype(int).tolist()
    if idx not in picks:
        return None
    i = picks.index(idx)
    return i % GRID_COLS, i // GRID_COLS


def face_jpeg(conn: sqlite3.Connection, data_dir, face_id: int, size: int = FACE_PX) -> bytes | None:
    """The face as a `size` x `size` JPEG; None when there is no such face, a grey square when its thumbnail is
    missing or the face is not in it. Works on a connection with or without a row factory."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    face = cur.execute(
        "SELECT fc.*, f.kind, f.width, f.height FROM faces fc JOIN files f ON f.id=fc.file_id WHERE fc.id=?",
        (face_id,)).fetchone()
    if face is None:
        return None
    path = thumb_path(data_dir, face["file_id"])  # built from the int id only
    if not path.is_file() or not face["width"]:
        return _grey(size)
    img = cv2.imdecode(np.fromfile(str(path), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return _grey(size)
    if face["kind"] == "video":
        cell = _cell(conn, face)
        if cell is None:
            return _grey(size)
        scale = CELL_WIDTH / face["width"]
        ox, oy = cell[0] * CELL_WIDTH, cell[1] * round(CELL_WIDTH * face["height"] / face["width"])
    else:
        scale, ox, oy = img.shape[1] / face["width"], 0, 0
    x1, y1, x2, y2 = (face[k] * scale for k in ("x1", "y1", "x2", "y2"))
    return _cut(img, ox + x1, oy + y1, ox + x2, oy + y2, size) or _grey(size)


def shown_face(conn: sqlite3.Connection, store, face_id: int, alike: float = 0.6) -> int | None:
    """A face face_jpeg can show for this one: itself when it is on the thumbnail (an image, or a video frame on the
    contact sheet), else the face of the same video on the sheet most alike it (at least `alike`), else None. Reads
    only the database and the feature store, never the media (by-person page, 2026-11-29)."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    face = cur.execute("SELECT fc.id, fc.file_id, fc.frame_id, fc.emb_shard, fc.emb_row, f.kind FROM faces fc"
                       " JOIN files f ON f.id=fc.file_id WHERE fc.id=?", (face_id,)).fetchone()
    if face is None:
        return None
    if face["kind"] != "video" or _cell(conn, face) is not None:
        return face_id
    if store is None or face["emb_shard"] is None:
        return None
    n = conn.execute("SELECT COUNT(*) FROM frames WHERE file_id=?", (face["file_id"],)).fetchone()[0]
    picks = sorted(set(np.round(np.linspace(0, max(n - 1, 0), GRID_CELLS)).astype(int).tolist()))
    marks = ",".join("?" * len(picks))
    others = conn.execute(
        f"SELECT fc.id, fc.emb_shard, fc.emb_row FROM faces fc JOIN frames fr ON fr.id=fc.frame_id"
        f" WHERE fc.file_id=? AND fr.idx IN ({marks}) AND fc.emb_shard IS NOT NULL ORDER BY fc.id",
        (face["file_id"], *picks)).fetchall()
    if not others:
        return None
    vecs, found = store.gather([(face["emb_shard"], face["emb_row"])] + [(s, r) for _, s, r in others])
    if not found[0]:
        return None
    vecs = vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)
    sims = np.where(found[1:], vecs[1:] @ vecs[0], -1.0)
    best = int(np.argmax(sims))
    return int(others[best][0]) if sims[best] >= alike else None


def _cut(img: np.ndarray, x1: float, y1: float, x2: float, y2: float, size: int) -> bytes | None:
    """The box with a margin round it (the same framing everywhere), as a size x size JPEG; None when it is outside."""
    cx, cy, half = (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1) * 0.65
    l, t = int(max(0, cx - half)), int(max(0, cy - half))
    r, b = int(min(img.shape[1], cx + half)), int(min(img.shape[0], cy + half))
    if r - l < 2 or b - t < 2:
        return None
    crop = img[t:b, l:r]
    shrink = crop.shape[0] > size or crop.shape[1] > size
    crop = cv2.resize(crop, (size, size), interpolation=cv2.INTER_AREA if shrink else cv2.INTER_CUBIC)
    return cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()


@dataclass(frozen=True)
class FaceSource:
    """Where a face is in its original file: what crop_original needs, read from the database beforehand so the
    crop itself (slow, on the NAS) can run on any thread without a database connection."""
    path: str
    kind: str  # "image" | "video"
    box: tuple[float, float, float, float]  # in the picture as the analysis saw it (EXIF orientation applied)
    pts: float | None  # a video face: the time of its frame


def face_source(conn: sqlite3.Connection, settings, face_id: int) -> FaceSource | None:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    row = cur.execute(
        "SELECT fc.x1, fc.y1, fc.x2, fc.y2, f.root, f.rel_path, f.kind, fr.pts FROM faces fc"
        " JOIN files f ON f.id=fc.file_id JOIN frames fr ON fr.id=fc.frame_id WHERE fc.id=?", (face_id,)).fetchone()
    if row is None or row["kind"] not in ("image", "video"):
        return None
    root = next((r for r in settings.roots if r.name == row["root"]), None)
    if root is None:
        return None
    return FaceSource(ntpath.normpath(ntpath.join(root.path, row["rel_path"])), row["kind"],
                      (row["x1"], row["y1"], row["x2"], row["y2"]), row["pts"])


def _image(path: str) -> np.ndarray:
    import pillow_heif
    from PIL import Image, ImageOps

    pillow_heif.register_heif_opener()
    with Image.open(path) as im:  # decoded as the analysis decoded it (pmm.analysis.pipeline.decode_image)
        rgb = np.asarray(ImageOps.exif_transpose(im).convert("RGB"))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def _video_frame(path: str, pts: float) -> np.ndarray | None:
    from pmm.media.frames import iter_keyframes

    for got, rgb in iter_keyframes(path, [pts]):
        if abs(got - pts) < 0.05:  # the very frame the analysis took, never a neighbour
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    return None


def crop_original(src: FaceSource, size: int = FACE_PX) -> bytes | None:
    """The face cut from the original file; None when it cannot be read or the face is not where it was (the
    caller keeps the thumbnail crop then). Reads the file; never writes."""
    try:
        if src.kind == "video":
            img = None if src.pts is None else _video_frame(src.path, src.pts)
        else:
            img = _image(src.path)
    except Exception:  # noqa: BLE001 - unreadable, gone, offline: the thumbnail crop stays
        return None
    if img is None:
        return None
    return _cut(img, *src.box, size)
