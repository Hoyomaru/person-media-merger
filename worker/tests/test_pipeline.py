"""analyze (design doc 4.3): the old pmm's tests/test_pipeline.py, carried over, with the JSON Lines progress and
cancelling. Fake models and made-up pictures and clips under tmp_path; the one test with the real models (gpu) reads
them from PMM_MODELS_DIR (a copy the owner made)."""

import dataclasses
import errno
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import av
import cv2
import numpy as np
import pytest
from conftest import Lines, run_worker
from make_media import make_image, make_video, turn
from PIL import Image
from pmm_worker import config, db, probe, scan
from pmm_worker.analysis import pipeline, turned
from pmm_worker.analysis.models import RawFace
from pmm_worker.analysis.pipeline import Models, is_transient
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.analysis.thumbs import thumb_path
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import FACE_VEC_DIMS, FRAME_VEC_DIMS, KIND_DIMS
from pmm_worker.crops import crop_path
from pmm_worker.errors import Cancelled, CannotWrite, disk_full
from pmm_worker.media import frames


def _unit(seed: int, n: int, dim: int) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=(n, dim)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


class FakeFace:
    """A face (box = central half of the frame) on frames at least 400 px wide, none on narrower ones."""

    def detect(self, rgb):
        h, w = rgb.shape[:2]
        if w < 400:
            return []
        kps = np.zeros((5, 2), np.float32)
        return [RawFace((w * 0.25, h * 0.25, w * 0.75, h * 0.75), 0.9, (1.0, 2.0, 3.0), kps)]


class FakeScene:
    def embed(self, batch):
        return np.concatenate([_unit(int(b.mean()), 1, 768) for b in batch])


class FakeKprpe:
    def embed(self, faces):
        return np.concatenate(
            [np.zeros((0, 512), np.float32), *(_unit(1000 + int(rgb.mean()), 1, 512) for rgb, _ in faces)]
        )


def fakes(face: Any = None, siglip2: Any = None) -> Models:
    return Models(face or FakeFace(), FakeKprpe(), siglip2 or FakeScene(), FakeScene())


@dataclasses.dataclass
class Env:
    root: Path
    settings: config.Settings
    conn: sqlite3.Connection
    data_dir: Path
    out: Lines

    def __iter__(self):
        return iter((self.root, self.settings, self.conn))

    def scan(self, settings: config.Settings | None = None) -> None:
        scan.scan_roots(self.conn, settings or self.settings, self.out.emit, CancelWatch())

    def analyze(
        self, models: Models | None = None, settings: config.Settings | None = None, **kw: Any
    ) -> pipeline.AnalyzeReport:
        cancel = kw.pop("cancel", None) or CancelWatch()
        return pipeline.analyze(
            self.conn, settings or self.settings, self.data_dir, models or fakes(), self.out.emit, cancel, **kw
        )


def with_analysis(settings: config.Settings, **kw: Any) -> config.Settings:
    return dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, **kw))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Nor for the threads of a run to see that it is over: that was most of the time these tests took."""
    monkeypatch.setattr(pipeline, "REREAD_S", 0.0)
    monkeypatch.setattr(pipeline, "POLL_S", 0.01)


@pytest.fixture
def env(tmp_path, data_dir, out):
    root = tmp_path / "root"
    root.mkdir()
    raw = {
        "roots": [{"name": "R", "path": str(root), "kind": "unsorted"}],
        "analysis": {"decode_workers": 0, "io_threads": 2, "gpu_threads": 1},
    }
    conn = db.open_db(data_dir)
    conn.row_factory = sqlite3.Row
    yield Env(root, config.load(raw), conn, data_dir, out)
    conn.close()


def scan_and_analyze(env: Env, **kw):
    env.scan()
    return env.analyze(kw.pop("models", None), **kw)


def frow(conn, rel):
    return conn.execute("SELECT * FROM files WHERE rel_path=?", (rel,)).fetchone()


def count(conn, table, file_id):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE file_id=?", (file_id,)).fetchone()[0]


def committed_rows(conn, kind):
    return conn.execute("SELECT COALESCE(SUM(committed_rows),0) FROM feature_shards WHERE kind=?", (kind,)).fetchone()[
        0
    ]


def shard_bytes(data_dir, kind):
    d = data_dir / "features" / kind
    return sum(p.stat().st_size for p in d.glob("*.f16"))


def analyze_lines(out: Lines) -> list[dict[str, Any]]:
    return [x for x in out.lines if x.get("phase") == "analyze" or x.get("id") == "analyze"]


def test_analyze_image_and_video_writes_frames_faces_features(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (640, 480), seed=1)
    make_image(root / "b.png", (320, 240), seed=2)
    make_video(root / "c.mp4", seconds=10, fps=15, size=(640, 360), gop=30)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (3, 0, 0)

    a, b, c = frow(conn, "a.jpg"), frow(conn, "b.png"), frow(conn, "c.mp4")
    for r in (a, b, c):
        assert r["analysis_state"] == "done" and r["analysis_error"] is None
    assert a["fp"] == a["full_hash"] and a["fp"].startswith("b2:")
    assert (a["width"], a["height"]) == (640, 480)
    assert count(conn, "frames", a["id"]) == 1 and count(conn, "frames", b["id"]) == 1
    fr = conn.execute("SELECT * FROM frames WHERE file_id=?", (a["id"],)).fetchone()
    assert fr["idx"] == 0 and fr["pts"] is None
    assert count(conn, "faces", a["id"]) == 1 and count(conn, "faces", b["id"]) == 0
    face = conn.execute("SELECT * FROM faces WHERE file_id=?", (a["id"],)).fetchone()
    assert face["frame_id"] == fr["id"]
    assert face["face_px"] == pytest.approx(240.0, abs=1.0)  # min side of the 320x240 box
    assert (face["yaw"], face["pitch"], face["roll"]) == (2.0, 1.0, 3.0)

    assert count(conn, "frames", c["id"]) == 2 and count(conn, "faces", c["id"]) == 2
    pts = [r["pts"] for r in conn.execute("SELECT pts FROM frames WHERE file_id=? ORDER BY idx", (c["id"],))]
    assert all(p is not None for p in pts) and pts == sorted(pts)
    assert (c["codec"], c["width"], c["height"]) == ("h264", 640, 360)
    assert c["fp"]

    # every referenced vector exists, is unit length, and the stores hold exactly what the DB references
    assert {k: len(v) for k, v in vectors(env).items()} == {"face_kprpe": 3, "siglip2": 4, "dinov3": 4}
    assert {k: committed_rows(conn, k) for k in KIND_DIMS} == {"face_kprpe": 3, "siglip2": 4, "dinov3": 4}
    assert rep.timings["total_s"] > 0 and rep.timings["decode_frames"] == 4


def vectors(env: Env) -> dict[str, dict[int, np.ndarray]]:
    """Every vector the rows point at, by kind and face or frame id; each is there and of length 1."""
    sql = {
        **{k: f"SELECT face_id, shard, row FROM face_vecs WHERE kind='{k}'" for k in FACE_VEC_DIMS},
        **{k: f"SELECT frame_id, shard, row FROM frame_vecs WHERE kind='{k}'" for k in FRAME_VEC_DIMS},
    }
    got = {}
    for kind, dim in KIND_DIMS.items():
        store = FeatureStore(env.conn, env.data_dir / "features" / kind, kind, dim, read_only=True)
        got[kind] = {i: store.get(shard, row) for i, shard, row in env.conn.execute(sql[kind])}
        assert all(np.linalg.norm(v) == pytest.approx(1.0, abs=1e-2) for v in got[kind].values())
    return got


def test_each_face_and_frame_points_at_its_own_vectors(env):
    """Pictures with no, one and (video) several faces in one run: no kind's rows slip against the others."""
    root, _, conn = env
    for k, (name, size) in enumerate({"a.png": (640, 480), "b.png": (320, 240), "c.png": (640, 480)}.items()):
        Image.new("RGB", size, (60 + 50 * k,) * 3).save(root / name)
    make_video(root / "v.mp4", seconds=10, fps=15, size=(640, 360), gop=30)
    scan_and_analyze(env)
    got = vectors(env)
    for k, name in enumerate(("a.png", "b.png", "c.png")):
        fid, grey = frow(conn, name)["id"], 60 + 50 * k
        (frame_id,) = conn.execute("SELECT id FROM frames WHERE file_id=?", (fid,)).fetchone()
        for kind in FRAME_VEC_DIMS:
            np.testing.assert_allclose(got[kind][frame_id], _unit(grey, 1, 768)[0], atol=1e-3)
        for (face_id,) in conn.execute("SELECT id FROM faces WHERE file_id=?", (fid,)):
            np.testing.assert_allclose(got["face_kprpe"][face_id], _unit(1000 + grey, 1, 512)[0], atol=1e-3)
    assert conn.execute("SELECT COUNT(DISTINCT file_id) FROM faces").fetchone()[0] == 3


