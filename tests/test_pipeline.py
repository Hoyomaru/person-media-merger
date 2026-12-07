from __future__ import annotations

import dataclasses
import os
import sqlite3

import av
import cv2
import numpy as np
import pytest
from PIL import Image

from pmm.analysis import pipeline
from pmm.analysis.models import RawFace
from pmm.analysis.pipeline import Models, analyze, is_transient
from pmm.analysis.store import FeatureStore
from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.scan.scanner import scan_roots
from tests.fixtures.make_media import make_image, make_video


def _unit(seed: int, n: int, dim: int) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=(n, dim)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


class FakeFace:
    """A face (box = central half of the frame) on frames at least 400 px wide, none on narrower ones."""

    def detect(self, rgb):
        h, w = rgb.shape[:2]
        if w < 400:
            return []
        emb = _unit(int(rgb.mean()), 1, 512)[0]
        return [RawFace((w * 0.25, h * 0.25, w * 0.75, h * 0.75), 0.9, emb, (1.0, 2.0, 3.0))]


class FakeDino:
    def embed(self, batch):
        if not batch:
            return np.zeros((0, 384), np.float32)
        return np.concatenate([_unit(int(b.mean()), 1, 384) for b in batch])


def fakes() -> Models:
    return Models(face=FakeFace(), dino=FakeDino())


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    base = default_settings([Root("R", str(root), "unsorted")])
    settings = dataclasses.replace(
        base,
        data_dir=tmp_path / "data",
        analysis=dataclasses.replace(base.analysis, decode_workers=0, io_threads=2, gpu_threads=1),
    )
    conn = open_db(settings.data_dir / "pmm.sqlite")
    yield root, settings, conn
    conn.close()


def scan_and_analyze(root_conn_settings, **kw):
    _, settings, conn = root_conn_settings
    scan_roots(conn, settings)
    return analyze(conn, settings, kw.pop("models", None) or fakes(), **kw)


def frow(conn, rel):
    return conn.execute("SELECT * FROM files WHERE rel_path=?", (rel,)).fetchone()


def count(conn, table, file_id):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE file_id=?", (file_id,)).fetchone()[0]


def committed_rows(conn, kind):
    return conn.execute("SELECT COALESCE(SUM(committed_rows),0) FROM feature_shards WHERE kind=?", (kind,)).fetchone()[0]


def shard_bytes(settings, kind):
    d = settings.data_dir / "features" / kind
    return sum(p.stat().st_size for p in d.glob("*.f16"))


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
    assert committed_rows(conn, "dino") == 4 and committed_rows(conn, "face") == 3
    dino = FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384, read_only=True)
    for r in conn.execute("SELECT dino_shard, dino_row FROM frames"):
        assert np.linalg.norm(dino.get(r[0], r[1])) == pytest.approx(1.0, abs=1e-2)
    facestore = FeatureStore(conn, settings.data_dir / "features" / "face", "face", 512, read_only=True)
    for r in conn.execute("SELECT emb_shard, emb_row FROM faces"):
        assert np.linalg.norm(facestore.get(r[0], r[1])) == pytest.approx(1.0, abs=1e-2)
    assert rep.timings["total_s"] > 0 and rep.timings["decode_frames"] == 4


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


def test_resume_skips_done_files(env):
    root, _, conn = env
    for i in range(4):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    first = scan_and_analyze(env, limit=1)
    assert first.done == 1
    second = scan_and_analyze(env)
    assert second.done == 3
    before = (conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0], committed_rows(conn, "dino"))
    third = scan_and_analyze(env)
    assert third.done == 0
    assert before == (4, 4) == (conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0], committed_rows(conn, "dino"))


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
    _, settings, _ = env
    scan_roots(conn, settings)
    ids = [r["id"] for r in conn.execute("SELECT id FROM files ORDER BY id")]
    rep = analyze(conn, settings, fakes(), file_ids=[ids[2], ids[0]], limit=1)
    assert rep.done == 1 and frow(conn, "i0.jpg")["analysis_state"] == "done"
    assert frow(conn, "i2.jpg")["analysis_state"] == "pending"


def test_changed_file_is_reanalyzed_without_leftover_rows(env):
    root, settings, conn = env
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


