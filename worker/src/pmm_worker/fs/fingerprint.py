"""Fingerprints. Files are only ever opened with "rb"."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence


def video_fp(path: str, size: int, points: Sequence[float], chunk: int) -> str:
    h = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as f:
        for p in points:
            f.seek(min(int(p * size), max(0, size - chunk)))
            h.update(f.read(chunk))
    return f"{size}:" + h.hexdigest()


def image_fp_from_bytes(data: bytes) -> str:
    return "b2:" + hashlib.blake2b(data, digest_size=32).hexdigest()


def full_hash(path: str, bufsize: int = 4 << 20) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while buf := f.read(bufsize):
            h.update(buf)
    return "b2:" + h.hexdigest()
