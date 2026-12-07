from __future__ import annotations

import cv2
import imagehash
import numpy as np

from pmm.analysis import features
from pmm.analysis.features import face_quality, phash64


def hamming(a: int, b: int) -> int:
    """Bits that differ between two signed 64-bit hashes (as the database keeps them)."""
    return bin((a ^ b) & (2**64 - 1)).count("1")


def _scene(seed: int = 1, size=(240, 320)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 256, (6, 8, 3), dtype=np.uint8)
    return cv2.resize(small, (size[1], size[0]), interpolation=cv2.INTER_CUBIC)


def test_phash_robust_to_resize_and_jpeg():
    img = _scene()
    half = cv2.resize(img, (img.shape[1] // 2, img.shape[0] // 2), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", half[..., ::-1], [cv2.IMWRITE_JPEG_QUALITY, 40])
    assert ok
    degraded = cv2.imdecode(buf, cv2.IMREAD_COLOR)[..., ::-1]
    assert hamming(phash64(img), phash64(np.ascontiguousarray(degraded))) <= 8


def test_phash_distinguishes_different_images():
    assert hamming(phash64(_scene(1)), phash64(_scene(2))) > 8


def test_phash_ignores_letterbox():
    img = _scene()
    boxed = np.zeros((img.shape[0] + 80, img.shape[1], 3), np.uint8)
    boxed[40:-40] = img
    assert hamming(phash64(img), phash64(boxed)) <= 2


def test_phash_value_is_signed_int64_even_with_top_bit_set(monkeypatch):
    top_only = np.zeros((8, 8), bool)
    top_only[0, 0] = True  # most significant bit only
    monkeypatch.setattr(features.imagehash, "phash", lambda _i: imagehash.ImageHash(top_only))
    assert phash64(_scene()) == -(2**63)

    monkeypatch.setattr(features.imagehash, "phash", lambda _i: imagehash.ImageHash(np.ones((8, 8), bool)))
    assert phash64(_scene()) == -1
    assert hamming(-(2**63), -1) == 63


def test_hamming_on_signed_values():
    assert hamming(0, 0) == 0
    assert hamming(-1, 0) == 64
    assert hamming(-(2**63), 2**63 - 1) == 64


def test_face_quality_blur_lower_for_blurred():
    noise = np.random.default_rng(3).integers(0, 256, (50, 50, 3), dtype=np.uint8)
    img = cv2.resize(noise, (200, 200), interpolation=cv2.INTER_NEAREST)
    blurred = cv2.GaussianBlur(img, (0, 0), 6)
    bbox = (20, 30, 150, 170)
    px_s, blur_s = face_quality(img, bbox)
    px_b, blur_b = face_quality(blurred, bbox)
    assert px_s == px_b == 130.0
    assert blur_b < blur_s


def test_face_quality_clips_and_handles_empty_box():
    img = _scene(3, (100, 100))
    px, _ = face_quality(img, (-20, -20, 60, 80))
    assert px == 60.0
    assert face_quality(img, (200, 200, 300, 300)) == (0.0, 0.0)
    assert face_quality(img, (50, 50, 50, 90)) == (0.0, 0.0)
