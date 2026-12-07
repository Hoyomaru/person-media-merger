from __future__ import annotations

import os

from pmm.fs.fingerprint import full_hash, image_fp_from_bytes, video_fp

POINTS = (0.0, 0.25, 0.5, 0.75, 1.0)
CHUNK = 1024
SIZE = 1 << 20


def _make(tmp_path, data):
    p = os.path.join(tmp_path, "v.bin")
    with open(p, "wb") as f:
        f.write(data)
    return p


def _fp(path, size=SIZE, chunk=CHUNK):
    return video_fp(path, size, POINTS, chunk)


def test_video_fp_reads_five_points(tmp_path):
    base = bytes(SIZE)
    p = _make(tmp_path, base)
    ref = _fp(p)
    assert ref.startswith(f"{SIZE}:")
    offsets = [0, SIZE // 4, SIZE // 2, 3 * SIZE // 4, SIZE - 1]
    for off in offsets:
        mod = bytearray(base)
        mod[off] = 1
        assert _fp(_make(tmp_path, bytes(mod))) != ref, off
    for off in (CHUNK + 5, SIZE // 4 + CHUNK + 5, SIZE // 2 + 5000, SIZE - CHUNK - 5):
        mod = bytearray(base)
        mod[off] = 1
        assert _fp(_make(tmp_path, bytes(mod))) == ref, off


def test_video_fp_small_file(tmp_path):
    p = _make(tmp_path, b"abc")
    assert _fp(p, size=3) == _fp(p, size=3)
    assert _fp(p, size=3).startswith("3:")
    p0 = _make(tmp_path, b"")
    assert _fp(p0, size=0).startswith("0:")


def test_full_hash_and_image_fp_agree(tmp_path):
    data = os.urandom(10_000)
    p = _make(tmp_path, data)
    assert full_hash(p, bufsize=777) == image_fp_from_bytes(data)
    assert full_hash(p).startswith("b2:")