def test_crash_mid_file_leaves_no_partial_rows(env, monkeypatch):
    root, settings, conn = env
    for i in range(3):
        make_image(root / f"i{i}.jpg", (640, 480), seed=i)
    real_commit = FeatureStore.commit
    calls = {"n": 0}

    def flaky(self):
        # a dino store commit happens first for each file; fail the second file after its rows are written
        if self._kind == "dino":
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
    assert shard_bytes(settings, "dino") == committed_rows(conn, "dino") * 384 * 2 == 2 * 384 * 2
    assert shard_bytes(settings, "face") == committed_rows(conn, "face") * 512 * 2 == 2 * 512 * 2
    monkeypatch.undo()
    rep2 = analyze(conn, settings, fakes())
    assert rep2.done == 1 and committed_rows(conn, "dino") == 3
    assert shard_bytes(settings, "dino") == 3 * 384 * 2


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
    monkeypatch.undo()
    rep2 = analyze(conn, env[1], fakes())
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
    assert analyze(conn, env[1], fakes()).done == 1


def test_error_classification_of_av_errors():
    assert is_transient(av.error.FileNotFoundError(2, "No such file", "x"))
    assert is_transient(av.error.PermissionError(13, "denied", "x"))
    assert is_transient(ConnectionResetError())
    assert not is_transient(av.error.InvalidDataError(1, "bad", "x"))
    assert not is_transient(ValueError("x"))


def test_thumbnails_created(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (640, 480))
    make_video(root / "v.mp4", seconds=30, fps=10, size=(640, 360), gop=20)
    scan_and_analyze(env)
    ia, iv = frow(conn, "a.jpg")["id"], frow(conn, "v.mp4")["id"]
    pa = settings.data_dir / "thumbs" / str(ia // 1000) / f"{ia}.jpg"
    pv = settings.data_dir / "thumbs" / str(iv // 1000) / f"{iv}.jpg"
    with Image.open(pa) as im:
        assert im.size == (256, 192)
    with Image.open(pv) as im:
        assert im.size == (480, 270)  # 3x3 cells, 160 px wide, 16:9


def test_video_thumbnail_with_fewer_than_nine_frames(env):
    root, settings, conn = env
    make_video(root / "v.mp4", seconds=3, fps=10, size=(320, 240))
    scan_and_analyze(env)
    i = frow(conn, "v.mp4")["id"]
    assert count(conn, "frames", i) == 1
    with Image.open(settings.data_dir / "thumbs" / str(i // 1000) / f"{i}.jpg") as im:
        assert im.size == (480, 360)


def test_keyboard_interrupt_drops_inflight_file_and_resumes(env):
    root, settings, conn = env
    for i in range(6):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)

    class Bomb(FakeDino):
        calls = 0

        def embed(self, batch):
            Bomb.calls += 1
            if Bomb.calls == 4:
                raise KeyboardInterrupt
            return super().embed(batch)

    settings1 = dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, io_threads=1))
    scan_roots(conn, settings1)
    with pytest.raises(KeyboardInterrupt):
        analyze(conn, settings1, Models(FakeFace(), Bomb()))
    states = [r["analysis_state"] for r in conn.execute("SELECT analysis_state FROM files ORDER BY id")]
    n_done = states.count("done")
    assert 0 < n_done < 6 and states.count("pending") == 6 - n_done
    # nothing partial: rows exist only for done files, and feature files hold exactly the committed rows
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == n_done
    assert committed_rows(conn, "dino") == n_done
    assert shard_bytes(settings, "dino") == n_done * 384 * 2
    assert not conn.in_transaction
    rep = analyze(conn, settings1, fakes())
    assert rep.done == 6 - n_done
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == 6
    assert shard_bytes(settings, "dino") == 6 * 384 * 2


def test_bench_appends_to_latest_measure_report(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240))
    reports = settings.data_dir / "reports"
    reports.mkdir(parents=True)
    (reports / "measure-20240101-0000.md").write_text("# old\n", encoding="utf-8")
    (reports / "measure-20240102-0000.md").write_text("# latest\n", encoding="utf-8")
    scan_and_analyze(env, bench=True)
    assert "解析の速度測定" in (reports / "measure-20240102-0000.md").read_text(encoding="utf-8")
    assert "解析の速度測定" not in (reports / "measure-20240101-0000.md").read_text(encoding="utf-8")


