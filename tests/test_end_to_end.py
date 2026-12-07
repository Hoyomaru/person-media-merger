"""End to end on a local tmp tree: scan -> analyze -> dups -> frame-grab -> decide -> retreat -> re-scan -> undo.

Real module APIs throughout. Only the models (fake face/DINO, inline) and the TrueNAS snapshot check (fake, ok)
are replaced; files are moved with the real `move_no_replace`.
"""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from pmm.analysis.pipeline import Models, analyze
from pmm.analysis.store import FeatureStore
from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.dup.exact import find_exact
from pmm.dup.video import find_video_dups
from pmm.dup.visual import find_visual_images
from pmm.framegrab.fine import run_framegrab
from pmm.media.frames import decode_window
from pmm.move.executor import execute_batch
from pmm.move.planner import plan_retreat
from pmm.move.snapshot import SnapshotStatus
from pmm.move.undo import undo_batch
from pmm.scan.scanner import scan_roots
from tests.fixtures.make_media import make_image, make_video
from tests.test_pipeline import FakeFace

FPS = 30
DUP_DIR = "_重複退避"
GRAB_DIR = "_フレーム切り抜き退避"


class ContentDino:
    """Fake DINO: a unit vector derived from the frame's exact bytes, so every distinct frame gets its own vector
    (the pipeline test's mean-based fake collides for similar frames, which would blur the coarse search)."""

    def embed(self, batch):
        if not batch:
            return np.zeros((0, 384), np.float32)
        out = []
        for b in batch:
            seed = int.from_bytes(hashlib.sha1(np.ascontiguousarray(b).tobytes()).digest()[:8], "little")
            v = np.random.default_rng(seed).normal(size=384).astype(np.float32)
            out.append(v / np.linalg.norm(v))
        return np.stack(out)


class OkSnapshot:
    def check(self, now: datetime | None = None) -> SnapshotStatus:
        return SnapshotStatus(True, "auto-e2e", None, "ok")


def ffmpeg(*args) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)], check=True)


def snapshot_tree(*roots: Path) -> dict[str, bytes]:
    """Every file under the roots: absolute path -> content."""
    return {str(p): p.read_bytes() for r in roots for p in sorted(r.rglob("*")) if p.is_file()}