def test_progress_goes_out_as_json_lines(env):
    root, _, _ = env
    for i in range(3):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    (root / "bad.jpg").write_bytes(b"not an image")
    rep = scan_and_analyze(env)
    lines = analyze_lines(env.out)
    assert lines[0]["t"] == "phase" and lines[0]["label"] == "解析" and lines[0]["total"] == 4
    last = lines[-1]
    assert last["t"] == "progress" and (last["done"], last["total"]) == (4, 4)
    assert last["counts"] == {"ok": 3, "error": 1, "retry": 0}
    (item,) = env.out.items()
    assert item["level"] == "error" and item["path"].endswith("bad.jpg") and not item["retry"]
    assert item["file_id"] == frow(env.conn, "bad.jpg")["id"]
    assert rep.summary() == {"done": 3, "errors": 1, "retried": 0, "timings": rep.timings}


def test_nothing_pending_is_one_phase_with_total_zero(env):
    rep = scan_and_analyze(env)
    assert rep.done == 0
    assert [(x["t"], x["total"]) for x in analyze_lines(env.out)] == [("phase", 0)]


def test_video_frame_count_follows_sample_rule(env):
    root, _, conn = env
    make_video(root / "v.mp4", seconds=10, fps=15, size=(320, 180), gop=15)
    scan_and_analyze(env)
    r = frow(conn, "v.mp4")
    assert count(conn, "frames", r["id"]) == 2
    assert r["frame_interval_s"] == 5.0
    assert r["duration"] == pytest.approx(10, abs=0.3)


def test_faces_in_original_pixel_coordinates(env):
    root, _, conn = env
    Image.fromarray(np.full((1440, 2560, 3), 128, np.uint8)).save(root / "big.jpg")
    scan_and_analyze(env)
    r = frow(conn, "big.jpg")
    assert (r["width"], r["height"]) == (2560, 1440)
    f = conn.execute("SELECT * FROM faces WHERE file_id=?", (r["id"],)).fetchone()
    # the fake sees the 1280x720 frame: box 320..960 x 180..540, scaled back x2
    assert (f["x1"], f["y1"], f["x2"], f["y2"]) == pytest.approx((640, 360, 1920, 1080), abs=2)
    assert f["face_px"] == pytest.approx(720, abs=2)


def test_exif_orientation_is_applied(env):
    root, _, conn = env
    im = Image.fromarray(np.full((100, 300, 3), 100, np.uint8))
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees: displayed as 100x300
    im.save(root / "rot.jpg", exif=exif)
    scan_and_analyze(env)
    r = frow(conn, "rot.jpg")
    assert (r["width"], r["height"]) == (100, 300)


@pytest.mark.parametrize("degrees", [90, 180, 270])
def test_the_frames_of_a_turned_video_are_upright(tmp_path, degrees):
    v = make_video(tmp_path / "v.mp4", seconds=3, fps=10, size=(320, 180), gop=10)
    plain = dict(frames.iter_keyframes(str(v), [0.0, 2.0]))
    assert not frames.is_turned(str(v))
    turn(v, degrees)
    assert frames.is_turned(str(v))
    for got in (
        dict(frames.iter_keyframes(str(v), [0.0, 2.0])),
        dict(frames._keyframes_in_order(str(v), [0.0, 2.0])),
        dict(frames.decode_window(str(v), 0.0, 2.0)),
        dict(frames._window_in_order(str(v), 0.0, 2.0)),
    ):
        for pts, rgb in plain.items():
            assert (got[pts] == np.rot90(rgb, degrees // 90)).all()


def test_a_turned_video_is_analysed_as_it_is_shown(env):
    root, _, conn = env
    turn(make_video(root / "v.mp4", seconds=3, fps=10, size=(720, 480)), 90)
    scan_and_analyze(env)
    r = frow(conn, "v.mp4")
    assert (r["width"], r["height"]) == (480, 720)
    face = conn.execute("SELECT * FROM faces WHERE file_id=?", (r["id"],)).fetchone()  # the middle half of the frame
    assert (face["x1"], face["y1"], face["x2"], face["y2"]) == (120, 180, 360, 540)


def test_turned_videos_analysed_before_are_analysed_again_once(env):
    root, settings, conn = env
    for name in ("level.mp4", "up.mp4", "gone.mp4"):
        make_video(root / name, seconds=3, fps=10, size=(160, 90))
    turn(root / "up.mp4", 90)
    scan_and_analyze(env)
    assert turned.to_look_at(conn)
    (root / "gone.mp4").unlink()
    assert turned.put_back(conn, settings, env.out.emit, CancelWatch()) == 1
    assert [r["analysis_state"] for r in conn.execute("SELECT * FROM files ORDER BY rel_path")] == ["done", "done", "pending"]
    assert env.analyze().done == 1
    # not a second time, also when it had stopped on the way: what was analysed since is right
    assert not turned.to_look_at(conn)
    conn.execute("UPDATE meta SET value = ? WHERE key = ?", ('{"before": "2000-01-01T00:00:00", "at": 0}', turned.KEY))
    conn.commit()
    assert not turned.to_look_at(conn)
    assert conn.execute("SELECT value FROM meta WHERE key = ?", (turned.KEY,)).fetchone()[0] == turned.DONE


def test_resume_skips_done_files(env):
    root, _, conn = env
    for i in range(4):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    first = scan_and_analyze(env, limit=1)
    assert first.done == 1
    second = scan_and_analyze(env)
    assert second.done == 3
    before = (conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0], committed_rows(conn, "siglip2"))
    third = scan_and_analyze(env)
    assert third.done == 0
    after = (conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0], committed_rows(conn, "siglip2"))
    assert before == (4, 4) == after


