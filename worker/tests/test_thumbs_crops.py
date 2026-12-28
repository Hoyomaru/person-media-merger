"""thumbs and crops (design doc 4.2): made-up pictures and clips under tmp_path, the fake models of test_pipeline for
the analysis that crops need."""

import os
import sqlite3
from pathlib import Path

import cv2
import numpy as np
import pytest
from conftest import run_worker
from make_media import make_image, make_video
from PIL import Image, ImageOps
from pmm_worker import config, crops, db, scan, thumbnails
from pmm_worker.analysis import pipeline
from pmm_worker.analysis.thumbs import thumb_path
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled
from pmm_worker.media.frames import iter_keyframes
from test_pipeline import fakes


class Env:
    def __init__(self, root: Path, data_dir: Path, out):
        self.root, self.data_dir, self.out = root, data_dir, out
        self.settings = config.load(
            {
                "roots": [{"name": "R", "path": str(root), "kind": "unsorted"}],
                "analysis": {"decode_workers": 0, "io_threads": 2, "gpu_threads": 1},
            }
        )
        self.conn = db.open_db(data_dir)
        self.conn.row_factory = sqlite3.Row

    def scan(self) -> None:
        scan.scan_roots(self.conn, self.settings, self.out.emit, CancelWatch())

    def analyze(self) -> None:
        pipeline.analyze(self.conn, self.settings, self.data_dir, fakes(), self.out.emit, CancelWatch())

    def fid(self, rel: str) -> int:
        return self.conn.execute("SELECT id FROM files WHERE rel_path=?", (rel,)).fetchone()[0]

    def faces(self, rel: str) -> list[int]:
        return [r[0] for r in self.conn.execute("SELECT id FROM faces WHERE file_id=? ORDER BY id", (self.fid(rel),))]

    def thumbs(self, ids: list[int], cancel: CancelWatch | None = None) -> thumbnails.ThumbsReport:
        return thumbnails.make_thumbs(
            self.conn, self.settings, self.data_dir, ids, self.out.emit, cancel or CancelWatch()
        )

    def crops(self, ids: list[int], size: int = 160, cancel: CancelWatch | None = None) -> crops.CropsReport:
        return crops.make_crops(
            self.conn, self.settings, self.data_dir, ids, size, self.out.emit, cancel or CancelWatch()
        )


@pytest.fixture
def env(tmp_path, data_dir, out):
    root = tmp_path / "root"
    root.mkdir()
    e = Env(root, data_dir, out)
    yield e
    e.conn.close()


def jpeg_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as im:
        return im.size


def last_progress(out, phase: str) -> dict:
    return [x for x in out.lines if x["t"] == "progress" and x["phase"] == phase][-1]


# ---------------------------------------------------------------- thumbs


def test_thumbs_for_files_not_analysed_look_like_the_analysis_ones(env):
    make_image(env.root / "a.jpg", (640, 480), seed=1)
    make_image(env.root / "tall.png", (300, 900), seed=2)
    make_video(env.root / "c.mp4", seconds=10, fps=15, size=(640, 360), gop=30)
    env.scan()
    ids = [env.fid("a.jpg"), env.fid("tall.png"), env.fid("c.mp4")]
    rep = env.thumbs(ids)
    assert rep.summary() == {"made": 3, "skipped": 0, "failed": 0}
    assert jpeg_size(thumb_path(env.data_dir, ids[0])) == (256, 192)
    assert jpeg_size(thumb_path(env.data_dir, ids[1])) == (85, 256)
    assert jpeg_size(thumb_path(env.data_dir, ids[2])) == (480, 270)  # 3x3 cells of 160 x 90
    assert not list(thumb_path(env.data_dir, ids[0]).parent.glob("*.tmp"))
    assert last_progress(env.out, "thumbs")["counts"] == {"made": 3, "skipped": 0, "failed": 0}
    # nothing in the DB changed: the files are still waiting for the analysis
    states = {r[0] for r in env.conn.execute("SELECT analysis_state FROM files")}
    assert states == {"pending"}


@pytest.mark.parametrize("orientation", [1, 6])
def test_a_large_jpeg_is_decoded_small_and_looks_the_same(tmp_path, monkeypatch, orientation):
    path = make_image(tmp_path / "a.jpg", (2400, 1600), seed=3)
    exif = Image.Exif()
    exif[0x0112] = orientation
    with Image.open(path) as im:
        im.save(path, exif=exif, quality=92)
    decoded = []
    small = thumbnails.image_thumb_jpeg
    monkeypatch.setattr(thumbnails, "image_thumb_jpeg", lambda rgb: (decoded.append(rgb.shape), small(rgb))[1])
    got = cv2.imdecode(np.frombuffer(thumbnails._image_jpeg(str(path)), np.uint8), cv2.IMREAD_COLOR)
    assert decoded == [(400, 600, 3) if orientation == 1 else (600, 400, 3)]
    out = pipeline.decode_image(pipeline.DecodeJob("image", str(path), path.read_bytes(), 0.0, 0))
    want = cv2.imdecode(np.frombuffer(small(out.frames[0].rgb), np.uint8), cv2.IMREAD_COLOR)
    assert got.shape == want.shape
    assert np.abs(got.astype(int) - want).mean() < 5


