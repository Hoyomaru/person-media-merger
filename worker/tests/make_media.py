"""Made-up test media, carried over from the old pmm (tests/fixtures/make_media.py and pmm/media/synth.py).

make_image draws a smooth pseudo-random picture. make_video encodes each distinct clip (same seconds, size, codec,
pattern...) once with ffmpeg's lavfi source and hands every test a copy. The clips are kept on disk between runs and
shared by parallel test processes. A clip's file name is a hash of its arguments, of the ffmpeg version and of this
file, so a new ffmpeg or a change here makes new clips instead of reusing old ones.
Folder: %TEMP%\\pmm-test-clips (env PMM_TEST_CLIPS to move it; deleting it is always safe)."""

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import numpy as np
from PIL import Image

__all__ = ["make_image", "make_video", "turn"]

_STALE_DAYS = 30  # clips nobody asked for in this long are removed (e.g. made by an older ffmpeg)
_made: dict[tuple, Path] = {}
_lock = threading.Lock()
_salt: str | None = None


def make_image(path: Path, size: tuple[int, int] = (640, 480), seed: int = 0) -> Path:
    """Write a deterministic pseudo-random smooth image. The format follows the file suffix."""
    path = Path(path)
    w, h = size
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 256, size=(max(h // 40, 2), max(w // 40, 2), 3), dtype=np.uint8)
    Image.fromarray(small, "RGB").resize((w, h), Image.BICUBIC).save(path)
    return path


def _encode(path: Path, seconds: float, fps: int, size: tuple[int, int], codec: str, gop: int, pattern: str) -> None:
    w, h = size
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"{pattern}=size={w}x{h}:rate={fps}",
        "-t", str(seconds),
        "-c:v", codec, "-g", str(gop), "-pix_fmt", "yuv420p",
        str(path),
    ]  # fmt: skip
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()}")


def _dir() -> Path:
    d = Path(os.environ.get("PMM_TEST_CLIPS") or Path(tempfile.gettempdir()) / "pmm-test-clips")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prune(d: Path) -> None:
    """Remove clips unused for _STALE_DAYS and half-written files left by a killed run (older than an hour)."""
    now = time.time()
    for p in d.iterdir():
        try:
            age = now - p.stat().st_mtime
            if age > _STALE_DAYS * 86400 or (".part-" in p.name and age > 3600):
                p.unlink()
        except OSError:
            pass  # another process removed or is reading it


def _version_salt() -> str:
    """What else decides the bytes of a clip: the ffmpeg build and the generator's code."""
    global _salt
    if _salt is None:
        proc = subprocess.run(["ffmpeg", "-hide_banner", "-version"], capture_output=True, text=True)
        first = proc.stdout.splitlines()[0] if proc.stdout else ""
        _salt = first + "\n" + Path(__file__).read_text(encoding="utf-8")
        _prune(_dir())
    return _salt


def _clip(key: tuple, suffix: str, encode) -> Path:
    name = hashlib.sha256((repr(key) + "\n" + _version_salt()).encode("utf-8")).hexdigest()[:24] + suffix
    final = _dir() / name
    if final.exists():
        os.utime(final)  # still in use: keep it from being pruned
        return final
    # encode under a name of its own, then move it into place in one step, so nobody ever copies half a clip;
    # two processes may encode the same clip at once, and whichever moves it in second just uses the first one's
    part = final.with_name(f"{final.stem}.part-{uuid.uuid4().hex}{suffix}")
    try:
        encode(part)
        try:
            os.replace(part, final)
        except PermissionError:  # Windows: another process is copying the clip already moved in; theirs is the same
            if not final.exists():
                raise
    finally:
        part.unlink(missing_ok=True)
    return final


def turn(path: Path, degrees: int) -> Path:
    """The video at `path` as a phone writes one it was not held level for: the same frames, to be shown turned
    counterclockwise by `degrees`."""
    part = path.with_name("turned-" + path.name)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-display_rotation:v:0", str(degrees)]
    subprocess.run([*cmd, "-i", str(path), "-c", "copy", str(part)], check=True)
    os.replace(part, path)
    return path


def make_video(
    path,
    seconds: float,
    fps: int = 30,
    size: tuple[int, int] = (640, 360),
    codec: str = "libx264",
    gop: int = 60,
    pattern: str = "testsrc2",
) -> Path:
    """A video from ffmpeg's lavfi source at `path` (overwritten), copied from the clip made once."""
    path = Path(path)
    suffix = path.suffix.lower()
    key = (float(seconds), fps, tuple(size), codec, gop, pattern, suffix)
    with _lock:
        if key not in _made:
            _made[key] = _clip(key, suffix, lambda p: _encode(p, seconds, fps, size, codec, gop, pattern))
        src = _made[key]
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, path)
    return path
