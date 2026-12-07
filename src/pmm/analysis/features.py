"""Perceptual hash and face-crop quality measures."""
from __future__ import annotations

import cv2
import imagehash
import numpy as np
from PIL import Image

from pmm.media.frames import remove_letterbox

_MASK64 = (1 << 64) - 1


def phash64(rgb: np.ndarray) -> int:
    """64-bit DCT perceptual hash of the letterbox-free image, as a signed int64 (fits SQLite INTEGER)."""
    cropped, _ = remove_letterbox(rgb)
    bits = imagehash.phash(Image.fromarray(np.ascontiguousarray(cropped))).hash.flatten()
    value = 0
    for b in bits:  # row-major, first bit is the most significant
        value = (value << 1) | int(bool(b))
    return value - (1 << 64) if value >= 1 << 63 else value


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & _MASK64).count("1")


def face_quality(rgb: np.ndarray, bbox) -> tuple[float, float]:
    """(face_px, blur): shorter side of the (image-clipped) face box, and Laplacian variance of the
    face crop resized to 112x112 gray. (0.0, 0.0) when the clipped box is empty."""
    h, w = rgb.shape[:2]
    x1, y1, x2, y2 = (float(v) for v in bbox)
    x1, x2 = max(0.0, min(x1, w)), max(0.0, min(x2, w))
    y1, y2 = max(0.0, min(y1, h)), max(0.0, min(y2, h))
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh <= 0:
        return 0.0, 0.0
    ix1, iy1 = int(np.floor(x1)), int(np.floor(y1))
    ix2, iy2 = min(w, int(np.ceil(x2))), min(h, int(np.ceil(y2)))
    crop = np.ascontiguousarray(rgb[iy1:iy2, ix1:ix2])
    if crop.size == 0:
        return 0.0, 0.0
    gray = crop if crop.ndim == 2 else cv2.cvtColor(crop[..., :3], cv2.COLOR_RGB2GRAY)
    gray = cv2.resize(gray, (112, 112), interpolation=cv2.INTER_AREA)
    blur = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return float(min(bw, bh)), blur