def test_sidecar_and_other_rows_are_never_analyzed(env):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240))
    (root / "a.txt").write_text("note")
    (root / "z.bin").write_bytes(b"zz")
    rep = scan_and_analyze(env)
    assert rep.done == 1
    assert frow(conn, "a.txt")["analysis_state"] == "pending" and frow(conn, "z.bin")["analysis_state"] == "pending"


def test_file_ids_and_limit_narrow_selection(env):
    root, _, conn = env
    for i in range(3):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    env.scan()
    ids = [r["id"] for r in conn.execute("SELECT id FROM files ORDER BY id")]
    rep = env.analyze(file_ids=[ids[2], ids[0]], limit=1)
    assert rep.done == 1 and frow(conn, "i0.jpg")["analysis_state"] == "done"
    assert frow(conn, "i2.jpg")["analysis_state"] == "pending"


def test_changed_file_is_reanalyzed_without_leftover_rows(env):
    root, _, conn = env
    make_image(root / "a.jpg", (640, 480), seed=1)
    scan_and_analyze(env)
    fid = frow(conn, "a.jpg")["id"]
    old_fp = frow(conn, "a.jpg")["fp"]
    make_image(root / "a.jpg", (640, 480), seed=9)
    os.utime(root / "a.jpg", ns=(10**18, 10**18))
    rep = scan_and_analyze(env)
    assert rep.done == 1
    r = frow(conn, "a.jpg")
    assert r["fp"] != old_fp and r["analysis_state"] == "done"
    assert count(conn, "frames", fid) == 1 and count(conn, "faces", fid) == 1
    assert conn.execute("SELECT COUNT(*) FROM face_vecs").fetchone()[0] == 1  # the old rows went with their face
    assert conn.execute("SELECT COUNT(*) FROM frame_vecs").fetchone()[0] == 2


def test_the_crops_of_replaced_faces_go(env):
    root, _, conn = env
    for i, name in enumerate(("a.jpg", "b.jpg", "bad.jpg")):
        make_image(root / name, (640, 480), seed=i)
    scan_and_analyze(env)

    def faces() -> dict[str, int]:
        return dict(conn.execute("SELECT f.rel_path, fc.id FROM faces fc JOIN files f ON f.id=fc.file_id").fetchall())

    def crop(i: int, size: int = 160) -> Path:
        return crop_path(env.data_dir, i, size)

    old = faces()
    left = max(old.values()) + 1  # a crop of a face deleted long ago, whose id comes round again
    others = [crop(old["b.jpg"]), crop(int(f"{old['a.jpg']}0"))]  # b's, and an id that only starts like a's
    for p in [*others, *(crop(i, s) for i in (old["a.jpg"], old["bad.jpg"], left) for s in (160, 512))]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"an older face")
    make_image(root / "a.jpg", (640, 480), seed=9)
    make_image(root / "new.jpg", (640, 480), seed=10)
    (root / "bad.jpg").write_bytes(b"no picture any more")
    for name in ("a.jpg", "bad.jpg"):
        os.utime(root / name, ns=(10**18, 10**18))
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors) == (2, 1)
    now = faces()
    assert now.keys() == {"a.jpg", "b.jpg", "new.jpg"}
    assert set(now.values()) & {old["a.jpg"], old["bad.jpg"], left}, "ids do come round again"
    assert not [p for n in ("a.jpg", "new.jpg") for s in (160, 512) if (p := crop(now[n], s)).exists()]
    assert not crop(old["a.jpg"]).exists() and not crop(old["bad.jpg"], 512).exists()
    assert all(p.exists() for p in others)


class RewritingFace(FakeFace):
    """Rewrites `path` (new content, new mtime) when it is handed that file's frame (told apart by its 800 px width):
    after the IO stage has read the file, before the writer writes it. `then` runs right after, e.g. a scan on its
    own connection."""

    def __init__(self, path: Path, then=None):
        self.path, self.then, self.done = path, then, False

    def detect(self, rgb):
        if not self.done and rgb.shape[1] == 800:
            self.done = True
            make_image(self.path, (640, 480), seed=42)
            os.utime(self.path, ns=(10**18, 10**18))
            if self.then:
                self.then()
        return super().detect(rgb)


def test_file_rewritten_after_reading_is_left_pending(env):
    root, _, conn = env
    make_image(root / "a.jpg", (800, 600), seed=1)
    make_image(root / "b.jpg", (640, 480), seed=2)
    env.scan()
    rep = env.analyze(fakes(face=RewritingFace(root / "a.jpg")))
    assert (rep.done, rep.errors, rep.retried) == (1, 0, 1)
    a = frow(conn, "a.jpg")
    assert a["analysis_state"] == "pending" and a["fp"] is None and a["analysis_error"] is None
    assert count(conn, "frames", a["id"]) == 0 and count(conn, "faces", a["id"]) == 0
    assert not thumb_path(env.data_dir, a["id"]).exists()
    assert frow(conn, "b.jpg")["analysis_state"] == "done"
    assert committed_rows(conn, "siglip2") == 1
    (item,) = env.out.items()
    assert item["level"] == "warn" and item["retry"] and item["file_id"] == a["id"] and "changed" in item["message"]
    env.scan()
    assert env.analyze().done == 1
    assert frow(conn, "a.jpg")["analysis_state"] == "done"