def test_thumbs_never_replace_one_that_is_there_nor_the_analysis_one(env):
    make_image(env.root / "done.jpg", (640, 480), seed=1)
    env.scan()
    env.analyze()
    make_image(env.root / "kept.jpg", (640, 480), seed=2)
    env.scan()
    done, kept = env.fid("done.jpg"), env.fid("kept.jpg")
    thumb_path(env.data_dir, done).unlink()  # even when its thumbnail is gone, an analysed file is not touched
    marker = thumb_path(env.data_dir, kept)
    marker.write_bytes(b"made before")
    rep = env.thumbs([done, kept])
    assert rep.summary() == {"made": 0, "skipped": 2, "failed": 0}
    assert not thumb_path(env.data_dir, done).exists()
    assert marker.read_bytes() == b"made before"


def test_a_thumbnail_written_meanwhile_wins(tmp_path):
    first = thumbnails.write_new_thumb(tmp_path, 7, b"first")
    second = thumbnails.write_new_thumb(tmp_path, 7, b"second")
    assert (first, second) == (True, False)
    assert thumb_path(tmp_path, 7).read_bytes() == b"first"
    assert [p.name for p in thumb_path(tmp_path, 7).parent.iterdir()] == ["7.jpg"]


def test_thumbs_count_what_cannot_be_made(env):
    make_image(env.root / "gone.jpg", (320, 240), seed=1)
    make_image(env.root / "lost.jpg", (320, 240), seed=2)
    (env.root / "bad.jpg").write_bytes(b"not an image")
    (env.root / "bad.mp4").write_bytes(b"not a video")
    (env.root / "note.txt").write_text("x")
    env.scan()
    gone, lost = env.fid("gone.jpg"), env.fid("lost.jpg")
    os.remove(env.root / "gone.jpg")
    env.scan()  # present=0
    os.remove(env.root / "lost.jpg")  # still present=1 in the DB
    asked = [gone, lost, env.fid("bad.jpg"), env.fid("bad.mp4"), env.fid("note.txt"), 999_999]
    rep = env.thumbs(asked)
    assert rep.summary() == {"made": 0, "skipped": 2, "failed": 4}
    items = env.out.items("warn")
    assert [x["file_id"] for x in items] == asked[:4]
    assert "元のファイルがありません" in items[0]["message"]
    assert items[1]["retry"] and items[1]["path"].endswith("lost.jpg")  # a read failure: worth trying again
    assert not items[2]["retry"]
    assert not list(env.data_dir.rglob("*.jpg"))


def test_thumbs_stop_between_files_when_cancelled(env):
    for i in range(3):
        make_image(env.root / f"i{i}.jpg", (320, 240), seed=i)
    env.scan()
    ids = [env.fid(f"i{i}.jpg") for i in range(3)]
    cancel = CancelWatch()
    calls = []
    real = thumbnails._one

    def one(*args):
        real(*args)
        calls.append(1)
        if len(calls) == 1:
            cancel.cancel()

    thumbnails._one = one
    try:
        with pytest.raises(Cancelled):
            env.thumbs(ids, cancel)
    finally:
        thumbnails._one = real
    assert thumb_path(env.data_dir, ids[0]).is_file()
    assert not thumb_path(env.data_dir, ids[1]).exists()


# ---------------------------------------------------------------- crops


def expected_cut(path: Path, box, size: int) -> np.ndarray:
    with Image.open(path) as im:
        rgb = np.asarray(ImageOps.exif_transpose(im).convert("RGB"))
    return cv2.imdecode(np.frombuffer(crops.cut(rgb, box, size), np.uint8), cv2.IMREAD_COLOR)


