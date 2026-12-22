"""Face-crop quality measures."""

from __future__ import annotations

import cv2
import numpy as np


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