def test_the_database_is_not_locked_while_the_share_is_asked(env, monkeypatch):
    root, _, conn = env
    make_image(root / "a.jpg", (640, 480), seed=1)
    (root / "bad.jpg").write_bytes(b"not a jpeg")
    env.scan()
    real, writer, asked = os.stat, threading.get_ident(), []

    def stat(path, *args, **kw):
        if threading.get_ident() == writer and str(path).startswith(str(root)):
            asked.append(conn.in_transaction)
        return real(path, *args, **kw)

    monkeypatch.setattr(os, "stat", stat)
    rep = env.analyze()
    assert (rep.done, rep.errors) == (1, 1)
    assert asked == [False, False]


def test_a_result_that_waits_for_the_writer_keeps_no_pictures(env, monkeypatch):
    make_image(env.root / "a.jpg", (400, 300), seed=1)
    env.scan()
    kept = []
    write = pipeline._Writer._write_ok
    monkeypatch.setattr(
        pipeline._Writer, "_write_ok", lambda w, r: (kept.append((r.decoded.width, r.decoded.frames)), write(w, r))[1]
    )
    assert env.analyze().done == 1
    assert kept == [(400, [])]


def test_scan_during_analysis_wins_over_the_old_result(env):
    root, _, conn = env
    make_image(root / "a.jpg", (800, 600), seed=1)
    env.scan()

    def scan_elsewhere():
        other = db.open_db(env.data_dir)
        try:
            other.row_factory = sqlite3.Row
            scan.scan_roots(other, env.settings, env.out.emit, CancelWatch())
        finally:
            other.close()

    rep = env.analyze(fakes(face=RewritingFace(root / "a.jpg", scan_elsewhere)))
    assert (rep.done, rep.retried) == (0, 1)
    a = frow(conn, "a.jpg")
    assert a["analysis_state"] == "pending" and a["mtime_ns"] == 10**18 and a["size"] == (root / "a.jpg").stat().st_size
    assert count(conn, "frames", a["id"]) == 0
    # the scan recorded the new content, so the next run analyzes it without another scan
    assert env.analyze().done == 1


def test_file_rewritten_before_a_content_error_is_not_marked_error(env, monkeypatch):
    root, _, conn = env
    (root / "bad.jpg").write_bytes(b"not a jpeg")
    env.scan()

    def rewrite_then_fail(job):
        make_image(Path(job.path), (320, 240), seed=3)
        os.utime(job.path, ns=(10**18, 10**18))
        return pipeline.DecodeOut("error", "image decode failed: made up")

    monkeypatch.setattr(pipeline, "_decode_fn", rewrite_then_fail)
    rep = env.analyze()
    assert (rep.errors, rep.retried) == (0, 1)
    r = frow(conn, "bad.jpg")
    assert r["analysis_state"] == "pending" and r["analysis_error"] is None


def test_crash_mid_file_leaves_no_partial_rows(env, monkeypatch):
    root, _, conn = env
    for i in range(3):
        make_image(root / f"i{i}.jpg", (640, 480), seed=i)
    real_commit = FeatureStore.commit
    calls = {"n": 0}

    def flaky(self):
        # the dinov3 store commits last for each file; fail the second file after everything else is written
        if self._kind == "dinov3":
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("disk went away")
        return real_commit(self)

    monkeypatch.setattr(FeatureStore, "commit", flaky)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (2, 0, 1)
    victims = [r for r in conn.execute("SELECT * FROM files") if r["analysis_state"] == "pending"]
    assert len(victims) == 1
    v = victims[0]
    assert count(conn, "frames", v["id"]) == 0 and count(conn, "faces", v["id"]) == 0
    assert v["fp"] is None and v["analysis_error"] is None
    # uncommitted feature bytes are gone too: file sizes equal the committed rows exactly
    for kind, dim in KIND_DIMS.items():
        assert shard_bytes(env.data_dir, kind) == committed_rows(conn, kind) * dim * 2 == 2 * dim * 2
        assert len(vectors(env)[kind]) == 2
    (item,) = env.out.items()
    assert item["level"] == "warn" and item["retry"] and "disk went away" in item["message"]
    monkeypatch.undo()
    rep2 = env.analyze()
    assert rep2.done == 1 and committed_rows(conn, "siglip2") == 3
    assert shard_bytes(env.data_dir, "siglip2") == 3 * 768 * 2


def test_broken_media_marked_error_and_run_continues(env):
    root, _, conn = env
    make_image(root / "a_good.jpg", (320, 240), seed=1)
    (root / "b_zero.jpg").write_bytes(b"")
    (root / "c_fake.heic").write_text("this is not a heic file at all")
    make_video(root / "src.mp4", seconds=10, fps=15, size=(320, 180))
    data = (root / "src.mp4").read_bytes()
    (root / "d_cut.mp4").write_bytes(data[: len(data) // 3])
    os.remove(root / "src.mp4")
    (root / "e_zero.mp4").write_bytes(b"")
    (root / "f_junk.mp4").write_bytes(os.urandom(5000))
    make_image(root / "g_good.png", (320, 240), seed=2)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (2, 5, 0)
    for rel in ("b_zero.jpg", "c_fake.heic", "d_cut.mp4", "e_zero.mp4", "f_junk.mp4"):
        r = frow(conn, rel)
        assert r["analysis_state"] == "error", rel
        assert r["analysis_error"], rel
        assert count(conn, "frames", r["id"]) == 0
    assert frow(conn, "b_zero.jpg")["analysis_error"] == "empty file"
    assert frow(conn, "a_good.jpg")["analysis_state"] == "done" == frow(conn, "g_good.png")["analysis_state"]
    # errors are final: a second run does not pick them up again
    assert scan_and_analyze(env).done == 0
    # unless they are put back: one of them, then all
    zero = frow(conn, "b_zero.jpg")["id"]
    assert pipeline.put_back_errors(conn, [zero]) == 1
    assert frow(conn, "b_zero.jpg")["analysis_error"] is None
    assert (env.analyze().errors, pipeline.put_back_errors(conn)) == (1, 5)
    assert frow(conn, "a_good.jpg")["analysis_state"] == "done"
    rep = env.analyze()
    assert (rep.done, rep.errors) == (0, 5)


def test_only_the_picture_formats_of_the_settings_are_opened(env):
    root, _, conn = env
    im = Image.new("RGB", (32, 24), (10, 200, 30))
    im.save(root / "really_a_png.jpg", format="PNG")
    im.save(root / "two.jpg", format="MPO", save_all=True, append_images=[im])
    im.save(root / "heif.heic", format="HEIF")
    im.save(root / "avif.avif", format="AVIF")
    im.save(root / "tiff.tif", format="TIFF")
    im.save(root / "eps.jpg", format="EPS")
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors) == (5, 1)
    assert "UnidentifiedImageError" in frow(conn, "eps.jpg")["analysis_error"]


def test_oserror_keeps_pending_and_counts_retry(env, monkeypatch):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)
    make_image(root / "flaky.jpg", (320, 240), seed=2)
    real = pipeline._read_bytes

    def opener(path):
        if path.endswith("flaky.jpg"):
            raise ConnectionResetError(10054, "network dropped")
        return real(path)

    monkeypatch.setattr(pipeline, "_read_bytes", opener)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (1, 0, 1)
    r = frow(conn, "flaky.jpg")
    assert r["analysis_state"] == "pending" and r["analysis_error"] is None
    (item,) = env.out.items()
    assert item["retry"] and item["file_id"] == r["id"]
    monkeypatch.undo()
    rep2 = env.analyze()
    assert (rep2.done, rep2.retried) == (1, 0)