def test_bench_creates_bench_report_when_no_measure_report(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240))
    scan_and_analyze(env, bench=True)
    files = list((settings.data_dir / "reports").glob("bench-*.md"))
    assert len(files) == 1 and "MB/s" in files[0].read_text(encoding="utf-8")


def test_real_process_pool_decodes_images_and_videos(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)
    make_video(root / "v.mp4", seconds=3, fps=10, size=(160, 90))
    (root / "bad.jpg").write_bytes(b"not an image")
    pool_settings = dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, decode_workers=2))
    scan_roots(conn, pool_settings)
    rep = analyze(conn, pool_settings, fakes())
    assert (rep.done, rep.errors, rep.retried) == (2, 1, 0)
    assert frow(conn, "bad.jpg")["analysis_state"] == "error"
    assert count(conn, "frames", frow(conn, "v.mp4")["id"]) == 1


@pytest.mark.gpu
def test_analyze_real_models_small_set(env, models_dir):
    from insightface.data import get_image

    from pmm.analysis.models import load_dino, load_face_model

    root, settings, conn = env
    cv2.imwrite(str(root / "faces.jpg"), get_image("t1"))
    make_image(root / "plain.png", (320, 240), seed=3)
    make_video(root / "v.mp4", seconds=10, fps=15, size=(320, 180), gop=30)
    models = Models(face=load_face_model(models_dir), dino=load_dino(models_dir, False))
    scan_roots(conn, settings)
    rep = analyze(conn, settings, models)
    assert (rep.done, rep.errors, rep.retried) == (3, 0, 0)
    f = frow(conn, "faces.jpg")
    assert count(conn, "faces", f["id"]) >= 1
    assert committed_rows(conn, "dino") == 4
    dino = FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384, read_only=True)
    for r in conn.execute("SELECT dino_shard, dino_row FROM frames"):
        assert np.linalg.norm(dino.get(r[0], r[1])) == pytest.approx(1.0, abs=1e-2)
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
    s = dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, decode_workers=3, io_threads=4))
    scan_roots(conn, s)
    rep = analyze(conn, s, fakes())
    assert (rep.done, rep.errors, rep.retried) == (8, 1, 0)
    r = frow(conn, "crash.jpg")
    assert r["analysis_state"] == "error" and "crashed" in r["analysis_error"]
    for i in range(8):
        assert frow(conn, f"ok{i}.jpg")["analysis_state"] == "done"


def test_model_failure_aborts_run_and_leaves_files_pending(env):
    root, settings, conn = env
    for i in range(4):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)

    class BrokenDino(FakeDino):
        calls = 0

        def embed(self, batch):
            BrokenDino.calls += 1
            if BrokenDino.calls == 3:  # call 1 is the start-of-run check on a plain image
                raise RuntimeError("CUDA out of memory")
            return super().embed(batch)

    scan_roots(conn, settings)
    with pytest.raises(pipeline.AnalysisAborted, match="GPU inference failed") as ei:
        analyze(conn, settings, Models(FakeFace(), BrokenDino()))
    assert ei.value.report.done == 1 and ei.value.report.retried == 1
    # Which file is first at the GPU is a race between the decode threads, so only the counts are fixed.
    states = [r["analysis_state"] for r in conn.execute("SELECT analysis_state FROM files")]
    assert sorted(states) == ["done", "pending", "pending", "pending"]
    assert all(r["analysis_error"] is None for r in conn.execute("SELECT analysis_error FROM files"))
    assert conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0] == 1
    assert committed_rows(conn, "dino") == 1 and shard_bytes(settings, "dino") == 384 * 2
    assert not conn.in_transaction
    # the writer lock was released: a fresh run works and finishes the rest
    assert analyze(conn, settings, fakes()).done == 3


def test_thumbnail_failure_is_reported_not_swallowed(env, monkeypatch):
    root, _, conn = env
    make_image(root / "a.jpg", (320, 240))

    def boom(rgb):
        raise ValueError("encoder broke")

    monkeypatch.setattr(pipeline, "image_thumb_jpeg", boom)
    rep = scan_and_analyze(env)
    assert rep.done == 1 and any("thumbnail" in m for m in rep.error_messages)


