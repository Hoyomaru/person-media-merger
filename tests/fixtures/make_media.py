"""Test media generators; the implementation lives in pmm.media.synth (shared with check-env).

make_video here encodes each distinct clip (same seconds, size, codec, pattern...) once and hands every test a
copy: the suite asks for the same few clips dozens of times. The clips are kept on disk between runs and shared
by the parallel workers of one run (scripts\\check.ps1 runs 8): without that every worker encoded every clip it
needed itself, about 70 CPU-seconds a run. A clip's file name is a hash of its arguments, of the ffmpeg version and
of pmm/media/synth.py, so a new ffmpeg or a change to the generator makes new clips instead of reusing old ones.
Folder: %TEMP%\\pmm-test-clips (env PMM_TEST_CLIPS to move it; deleting it is always safe)."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pmm.media.synth as _synth
from pmm.media.synth import make_image
from pmm.media.synth import make_video as _encode

__all__ = ["ffmpeg", "make_image", "make_video"]

_STALE_DAYS = 30  # clips nobody asked for in this long are removed (e.g. made by an older ffmpeg)
_made: dict[tuple, Path] = {}
_lock = threading.Lock()
_salt: str | None = None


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
            pass  # another worker removed or is reading it


def _version_salt() -> str:
    """What else decides the bytes of a clip: the ffmpeg build and the generator's code."""
    global _salt
    if _salt is None:
        proc = subprocess.run(["ffmpeg", "-hide_banner", "-version"], capture_output=True, text=True)
        first = proc.stdout.splitlines()[0] if proc.stdout else ""
        _salt = first + "\n" + Path(_synth.__file__).read_text(encoding="utf-8")
        _prune(_dir())
    return _salt


def _clip(key: tuple, suffix: str, encode) -> Path:
    name = hashlib.sha256((repr(key) + "\n" + _version_salt()).encode("utf-8")).hexdigest()[:24] + suffix
    final = _dir() / name
    if final.exists():
        os.utime(final)  # still in use: keep it from being pruned
        return final
    # encode under a name of its own, then move it into place in one step, so no worker ever copies half a clip;
    # two workers may encode the same clip at once, and whichever moves it in second just uses the first one's
    part = final.with_name(f"{final.stem}.part-{uuid.uuid4().hex}{suffix}")
    try:
        encode(part)
        try:
            os.replace(part, final)
        except PermissionError:  # Windows: another worker is copying the clip already moved in; theirs is the same
            if not final.exists():
                raise
    finally:
        part.unlink(missing_ok=True)
    return final


def make_video(path, seconds: float, fps: int = 30, size: tuple[int, int] = (640, 360), codec: str = "libx264",
               gop: int = 60, pattern: str = "testsrc2") -> Path:
    """As pmm.media.synth.make_video (overwrites `path`), from a copy of the clip made once."""
    path = Path(path)
    suffix = path.suffix.lower()
    key = (float(seconds), fps, tuple(size), codec, gop, pattern, suffix)
    with _lock:
        if key not in _made:
            _made[key] = _clip(key, suffix, lambda p: _encode(p, seconds, fps=fps, size=size, codec=codec, gop=gop,
                                                              pattern=pattern))
        src = _made[key]
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, path)
    return path


def _arg_key(a) -> str:
    """An ffmpeg argument as part of a clip's key: an input file by its bytes (its folder differs per test)."""
    if isinstance(a, os.PathLike):
        return "file:" + hashlib.sha256(Path(a).read_bytes()).hexdigest()
    return str(a)


def ffmpeg(*args) -> Path:
    """`ffmpeg -y <args>`, the output path last, from a kept copy when the same command on the same input bytes
    ran before (input files must be given as Path objects). Like make_video: made once, shared by the workers."""
    *opts, out = args
    out = Path(out)
    suffix = out.suffix.lower()
    key = ("ffmpeg", tuple(_arg_key(a) for a in opts), suffix)

    def encode(p: Path) -> None:
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, opts), str(p)], check=True)

    with _lock:
        if key not in _made:
            _made[key] = _clip(key, suffix, encode)
        src = _made[key]
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, out)
    return out