def test_video_open_oserror_keeps_pending(env, monkeypatch):
    root, _, conn = env
    make_video(root / "v.mp4", seconds=3, fps=10, size=(160, 90))
    real = pipeline.probe_video

    def boom(path):
        try:
            raise PermissionError(13, "denied")
        except OSError as e:
            raise ValueError("cannot open video") from e  # what probe_video does with an open failure

    monkeypatch.setattr(pipeline, "probe_video", boom)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (0, 0, 1)
    assert frow(conn, "v.mp4")["analysis_state"] == "pending"
    monkeypatch.setattr(pipeline, "probe_video", real)
    assert env.analyze().done == 1


def test_a_video_the_share_dropped_for_a_moment_is_read_once_more(env, monkeypatch):
    root, _, conn = env
    make_video(root / "v.mp4", seconds=3, fps=10, size=(160, 90))
    real, calls = pipeline.probe_video, []

    def once_bad(path):
        calls.append(path)
        if len(calls) == 1:
            raise ValueError("cannot open video") from av.error.ArgumentError(22, "Invalid argument", path)
        return real(path)

    monkeypatch.setattr(pipeline, "probe_video", once_bad)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (1, 0, 0) and len(calls) == 2


def test_a_video_is_looked_into_only_as_far_as_its_first_keyframe(tmp_path, monkeypatch):
    """The file is on the NAS: every packet looked at is read from there, and the whole of it lies before the last."""
    make_video(tmp_path / "v.mp4", seconds=10, fps=30, size=(160, 90), gop=30)
    read, opened = [], av.open

    class Counted:
        def __init__(self, path):
            self._container = opened(path)

        def __getattr__(self, name):
            return getattr(self._container, name)

        def demux(self, stream):
            for packet in self._container.demux(stream):
                read.append(packet.is_keyframe)
                yield packet

    monkeypatch.setattr(frames.av, "open", Counted)
    info = frames.probe_video(str(tmp_path / "v.mp4"))
    assert read == [True]
    assert (info.duration, info.codec, info.width, info.height) == (pytest.approx(10, abs=0.1), "h264", 160, 90)


def test_error_classification_of_av_errors():
    assert is_transient(av.error.FileNotFoundError(2, "No such file", "x"))
    assert is_transient(av.error.PermissionError(13, "denied", "x"))
    assert is_transient(ConnectionResetError())
    assert not is_transient(av.error.InvalidDataError(1, "bad", "x"))
    assert not is_transient(ValueError("x"))


