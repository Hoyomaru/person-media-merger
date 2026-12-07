"""Test media generators; the implementation lives in pmm.media.synth (shared with check-env).

make_video here encodes each distinct clip (same seconds, size, codec, pattern...) once per test run and hands
every later test a copy: ffmpeg's lavfi sources give the same bytes for the same arguments, and the suite asks
for the same few clips dozens of times."""
from __future__ import annotations

import atexit
import shutil
import tempfile
import threading
from pathlib import Path

from pmm.media.synth import make_image
from pmm.media.synth import make_video as _encode

__all__ = ["make_image", "make_video"]

_cache_dir: Path | None = None
_made: dict[tuple, Path] = {}
_lock = threading.Lock()


def _dir() -> Path:
    global _cache_dir
    if _cache_dir is None:
        _cache_dir = Path(tempfile.mkdtemp(prefix="pmm-test-clips-"))
        atexit.register(shutil.rmtree, _cache_dir, True)
    return _cache_dir


def make_video(path, seconds: float, fps: int = 30, size: tuple[int, int] = (640, 360), codec: str = "libx264",
               gop: int = 60, pattern: str = "testsrc2") -> Path:
    """As pmm.media.synth.make_video (overwrites `path`), from a copy of the clip made once."""
    path = Path(path)
    key = (float(seconds), fps, tuple(size), codec, gop, pattern, path.suffix.lower())
    with _lock:
        if key not in _made:
            _made[key] = _encode(_dir() / f"{len(_made)}{path.suffix}", seconds, fps=fps, size=size, codec=codec,
                                 gop=gop, pattern=pattern)
        src = _made[key]
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, path)
    return path