def test_crops_of_an_image_and_a_video_from_the_original(env):
    make_image(env.root / "a.jpg", (800, 600), seed=1)
    make_video(env.root / "c.mp4", seconds=10, fps=15, size=(640, 360), gop=30)
    env.scan()
    env.analyze()
    image_face, *video_faces = env.faces("a.jpg") + env.faces("c.mp4")
    assert len(video_faces) == 2
    rep = env.crops([image_face, *video_faces])
    assert rep.summary() == {"made": 3, "skipped": 0, "failed": 0}
    path = env.data_dir / "crops" / str(image_face // 1000) / f"{image_face}_160.jpg"
    assert path == crops.crop_path(env.data_dir, image_face, 160)
    got = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
    assert got.shape == (160, 160, 3)
    # the box is the central half of the 800 x 600 picture, in original pixels
    want = expected_cut(env.root / "a.jpg", (200.0, 150.0, 600.0, 450.0), 160)
    assert np.abs(got.astype(int) - want.astype(int)).mean() < 3
    for face in video_faces:
        assert jpeg_size(crops.crop_path(env.data_dir, face, 160)) == (160, 160)
    assert env.crops([image_face], size=96).made == 1
    assert jpeg_size(crops.crop_path(env.data_dir, image_face, 96)) == (96, 96)
    assert not list(path.parent.glob("*.tmp"))


def test_crops_count_a_missing_file_as_failed(env):
    make_image(env.root / "gone.jpg", (640, 480), seed=1)
    make_image(env.root / "lost.jpg", (640, 480), seed=2)
    make_image(env.root / "changed.jpg", (640, 480), seed=3)
    env.scan()
    env.analyze()
    gone, lost, changed = env.faces("gone.jpg")[0], env.faces("lost.jpg")[0], env.faces("changed.jpg")[0]
    os.remove(env.root / "gone.jpg")
    make_image(env.root / "changed.jpg", (700, 500), seed=4)
    env.scan()  # gone.jpg: present=0; changed.jpg: pending again, its old faces kept until it is analysed
    os.remove(env.root / "lost.jpg")  # still present=1 in the DB
    rep = env.crops([gone, lost, changed, 999_999])
    assert rep.summary() == {"made": 0, "skipped": 1, "failed": 3}
    items = {x["file_id"]: x for x in env.out.items("warn")}
    assert "元のファイルがありません" in items[env.fid("gone.jpg")]["message"]
    assert "元のファイルがありません" in items[env.fid("lost.jpg")]["message"]
    assert items[env.fid("changed.jpg")]["retry"]
    assert f"顔 {lost}" in items[env.fid("lost.jpg")]["message"]
    assert not list((env.data_dir / "crops").rglob("*.jpg"))
    assert last_progress(env.out, "crops")["done"] == 4


def test_crops_decode_a_file_once_for_all_its_faces(env, monkeypatch):
    make_image(env.root / "a.jpg", (800, 600), seed=1)
    env.scan()
    env.analyze()
    (face,) = env.faces("a.jpg")
    frame = env.conn.execute("SELECT frame_id, file_id FROM faces WHERE id=?", (face,)).fetchone()
    env.conn.execute(  # a second face on the same picture
        "INSERT INTO faces (file_id, frame_id, x1, y1, x2, y2) VALUES (?,?,10,10,110,110)", (frame[1], frame[0])
    )
    second = env.faces("a.jpg")[1]
    opened = []
    real = crops._image
    monkeypatch.setattr(crops, "_image", lambda p: opened.append(p) or real(p))
    assert env.crops([second, face]).made == 2
    assert len(opened) == 1


@pytest.mark.parametrize("suffix", [".mp4", ".mkv", ".ts"])
def test_crops_find_every_frame_the_analysis_took(tmp_path, suffix):
    # issue #66: a pts turned back into ticks truncated one tick early, and the seek found the keyframe before
    # (mp4, mkv); MPEG-TS seeks land on an earlier keyframe whatever the target
    path = str(make_video(tmp_path / f"c{suffix}", seconds=10, fps=30, size=(320, 180), gop=7))
    taken = list(iter_keyframes(path, [i * 0.1 for i in range(100)]))
    assert len(taken) > 30
    for pts, rgb in taken:
        assert np.array_equal(crops._video_frame(path, pts), rgb), pts


def test_cut_outside_the_picture_is_none():
    rgb = np.zeros((100, 100, 3), np.uint8)
    assert crops.cut(rgb, (500.0, 500.0, 600.0, 600.0), 64) is None
    assert crops.cut(rgb, (10.0, 10.0, 50.0, 50.0), 64) is not None


# ---------------------------------------------------------------- the commands


def test_thumbs_and_crops_commands(protocol, tmp_path, data_dir):
    root = tmp_path / "root"
    root.mkdir()
    make_image(root / "a.jpg", (640, 480), seed=1)
    (data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = 'R'\npath = '{root.as_posix()}'\nkind = 'unsorted'\n", encoding="utf-8"
    )
    code, _, err = run_worker(protocol, "scan", "--data-dir", data_dir)
    assert code == 0, err
    code, lines, err = run_worker(protocol, "thumbs", "--data-dir", data_dir, "--file-ids", "[1, 2]")
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    assert {k: result[k] for k in ("made", "skipped", "failed")} == {"made": 1, "skipped": 1, "failed": 0}
    assert thumb_path(data_dir, 1).is_file()

    code, lines, err = run_worker(protocol, "crops", "--data-dir", data_dir, "--face-ids", "[5]", "--size", "64")
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    assert {k: result[k] for k in ("made", "skipped", "failed")} == {"made": 0, "skipped": 1, "failed": 0}

    for args in (
        ("thumbs", "--file-ids", "[0]"),
        ("thumbs", "--file-ids", "1"),
        ("thumbs",),
        ("crops", "--face-ids", "[1]", "--size", "2000"),
        ("crops", "--face-ids", "[1]", "--size", "0"),
    ):
        code, lines, _ = run_worker(protocol, args[0], "--data-dir", data_dir, *args[1:])
        assert code == 4, args
        assert lines[-1]["t"] == "bye"