def test_thumbnails_created(env):
    root, _, conn = env
    make_image(root / "a.jpg", (640, 480))
    make_video(root / "v.mp4", seconds=30, fps=10, size=(640, 360), gop=20)
    scan_and_analyze(env)
    ia, iv = frow(conn, "a.jpg")["id"], frow(conn, "v.mp4")["id"]
    pa = env.data_dir / "thumbs" / str(ia // 1000) / f"{ia}.jpg"
    pv = env.data_dir / "thumbs" / str(iv // 1000) / f"{iv}.jpg"
    with Image.open(pa) as im:
        assert im.size == (256, 192)
    with Image.open(pv) as im:
        assert im.size == (480, 270)  # 3x3 cells, 160 px wide, 16:9


def test_video_thumbnail_with_fewer_than_nine_frames(env):
    root, _, conn = env
    make_video(root / "v.mp4", seconds=3, fps=10, size=(320, 240))
    scan_and_analyze(env)
    i = frow(conn, "v.mp4")["id"]
    assert count(conn, "frames", i) == 1
    with Image.open(env.data_dir / "thumbs" / str(i // 1000) / f"{i}.jpg") as im:
        assert im.size == (480, 360)


def test_keyboard_interrupt_drops_inflight_file_and_resumes(env):
    root, settings, conn = env
    for i in range(6):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)

    class Bomb(FakeScene):
        calls = 0

        def embed(self, batch):
            Bomb.calls += 1
            if Bomb.calls == 4:
                raise KeyboardInterrupt
            return super().embed(batch)

    settings1 = with_analysis(settings, io_threads=1)
    env.scan(settings1)
    with pytest.raises(KeyboardInterrupt):
        env.analyze(fakes(siglip2=Bomb()), settings1)
    states = [r["analysis_state"] for r in conn.execute("SELECT analysis_state FROM files ORDER BY id")]
    n_done = states.count("done")
    assert 0 < n_done < 6 and states.count("pending") == 6 - n_done
    # nothing partial: rows exist only for done files, and feature files hold exactly the committed rows
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == n_done
    assert committed_rows(conn, "siglip2") == n_done
    assert shard_bytes(env.data_dir, "siglip2") == n_done * 768 * 2
    assert not conn.in_transaction
    rep = env.analyze(settings=settings1)
    assert rep.done == 6 - n_done
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == 6
    assert shard_bytes(env.data_dir, "siglip2") == 6 * 768 * 2


def test_cancel_stops_between_files_and_keeps_what_was_written(env):
    root, settings, conn = env
    for i in range(6):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    cancel = CancelWatch()

    class Canceller(FakeScene):
        calls = 0

        def embed(self, batch):
            Canceller.calls += 1
            if Canceller.calls == 3:  # call 1 is the start-of-run check on a plain image
                cancel.cancel()
            return super().embed(batch)

    settings1 = with_analysis(settings, io_threads=1)
    env.scan(settings1)
    with pytest.raises(Cancelled):
        env.analyze(fakes(siglip2=Canceller()), settings1, cancel=cancel)
    states = [r["analysis_state"] for r in conn.execute("SELECT analysis_state FROM files ORDER BY id")]
    n_done = states.count("done")
    assert 0 < n_done < 6 and states.count("pending") == 6 - n_done
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == n_done
    assert committed_rows(conn, "siglip2") == n_done and shard_bytes(env.data_dir, "siglip2") == n_done * 768 * 2
    assert not conn.in_transaction
    # the writer lock was released: the next run finishes the rest
    assert env.analyze(settings=settings1).done == 6 - n_done


def test_timings_keep_image_reads_apart_from_video_fingerprints(env):
    root, _, _ = env
    make_image(root / "a.jpg", (320, 240))
    make_video(root / "v.mp4", seconds=3, fps=10, size=(160, 90))
    rep = scan_and_analyze(env)
    assert rep.timings["fp_s"] >= 0 and rep.timings["read_mb"] > 0
    assert not (env.data_dir / "reports").exists()  # the old --bench report is not written any more


def test_real_process_pool_decodes_images_and_videos(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)
    make_video(root / "v.mp4", seconds=3, fps=10, size=(160, 90))
    (root / "bad.jpg").write_bytes(b"not an image")
    pool_settings = with_analysis(settings, decode_workers=2)
    env.scan(pool_settings)
    rep = env.analyze(settings=pool_settings)
    assert (rep.done, rep.errors, rep.retried) == (2, 1, 0)
    assert frow(conn, "bad.jpg")["analysis_state"] == "error"
    assert count(conn, "frames", frow(conn, "v.mp4")["id"]) == 1


@pytest.fixture
def models_dir() -> Path:
    models = os.environ.get("PMM_MODELS_DIR")
    if not models:
        pytest.skip("PMM_MODELS_DIR (a copy of the models folder) is not set")
    return Path(models)


@pytest.mark.gpu
def test_analyze_real_models_small_set(env, models_dir, tmp_path):
    """Loaded as the command does, from a folder with the files it asks for and no others."""
    from insightface.data import get_image

    if probe.missing_models(models_dir):
        pytest.skip(f"PMM_MODELS_DIR lacks {sorted(probe.missing_models(models_dir))}")
    here = tmp_path / "models"
    for p in (p for paths in probe.model_files(models_dir).values() for p in paths):
        q = here / p.relative_to(models_dir)
        q.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, q)
    root, _, conn = env
    cv2.imwrite(str(root / "faces.jpg"), get_image("t1"))
    make_image(root / "plain.png", (320, 240), seed=3)
    make_video(root / "v.mp4", seconds=10, fps=15, size=(320, 180), gop=30)
    models = pipeline.load_models(here)
    env.scan()
    rep = env.analyze(models)
    assert (rep.done, rep.errors, rep.retried) == (3, 0, 0) and env.out.items() == []
    f = frow(conn, "faces.jpg")
    n_faces = count(conn, "faces", f["id"])
    assert n_faces >= 4
    got = vectors(env)
    assert {k: len(v) for k, v in got.items()} == {"face_kprpe": n_faces, "siglip2": 4, "dinov3": 4}
    v = np.stack(list(got["face_kprpe"].values()))
    assert (v @ v.T - np.eye(n_faces)).max() < 0.5  # they are different people
    face = conn.execute("SELECT * FROM faces WHERE file_id=?", (f["id"],)).fetchone()
    assert face["x2"] > face["x1"] and face["face_px"] > 0


def crash_decode_task(job):
    """Top-level (picklable) stand-in for decode_task: the worker dies hard on one specific file."""
    if job.path.endswith("crash.jpg"):
        os._exit(1)
    return pipeline.decode_task(job)


def test_worker_crash_marks_only_the_crashing_file(env, monkeypatch):
    root, settings, conn = env
    for i in range(8):
        make_image(root / f"ok{i}.jpg", (320, 240), seed=i)
    make_image(root / "crash.jpg", (320, 240), seed=50)
    monkeypatch.setattr(pipeline, "_decode_fn", crash_decode_task, raising=False)
    s = with_analysis(settings, decode_workers=3, io_threads=4)
    env.scan(s)
    rep = env.analyze(settings=s)
    assert (rep.done, rep.errors, rep.retried) == (8, 1, 0)
    r = frow(conn, "crash.jpg")
    assert r["analysis_state"] == "error" and "crashed" in r["analysis_error"]
    for i in range(8):
        assert frow(conn, f"ok{i}.jpg")["analysis_state"] == "done"


def hanging_decode_task(job):
    """Top-level (picklable) stand-in for decode_task: never comes back from one file, and says that it has begun."""
    if job.path.endswith("hang.jpg"):
        _hanging(job.path).touch()
        time.sleep(600)
    return pipeline.decode_task(job)


def _hanging(path) -> Path:
    return Path(path).parents[1] / "hanging"


class JumpingClock:
    """pipeline's `time`: once `ready()`, each look at the clock is DECODE_TIMEOUT_S later than the one before. Waiting
    for real seconds made this the slowest test, and a short limit also stopped the good files on a busy machine
    (starting a process counts too)."""

    def __init__(self, ready):
        self.ready, self.ahead = ready, 0.0

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self):
        if self.ready():
            self.ahead += pipeline.DECODE_TIMEOUT_S + 1
        return time.monotonic() + self.ahead


def test_a_decode_that_hangs_is_stopped_and_given_up_on_the_third_run(env, monkeypatch):
    root, settings, conn = env
    make_image(root / "hang.jpg", (320, 240), seed=50)
    monkeypatch.setattr(pipeline, "_decode_fn", hanging_decode_task)
    s = with_analysis(settings, decode_workers=2, io_threads=2)
    decoded = threading.Event()  # the good file of the run got to the models

    class Seen(FakeFace):
        def detect(self, rgb):
            if rgb.shape[1] == 320:  # not the picture the models are tried on first
                decoded.set()
            return super().detect(rgb)

    def analyze(others: bool):
        _hanging(root / "hang.jpg").unlink(missing_ok=True)
        decoded.clear()
        clock = JumpingClock(lambda: _hanging(root / "hang.jpg").exists() and (decoded.is_set() or not others))
        monkeypatch.setattr(pipeline, "time", clock)
        return env.analyze(models=fakes(face=Seen()), settings=s)

    env.scan(s)
    # nothing else was decoded: it may be the disk, so the file is not blamed
    rep = analyze(others=False)
    assert (rep.done, rep.errors, rep.retried) == (0, 0, 1)
    assert frow(conn, "hang.jpg")["model_failures"] == 0
    for n in (1, 2, 3):
        make_image(root / f"ok{n}.jpg", (320, 240), seed=n)
        env.scan(s)
        rep = analyze(others=True)
        assert rep.done == 1, "the others go on"
        r = frow(conn, "hang.jpg")
        assert r["analysis_state"] == ("error" if n == 3 else "pending")
        assert r["model_failures"] == min(n, 2)
    assert r["analysis_error"] == "decode timed out"


def test_a_picture_the_models_cannot_take_is_an_error_and_the_run_goes_on(env):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)
    make_image(root / "thin.png", (640, 1), seed=2)

    class Thin(FakeFace):
        def detect(self, rgb):
            cv2.resize(rgb, (rgb.shape[1] // 4, rgb.shape[0] // 4))  # nothing is left of 1 row: cv2.error
            return super().detect(rgb)

    rep = scan_and_analyze(env, models=fakes(face=Thin()))
    assert (rep.done, rep.errors, rep.retried) == (1, 1, 0)
    r = frow(conn, "thin.png")
    assert r["analysis_state"] == "error" and r["analysis_error"].startswith("analysis failed")


def test_model_failure_aborts_run_and_leaves_files_pending(env):
    root, _, conn = env
    for i in range(4):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)

    class BrokenScene(FakeScene):
        calls = 0

        def embed(self, batch):
            BrokenScene.calls += 1
            if BrokenScene.calls == 3:  # call 1 is the start-of-run check on a plain image
                raise RuntimeError("CUDA out of memory")
            return super().embed(batch)

    env.scan()
    with pytest.raises(pipeline.AnalysisAborted, match="GPU inference failed") as ei:
        env.analyze(fakes(siglip2=BrokenScene()))
    assert ei.value.report.done == 1 and ei.value.report.retried == 1
    # Which file is first at the GPU is a race between the decode threads, so only the counts are fixed.
    states = [r["analysis_state"] for r in conn.execute("SELECT analysis_state FROM files")]
    assert sorted(states) == ["done", "pending", "pending", "pending"]
    assert all(r["analysis_error"] is None for r in conn.execute("SELECT analysis_error FROM files"))
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == 1
    assert committed_rows(conn, "siglip2") == 1 and shard_bytes(env.data_dir, "siglip2") == 768 * 2
    assert not conn.in_transaction
    # the writer lock was released: a fresh run works and finishes the rest
    assert env.analyze().done == 3


def test_thumbnail_failure_is_reported_not_swallowed(env, monkeypatch):
    root, _, _ = env
    make_image(root / "a.jpg", (320, 240))

    def boom(rgb):
        raise ValueError("encoder broke")

    monkeypatch.setattr(pipeline, "image_thumb_jpeg", boom)
    rep = scan_and_analyze(env)
    assert rep.done == 1
    (item,) = env.out.items()
    assert item["level"] == "warn" and "thumbnail" in item["message"] and not item["retry"]


def test_file_that_always_fails_the_model_is_marked_error_on_the_third_run(env):
    root, _, conn = env
    for i in range(3):
        make_image(root / f"ok{i}.jpg", (320, 240), seed=i)
    Image.new("RGB", (320, 240), (255, 255, 255)).save(root / "poison.png")

    class PoisonScene(FakeScene):
        def embed(self, batch):
            if any(b.mean() > 250 for b in batch):
                raise RuntimeError("CUDA error on this file")
            return super().embed(batch)

    models = fakes(siglip2=PoisonScene())
    env.scan()
    for n in (1, 2):
        with pytest.raises(pipeline.AnalysisAborted):
            env.analyze(models)
        assert frow(conn, "poison.png")["model_failures"] == n
        assert frow(conn, "poison.png")["analysis_state"] == "pending"
    rep = env.analyze(models)  # third time: no abort, the file is given up on
    p = frow(conn, "poison.png")
    assert p["analysis_state"] == "error" and p["analysis_error"].startswith("model failure ×3")
    assert rep.errors == 1
    assert all(frow(conn, f"ok{i}.jpg")["analysis_state"] == "done" for i in range(3))


def test_gpu_wide_failure_does_not_count_against_the_file(env):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)

    class DeadScene(FakeScene):
        def embed(self, batch):
            raise RuntimeError("CUDA device lost")

    models = fakes(siglip2=DeadScene())
    env.scan()
    for _ in range(pipeline.MAX_MODEL_FAILURES + 1):
        with pytest.raises(pipeline.AnalysisAborted, match="no file is blamed") as ei:
            env.analyze(models)
        assert ei.value.report is not None
    r = frow(conn, "a.jpg")
    assert r["model_failures"] == 0 and r["analysis_state"] == "pending"
    assert r["analysis_error"] is None
    assert env.analyze().done == 1  # the GPU is back: the file was never at fault


