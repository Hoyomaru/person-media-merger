"""Synthetic test media: smooth images (PIL) and videos (ffmpeg lavfi). Used by tests and pmm check-env."""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
from PIL import Image


def make_image(path: Path, size: tuple[int, int] = (640, 480), seed: int = 0) -> Path:
    """Write a deterministic pseudo-random smooth image. Format follows the file suffix."""
    path = Path(path)
    w, h = size
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 256, size=(max(h // 40, 2), max(w // 40, 2), 3), dtype=np.uint8)
    img = Image.fromarray(small, "RGB").resize((w, h), Image.BICUBIC)
    img.save(path)
    return path


def make_video(
    path: Path,
    seconds: float,
    fps: int = 30,
    size: tuple[int, int] = (640, 360),
    codec: str = "libx264",
    gop: int = 60,
    pattern: str = "testsrc2",
) -> Path:
    """Generate a video with ffmpeg's lavfi source. Overwrites an existing file."""
    path = Path(path)
    w, h = size
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"{pattern}=size={w}x{h}:rate={fps}",
        "-t", str(seconds),
        "-c:v", codec, "-g", str(gop), "-pix_fmt", "yuv420p",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.strip()}")
    return path