def build_tree(base: Path) -> dict[str, Path]:
    person, unsorted, genre = base / "person", base / "unsorted", base / "genre"
    for d in (person / "A", unsorted / "inbox", genre / "x"):
        d.mkdir(parents=True)

    make_image(person / "A" / "photo.jpg", (640, 480), seed=11)
    shutil.copy(person / "A" / "photo.jpg", unsorted / "inbox" / "photo_copy.jpg")  # byte-identical -> exact
    Image.open(person / "A" / "photo.jpg").resize((320, 240)).save(unsorted / "inbox" / "photo_small.jpg", quality=70)
    make_image(genre / "x" / "unrelated.jpg", (640, 480), seed=99)

    # 20 s of mandelbrot; the keep copy sits in the person root, its low-quality re-encode (+ subtitle) in unsorted.
    src = make_video(base / "src.mp4", 20, fps=FPS, size=(640, 360), pattern="mandelbrot", gop=30)
    shutil.copy(src, person / "A" / "clip.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 60, unsorted / "inbox" / "clip_crf35.mp4")
    (unsorted / "inbox" / "clip_crf35.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n", encoding="utf-8")
    make_video(genre / "x" / "other.mp4", 20, fps=FPS, size=(640, 360), pattern="testsrc2", gop=30)

    # Frame grab: frame at ~7.3 s, shrunk to 60 %, 5 % cropped off both sides, black bars, JPEG.
    _, frame = min(decode_window(str(src), 7.0, 7.6), key=lambda x: abs(x[0] - 7.3))
    small = cv2.resize(frame, (round(640 * 0.6), round(360 * 0.6)), interpolation=cv2.INTER_AREA)
    cut = round(small.shape[1] * 0.05)
    cropped = small[:, cut : small.shape[1] - cut]
    bar = np.zeros((40, cropped.shape[1], 3), np.uint8)
    buf = io.BytesIO()
    Image.fromarray(np.concatenate([bar, cropped, bar], axis=0)).save(buf, "JPEG", quality=40)
    (unsorted / "inbox" / "grab.jpg").write_bytes(buf.getvalue())

    # Not media: must never be touched.
    (person / "A" / "notes.pdf").write_bytes(b"%PDF-1.4 fake pdf\n")
    (unsorted / "inbox" / "data.bin").write_bytes(bytes(range(256)))
    (genre / "x" / "list.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (genre / "x" / "stray.txt").write_text("a text file with no media beside it\n", encoding="utf-8")
    return {"person": person, "unsorted": unsorted, "genre": genre}


def test_end_to_end_local_tree(tmp_path):
    roots = build_tree(tmp_path)
    base = default_settings([Root(n, str(p), n) for n, p in roots.items()])
    settings = dataclasses.replace(
        base,
        data_dir=tmp_path / "data",
        analysis=dataclasses.replace(
            base.analysis, decode_workers=0, io_threads=2, gpu_threads=1,
            frame_interval_s=1.0,  # test override: the 5 s default gives too few frames from 20 s clips
        ),
        dup=dataclasses.replace(base.dup, partial_min_frames=3),  # test override: the default is 10 frames
    )
    conn = open_db(settings.data_dir / "pmm.sqlite")
    all_roots = list(roots.values())
    before = snapshot_tree(*all_roots)
    not_media = {p: b for p, b in before.items() if Path(p).name in ("notes.pdf", "data.bin", "list.csv", "stray.txt")}
    assert len(not_media) == 4

    # ---- scan + analyze (fake models, decode inline) --------------------------------------------------------
    scan_roots(conn, settings)
    kinds = {r["rel_path"]: r["kind"] for r in conn.execute("SELECT rel_path, kind FROM files")}
    assert kinds["inbox\\clip_crf35.srt"] == "sidecar" and kinds["x\\stray.txt"] == "other"
    rep = analyze(conn, settings, Models(FakeFace(), ContentDino()))
    assert rep.errors == 0 and rep.done == 8  # 5 images + 3 videos
    assert not conn.execute("SELECT 1 FROM files WHERE analysis_state='error'").fetchone()
    stray = conn.execute("SELECT COUNT(*) FROM frames fr JOIN files f ON f.id=fr.file_id WHERE f.kind NOT IN ('image','video')")
    assert stray.fetchone()[0] == 0  # non-media files are never analyzed

    # ---- duplicates ------------------------------------------------------------------------------------------
    assert find_exact(conn, settings) == 1
    assert find_visual_images(conn, settings) == 1  # photo + copy + small (the copy is also in the exact group)
    assert find_video_dups(conn, settings) == 1  # clip + its re-encode

    # ---- frame grab -------------------------------------------------------------------------------------------
    # The coarse stage compares DINO vectors, and the fake DINO cannot make a crop/shrink/JPEG of a frame land next
    # to the original frame. So the grab image's stored vector is pointed at the stored vector of the clip's frame
    # nearest 7.3 s (the frame the grab was cut from): cosine 1.0, i.e. exactly what real DINO ranks first.
    clip_id = conn.execute("SELECT id FROM files WHERE rel_path=?", (str(Path('A') / 'clip.mp4'),)).fetchone()[0]
    grab_id = conn.execute("SELECT id FROM files WHERE rel_path=?", (str(Path('inbox') / 'grab.jpg'),)).fetchone()[0]
    target = conn.execute(
        "SELECT dino_shard, dino_row FROM frames WHERE file_id=? ORDER BY ABS(pts - 7.3) LIMIT 1", (clip_id,)
    ).fetchone()
    conn.execute("UPDATE frames SET dino_shard=?, dino_row=? WHERE file_id=?", (*target, grab_id))
    conn.commit()
    with FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384, read_only=True) as dino:
        fg_stats: dict = {}
        n_matched = run_framegrab(conn, settings, dino, fg_stats)
        assert n_matched == 1
    detail = json.loads(conn.execute(
        "SELECT m.detail FROM dup_members m JOIN dup_groups g ON g.id=m.group_id "
        "WHERE g.kind='framegrab' AND m.file_id=?", (grab_id,)).fetchone()[0])
    assert abs(detail["pts"] - 7.3) <= 1 / FPS  # the time shown in the review screen is the grab's real time
    assert fg_stats["matched"] == 1 and fg_stats["not_grab"] == 0 and fg_stats["errors"] == 0

    # ---- decide every group as suggested ---------------------------------------------------------------------
    # (partial groups are all 'undecided' and are not decided here)
    suggested = conn.execute(
        "SELECT g.id FROM dup_groups g WHERE g.status='open' AND g.kind IN ('exact','visual','video','framegrab') "
        "AND EXISTS (SELECT 1 FROM dup_members m WHERE m.group_id=g.id AND m.role='retreat')"
    ).fetchall()
    assert len(suggested) == 4
    conn.execute("UPDATE dup_groups SET status='decided' WHERE id IN ({})".format(",".join(str(r[0]) for r in suggested)))
    conn.commit()

    # ---- retreat ----------------------------------------------------------------------------------------------
    dup_groups = [r[0] for r in conn.execute("SELECT id FROM dup_groups WHERE kind!='framegrab' ORDER BY id")]
    grab_groups = [r[0] for r in conn.execute("SELECT id FROM dup_groups WHERE kind='framegrab'")]
    dup_batch = plan_retreat(conn, settings, dup_groups, "dup_retreat")
    grab_batch = plan_retreat(conn, settings, grab_groups, "framegrab_retreat")
    snap = OkSnapshot()
    rep1 = execute_batch(conn, settings, dup_batch, snap)
    rep2 = execute_batch(conn, settings, grab_batch, snap)
    assert (rep1.done, rep1.ambiguous) == (4, []) and (rep2.done, rep2.ambiguous) == (1, [])
    assert [r["state"] for r in conn.execute("SELECT state FROM batches ORDER BY id")] == ["done", "done"]

    person, unsorted, genre = roots["person"], roots["unsorted"], roots["genre"]
    inbox = unsorted / "inbox"
    retreated = {
        inbox / "photo_copy.jpg": unsorted / DUP_DIR / "inbox" / "photo_copy.jpg",
        inbox / "photo_small.jpg": unsorted / DUP_DIR / "inbox" / "photo_small.jpg",
        inbox / "clip_crf35.mp4": unsorted / DUP_DIR / "inbox" / "clip_crf35.mp4",
        inbox / "clip_crf35.srt": unsorted / DUP_DIR / "inbox" / "clip_crf35.srt",  # the sidecar travels with its video
        inbox / "grab.jpg": unsorted / GRAB_DIR / "inbox" / "grab.jpg",
    }
    for src, dst in retreated.items():
        assert not src.exists() and dst.is_file(), (src, dst)
        assert dst.read_bytes() == before[str(src)]  # moved, not altered
    # the kept originals and everything else stay where they were
    for keep in (person / "A" / "photo.jpg", person / "A" / "clip.mp4", genre / "x" / "unrelated.jpg",
                 genre / "x" / "other.mp4"):
        assert keep.read_bytes() == before[str(keep)]
    after_move = snapshot_tree(*all_roots)
    assert len(after_move) == len(before)  # nothing deleted, nothing created
    for p, content in not_media.items():  # never moved, never changed
        assert after_move[p] == content
    assert sorted(after_move.values()) == sorted(before.values())

    # ---- re-scan: the retreat folders are not scanned ----------------------------------------------------------
    scan_roots(conn, settings)
    assert conn.execute(
        "SELECT COUNT(*) FROM files WHERE rel_path LIKE ? OR rel_path LIKE ?", (f"%{DUP_DIR}%", f"%{GRAB_DIR}%")
    ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM files WHERE present=1").fetchone()[0] == len(before) - len(retreated)

    # ---- undo, newest batch first --------------------------------------------------------------------------------
    u2 = undo_batch(conn, settings, grab_batch)
    u1 = undo_batch(conn, settings, dup_batch)
    assert u2.undone == 1 and u1.undone == 4
    for rep in (u1, u2):
        assert rep.skipped == [] and rep.ambiguous == [] and rep.errors == []
    assert snapshot_tree(*all_roots) == before  # every file at its original path with identical content
    for r in all_roots:  # the folders the tool created are gone
        assert not (r / DUP_DIR).exists() and not (r / GRAB_DIR).exists()
    assert sorted(p.name for r in all_roots for p in r.rglob("*") if p.is_dir()) == sorted(
        ["A", "inbox", "x"]
    )
    assert [r["state"] for r in conn.execute("SELECT state FROM batches ORDER BY id")] == ["undone", "undone"]
    scan_roots(conn, settings)
    assert conn.execute("SELECT COUNT(*) FROM files WHERE present=1").fetchone()[0] == len(before)
    conn.close()