def test_success_clears_earlier_model_failures(env):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)
    env.scan()
    conn.execute("UPDATE files SET model_failures=2")
    conn.commit()
    assert env.analyze().done == 1
    assert frow(conn, "a.jpg")["model_failures"] == 0


def test_file_that_breaks_the_gpu_for_good_is_still_given_up_on(env):
    """A file whose error leaves the GPU unusable for the rest of the process must not block every run."""
    root, _, conn = env
    Image.new("RGB", (320, 240), (255, 255, 255)).save(root / "poison.png")

    def stuck_models():
        state = {"broken": False}

        class StuckScene(FakeScene):
            def embed(self, batch):
                if state["broken"] or any(b.mean() > 250 for b in batch):
                    state["broken"] = True  # sticky until the process (here: the model object) is renewed
                    raise RuntimeError("CUDA illegal address")
                return super().embed(batch)

        return fakes(siglip2=StuckScene())

    env.scan()
    for n in (1, 2):
        with pytest.raises(pipeline.AnalysisAborted):
            env.analyze(stuck_models())
        assert frow(conn, "poison.png")["model_failures"] == n
    env.analyze(stuck_models())
    assert frow(conn, "poison.png")["analysis_state"] == "error"


def test_done_sets_analyzed_at(env):
    from datetime import datetime

    root, _, conn = env
    make_image(root / "a.jpg", (640, 480), seed=1)
    env.scan()
    assert frow(conn, "a.jpg")["analyzed_at"] is None
    env.analyze()
    at = frow(conn, "a.jpg")["analyzed_at"]
    assert at and datetime.fromisoformat(at)  # same precision as move_log's times (compared as text)


def test_failed_error_mark_keeps_the_file_pending_and_the_run_going(env, monkeypatch):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240))
    make_image(root / "b.jpg", (320, 240))
    real_write = pipeline._Writer._write_ok

    def write_ok(self, r):
        if r.job.path.endswith("a.jpg"):
            raise ValueError("bad output")
        return real_write(self, r)

    def mark_error(self, file_id, reason):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pipeline._Writer, "_write_ok", write_ok)
    monkeypatch.setattr(pipeline._Writer, "_mark_error", mark_error)
    rep = scan_and_analyze(env)
    assert (rep.done, rep.errors, rep.retried) == (1, 0, 1)
    (item,) = env.out.items()
    assert item["retry"] and "locked" in item["message"]
    states = {r[0]: r[1] for r in conn.execute("SELECT rel_path, analysis_state FROM files")}
    assert states == {"a.jpg": "pending", "b.jpg": "done"}