def test_bench_separates_image_read_from_video_fingerprint(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240))
    make_video(root / "v.mp4", seconds=3, fps=10, size=(160, 90))
    rep = scan_and_analyze(env, bench=True)
    assert "fp_s" in rep.timings and rep.timings["read_mb"] > 0
    text = next((settings.data_dir / "reports").glob("bench-*.md")).read_text(encoding="utf-8")
    assert "動画の指紋" in text


def test_file_that_always_fails_the_model_is_marked_error_on_the_third_run(env):
    from PIL import Image

    root, settings, conn = env
    for i in range(3):
        make_image(root / f"ok{i}.jpg", (320, 240), seed=i)
    Image.new("RGB", (320, 240), (255, 255, 255)).save(root / "poison.png")

    class PoisonDino(FakeDino):
        def embed(self, batch):
            if any(b.mean() > 250 for b in batch):
                raise RuntimeError("CUDA error on this file")
            return super().embed(batch)

    models = Models(FakeFace(), PoisonDino())
    scan_roots(conn, settings)
    for n in (1, 2):
        with pytest.raises(pipeline.AnalysisAborted):
            analyze(conn, settings, models)
        assert frow(conn, "poison.png")["model_failures"] == n
        assert frow(conn, "poison.png")["analysis_state"] == "pending"
    rep = analyze(conn, settings, models)  # third time: no abort, the file is given up on
    p = frow(conn, "poison.png")
    assert p["analysis_state"] == "error" and p["analysis_error"].startswith("model failure ×3")
    assert rep.errors == 1
    assert all(frow(conn, f"ok{i}.jpg")["analysis_state"] == "done" for i in range(3))


def test_gpu_wide_failure_does_not_count_against_the_file(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)

    class DeadDino(FakeDino):
        def embed(self, batch):
            raise RuntimeError("CUDA device lost")

    models = Models(FakeFace(), DeadDino())
    scan_roots(conn, settings)
    for _ in range(pipeline.MAX_MODEL_FAILURES + 1):
        with pytest.raises(pipeline.AnalysisAborted, match="no file is blamed") as ei:
            analyze(conn, settings, models)
        assert ei.value.report is not None
    r = frow(conn, "a.jpg")
    assert r["model_failures"] == 0 and r["analysis_state"] == "pending"
    assert r["analysis_error"] is None
    assert analyze(conn, settings, fakes()).done == 1  # the GPU is back: the file was never at fault


def test_success_clears_earlier_model_failures(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (320, 240), seed=1)
    scan_roots(conn, settings)
    conn.execute("UPDATE files SET model_failures=2")
    conn.commit()
    assert analyze(conn, settings, fakes()).done == 1
    assert frow(conn, "a.jpg")["model_failures"] == 0


def test_file_that_breaks_the_gpu_for_good_is_still_given_up_on(env):
    """A file whose error leaves the GPU unusable for the rest of the process must not block every run."""
    from PIL import Image

    root, settings, conn = env
    Image.new("RGB", (320, 240), (255, 255, 255)).save(root / "poison.png")

    def stuck_models():
        state = {"broken": False}

        class StuckDino(FakeDino):
            def embed(self, batch):
                if state["broken"] or any(b.mean() > 250 for b in batch):
                    state["broken"] = True  # sticky until the process (here: the model object) is renewed
                    raise RuntimeError("CUDA illegal address")
                return super().embed(batch)

        return Models(FakeFace(), StuckDino())

    scan_roots(conn, settings)
    for n in (1, 2):
        with pytest.raises(pipeline.AnalysisAborted):
            analyze(conn, settings, stuck_models())
        assert frow(conn, "poison.png")["model_failures"] == n
    analyze(conn, settings, stuck_models())
    assert frow(conn, "poison.png")["analysis_state"] == "error"


def test_done_sets_analyzed_at(env):
    root, settings, conn = env
    make_image(root / "a.jpg", (640, 480), seed=1)
    scan_roots(conn, settings)
    assert frow(conn, "a.jpg")["analyzed_at"] is None
    analyze(conn, settings, fakes())
    at = frow(conn, "a.jpg")["analyzed_at"]
    from datetime import datetime
    assert at and datetime.fromisoformat(at)  # same precision as move_ops.updated_at (compared as text)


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
    assert any("(will retry)" in m and "locked" in m for m in rep.error_messages)
    states = dict(conn.execute("SELECT rel_path, analysis_state FROM files"))
    assert states == {"a.jpg": "pending", "b.jpg": "done"}