def test_a_full_disk_stops_the_run_at_once(env):
    root, _, conn = env
    for i in range(6):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    env.scan()
    (pages,) = conn.execute("PRAGMA page_count").fetchone()
    conn.execute(f"PRAGMA max_page_count = {pages}")  # SQLite's own "database or disk is full"
    with pytest.raises(sqlite3.OperationalError, match="full") as ei:
        for _ in range(200):  # until the free room of the last pages is used up
            env.analyze()
            conn.execute("UPDATE files SET analysis_state = 'pending'")
            conn.execute("INSERT INTO meta VALUES (hex(randomblob(8)), hex(randomblob(1500)))")
            conn.commit()
    assert disk_full(ei.value)
    conn.rollback()


def test_the_run_stops_when_nothing_can_be_written(env, monkeypatch):
    root, _, conn = env
    for i in range(8):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    real, calls = pipeline._Writer._write_ok, []

    def write_ok(self, r):
        calls.append(r)
        if len(calls) == 3:  # one that works between them: counted from the start again
            return real(self, r)
        raise PermissionError(13, "denied")

    monkeypatch.setattr(pipeline._Writer, "_write_ok", write_ok)
    monkeypatch.setattr(pipeline, "MAX_WRITE_FAILURES", 3)
    env.scan()
    with pytest.raises(CannotWrite, match="3 files in a row"):
        env.analyze()
    assert len(calls) == 6
    states = [r[0] for r in conn.execute("SELECT analysis_state FROM files")]
    assert sorted(states) == ["done"] + ["pending"] * 7
    assert not conn.in_transaction


def test_an_error_says_that_the_disk_is_full():
    full = OSError(errno.ENOSPC, "No space left on device")
    assert disk_full(full) and disk_full(OSError(22, "x", None, 112))
    assert not disk_full(PermissionError(13, "denied")) and not disk_full(None)
    wrapped = RuntimeError("x")
    wrapped.__cause__ = full
    assert disk_full(wrapped)


# ---------------------------------------------------------------- the command


def test_cli_analyze_without_models_is_exit_4_and_a_failed_run(protocol, data_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (data_dir / "pmm.toml").write_text(f"[[roots]]\nname = 'R'\npath = '{root}'\nkind = 'unsorted'\n", encoding="utf-8")
    conn = db.open_db(data_dir)
    conn.execute("INSERT INTO files (id, root, rel_path, kind) VALUES (1, 'R', 'a.jpg', 'image')")  # pending
    conn.commit()
    conn.close()
    code, lines, err = run_worker(protocol, "analyze", "--data-dir", data_dir)
    assert code == 4, err
    assert [x["t"] for x in lines] == ["hello", "error", "bye"]
    assert "モデルファイルがありません" in lines[1]["message"]
    conn = db.open_db(data_dir)
    try:
        assert conn.execute("SELECT command, status FROM worker_runs").fetchall() == [("analyze", "failed")]
    finally:
        conn.close()


def test_cli_retry_errors_keeps_the_reasons_when_the_models_are_missing(protocol, data_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (data_dir / "pmm.toml").write_text(f"[[roots]]\nname = 'R'\npath = '{root}'\nkind = 'unsorted'\n", encoding="utf-8")
    conn = db.open_db(data_dir)
    conn.execute(
        "INSERT INTO files (id, root, rel_path, kind, analysis_state, analysis_error)"
        " VALUES (1, 'R', 'a.jpg', 'image', 'error', 'empty file')"
    )
    conn.commit()
    conn.close()
    assert run_worker(protocol, "analyze", "--data-dir", data_dir)[0] == 0, "an error is not pending"
    code, lines, err = run_worker(protocol, "analyze", "--data-dir", data_dir, "--retry-errors")
    assert code == 4 and "モデルファイルがありません" in lines[1]["message"], err
    conn = db.open_db(data_dir)
    try:
        assert conn.execute("SELECT analysis_state, analysis_error FROM files").fetchall() == [("error", "empty file")]
    finally:
        conn.close()


def test_cli_analyze_with_nothing_pending_needs_no_models(protocol, data_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (data_dir / "pmm.toml").write_text(f"[[roots]]\nname = 'R'\npath = '{root}'\nkind = 'unsorted'\n", encoding="utf-8")
    conn = db.open_db(data_dir)
    conn.execute(
        "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES (1, 'R', 'a.jpg', 'image', 'done')"
    )
    conn.execute(
        "INSERT INTO files (id, root, rel_path, kind) VALUES (2, 'R', 'a.xmp', 'sidecar')"
    )  # pending, not media
    conn.execute("INSERT INTO files (id, root, rel_path, kind) VALUES (3, 'R', 'b.jpg', 'image')")  # pending
    conn.commit()
    conn.close()
    # nothing pending among the ids asked for: done, though the data_dir has no models (a demo, say)
    code, lines, err = run_worker(protocol, "analyze", "--data-dir", data_dir, "--file-ids", "[1, 2]")
    assert code == 0, err
    assert [x["t"] for x in lines] == ["hello", "phase", "result", "bye"]
    assert lines[2]["done"] == 0


@pytest.mark.parametrize(
    "args", [["--file-ids", "[1, -2]"], ["--file-ids", "not json"], ["--file-ids", "{}"], ["--limit", "0"]]
)
def test_cli_analyze_refuses_bad_arguments(protocol, data_dir, tmp_path, args):
    root = tmp_path / "root"
    root.mkdir()
    (data_dir / "pmm.toml").write_text(f"[[roots]]\nname = 'R'\npath = '{root}'\nkind = 'unsorted'\n", encoding="utf-8")
    code, lines, err = run_worker(protocol, "analyze", "--data-dir", data_dir, *args)
    assert code == 4, err
    assert lines[-2]["t"] == "error" and lines[-2]["kind"] == "config"


def test_cli_analyze_names_the_model_file_that_is_missing(protocol, data_dir, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (data_dir / "pmm.toml").write_text(f"[[roots]]\nname = 'R'\npath = '{root}'\nkind = 'unsorted'\n", encoding="utf-8")
    conn = db.open_db(data_dir)
    conn.execute("INSERT INTO files (id, root, rel_path, kind) VALUES (3, 'R', 'b.jpg', 'image')")  # pending
    conn.close()
    files = [p for paths in probe.model_files(data_dir / "models").values() for p in paths]
    for p in files[:-1]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"not a real model")
    code, lines, err = run_worker(protocol, "analyze", "--data-dir", data_dir)
    assert code == 4, err
    assert lines[-2]["detail"] == f"missing: {files[-1]}"
