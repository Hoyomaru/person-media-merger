from __future__ import annotations

import dataclasses
import io
import json
import shutil
import sqlite3
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

import pmm.framegrab.fine as fine
from pmm.analysis.store import FeatureStore
from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.framegrab.fine import FineResult, match_candidate, run_framegrab
from pmm.fs.fingerprint import full_hash
from pmm.media.frames import decode_window
from pmm.move.planner import plan_retreat
from tests.fixtures.make_media import make_video
from tests.test_framegrab_coarse import DIM, near, unit

FPS = 30


@pytest.fixture(scope="module")
def vid(tmp_path_factory) -> str:
    d = tmp_path_factory.mktemp("fgvid")
    return str(make_video(d / "a.mp4", 20, fps=FPS, size=(640, 360), pattern="mandelbrot"))


@pytest.fixture(scope="module")
def other_vid(tmp_path_factory) -> str:
    d = tmp_path_factory.mktemp("fgvid2")
    return str(make_video(d / "b.mp4", 20, fps=FPS, size=(640, 360), pattern="testsrc2"))


@pytest.fixture(scope="module")
def frame(vid) -> np.ndarray:
    pts, rgb = min(decode_window(vid, 7.0, 7.6), key=lambda x: abs(x[0] - 7.3))
    assert abs(pts - 7.3) < 1 / FPS
    return rgb


def jpeg_roundtrip(rgb: np.ndarray, q: int = 40) -> np.ndarray:
    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, "JPEG", quality=q)
    return np.asarray(Image.open(io.BytesIO(buf.getvalue())).convert("RGB"))


def make_grab(frame: np.ndarray) -> np.ndarray:
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (round(w * 0.6), round(h * 0.6)), interpolation=cv2.INTER_AREA)
    sw = small.shape[1]
    cut = round(sw * 0.05)
    cropped = small[:, cut : sw - cut]
    bar = np.zeros((40, cropped.shape[1], 3), np.uint8)
    return jpeg_roundtrip(np.concatenate([bar, cropped, bar], axis=0), 40)


def test_match_resized_cropped_letterboxed_jpeg(vid, frame):
    r = match_candidate(make_grab(frame), vid, 7.0, 3.0, default_settings([]))
    assert isinstance(r, FineResult)
    assert abs(r.pts - 7.3) <= 1 / FPS
    assert not r.not_grab and r.scale < 1.0
    assert r.ncc >= 0.9 and r.inliers >= 30
    assert r.frame_rgb.shape == frame.shape


def test_upscaled_image_flagged_not_grab(vid, frame):
    h, w = frame.shape[:2]
    big = cv2.resize(frame, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)
    r = match_candidate(big, vid, 7.3, 3.0, default_settings([]))
    assert r is not None and r.not_grab and r.scale > 1.25


def test_scale_is_relative_to_original_resolution(vid, frame):
    """A 4x image is downscaled to <=1280 for matching; the scale must still be judged in original pixels."""
    h, w = frame.shape[:2]
    huge = cv2.resize(frame, (w * 4, h * 4), interpolation=cv2.INTER_CUBIC)  # 2560x1440 -> matched at 1280x720 (2x)
    r = match_candidate(huge, vid, 7.3, 3.0, default_settings([]))
    assert r is not None and r.not_grab
    assert 3.0 < r.scale < 5.0  # ~4.0, not the ~2.0 seen after the matching downscale


def test_scale_with_prescaled_image(vid, frame):
    h, w = frame.shape[:2]
    huge = cv2.resize(frame, (w * 4, h * 4), interpolation=cv2.INTER_CUBIC)
    small = cv2.resize(huge, (w * 2, h * 2), interpolation=cv2.INTER_AREA)
    r = match_candidate(small, vid, 7.3, 3.0, default_settings([]), image_scale=2.0)
    assert r is not None and r.not_grab and 3.0 < r.scale < 5.0


def test_different_video_no_match(other_vid, frame):
    assert match_candidate(make_grab(frame), other_vid, 7.3, 3.0, default_settings([])) is None


def test_degenerate_inputs_give_no_match(vid):
    flat = np.full((200, 300, 3), 128, np.uint8)
    assert match_candidate(flat, vid, 7.3, 1.0, default_settings([])) is None


def test_window_only_decodes_near_pts(vid, frame, monkeypatch):
    seen: list[float] = []
    real = fine.decode_window

    def spy(path, start, end):
        for pts, rgb in real(path, start, end):
            seen.append(pts)
            yield pts, rgb

    monkeypatch.setattr(fine, "decode_window", spy)
    assert match_candidate(make_grab(frame), vid, 7.3, 2.0, default_settings([])) is not None
    assert seen and all(5.3 - 1e-6 <= p <= 9.3 + 1e-6 for p in seen)


# ---------------------------------------------------------------- run_framegrab

class Env:
    def __init__(self, tmp_path: Path, workers: int = 0):
        self.root = tmp_path / "R"
        self.root.mkdir()
        s = default_settings([Root("R", str(self.root), "unsorted")])
        self.settings = dataclasses.replace(
            s, data_dir=tmp_path / "data", analysis=dataclasses.replace(s.analysis, decode_workers=workers)
        )
        self.conn = open_db(self.settings.data_dir / "pmm.sqlite")
        self.root_dir = self.settings.data_dir / "features" / "dino"
        self.store = FeatureStore(self.conn, self.root_dir, "dino", DIM, shard_rows=4)

    def add(self, kind: str, rel: str, vecs, pts=None, interval=None, w=None, h=None) -> int:
        fid = self.conn.execute(
            "INSERT INTO files(root, rel_path, kind, analysis_state, present, frame_interval_s, width, height) "
            "VALUES ('R', ?, ?, 'done', 1, ?, ?, ?)", (rel, kind, interval, w, h),
        ).lastrowid
        locs = self.store.append(np.asarray(vecs, np.float32).reshape(-1, DIM))
        for i, (s, r) in enumerate(locs):
            self.conn.execute(
                "INSERT INTO frames(file_id, idx, pts, dino_shard, dino_row) VALUES (?,?,?,?,?)",
                (fid, i, None if pts is None else pts[i], s, r),
            )
        return fid

    def run(self) -> int:
        self.store.commit()
        self.conn.commit()
        ro = FeatureStore(self.conn, self.root_dir, "dino", DIM, read_only=True)
        self.stats: dict = {}
        return run_framegrab(self.conn, self.settings, ro, self.stats)


def setup_case(tmp_path, vid, frame, workers=0):
    e = Env(tmp_path, workers)
    shutil.copyfile(vid, e.root / "a.mp4")
    Image.fromarray(make_grab(frame)).save(e.root / "grab.jpg", quality=90)
    (e.root / "bad.jpg").write_bytes(b"not an image")
    q = unit(1)[0]
    v = e.add("video", "a.mp4", [near(q, 0.9, 5), unit(2)[0]], pts=[7.0, 12.0], interval=3.0, w=640, h=360)
    i = e.add("image", "grab.jpg", [q], w=1000, h=500)
    return e, v, i


def test_run_framegrab_creates_groups_and_thumbs(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame)
    assert e.run() == 1
    rows = e.conn.execute("SELECT * FROM framegrab_matches").fetchall()
    assert len(rows) == 1
    m = rows[0]
    assert (m["image_id"], m["video_id"]) == (i, v)
    assert abs(m["pts"] - 7.3) <= 1 / FPS and m["not_grab"] == 0
    assert m["coarse_sim"] == pytest.approx(0.9, abs=1e-3)
    assert m["ncc"] >= 0.9 and m["inliers"] >= 30
    assert m["frame_thumb"] == f"thumbs/framegrab/{m['id']}.jpg"
    thumb = e.settings.data_dir / "thumbs" / "framegrab" / f"{m['id']}.jpg"
    assert thumb.is_file() and max(Image.open(thumb).size) == 256
    g = e.conn.execute("SELECT * FROM dup_groups WHERE id=?", (m["group_id"],)).fetchone()
    assert g["kind"] == "framegrab" and g["status"] == "open"
    roles = {r["file_id"]: r["role"] for r in e.conn.execute("SELECT * FROM dup_members WHERE group_id=?", (g["id"],))}
    assert roles == {i: "retreat", v: "keep"}
    detail = json.loads(
        e.conn.execute("SELECT detail FROM dup_members WHERE group_id=? AND file_id=?", (g["id"], i)).fetchone()[0]
    )
    assert detail["not_grab"] is False and detail["ncc"] == pytest.approx(m["ncc"]) and "pts" in detail
    assert (detail["image_width"], detail["video_width"]) == (1000, 640)
    # second run: the matched image is not a query any more
    assert e.run() == 0
    assert e.conn.execute("SELECT COUNT(*) FROM dup_groups").fetchone()[0] == 1


def test_run_framegrab_not_grab_is_undecided(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame)
    h, w = frame.shape[:2]
    Image.fromarray(cv2.resize(frame, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)).save(
        e.root / "grab.jpg", quality=95
    )
    assert e.run() == 1
    assert e.conn.execute("SELECT not_grab FROM framegrab_matches").fetchone()[0] == 1
    roles = {r["file_id"]: r["role"] for r in e.conn.execute("SELECT * FROM dup_members")}
    assert roles == {i: "undecided", v: "keep"}


def test_run_framegrab_counts_unreadable_and_skips_without_record(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame)
    e.add("image", "bad.jpg", [near(unit(1)[0], 0.95, 9)], w=10, h=10)  # undecodable content
    e.add("image", "gone.jpg", [near(unit(1)[0], 0.96, 10)], w=10, h=10)  # missing file -> OSError
    assert e.run() == 1
    assert {r[0] for r in e.conn.execute("SELECT image_id FROM framegrab_matches")} == {i}
    assert e.stats == {"candidates": 3, "matched": 1, "not_grab": 0, "errors": 2, "processed": 3}


def test_run_framegrab_real_pool(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame, workers=2)
    assert e.run() == 1


def test_framegrab_retreat_goes_to_framegrab_dir(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame)
    e.conn.execute("UPDATE files SET fp=? WHERE id=?", (full_hash(str(e.root / "grab.jpg")), i))
    assert e.run() == 1
    gid = e.conn.execute("SELECT group_id FROM framegrab_matches").fetchone()[0]
    e.conn.execute("UPDATE dup_groups SET status='decided' WHERE id=?", (gid,))
    e.conn.commit()
    batch = plan_retreat(e.conn, e.settings, [gid], "framegrab_retreat")
    op = e.conn.execute("SELECT * FROM move_ops WHERE batch_id=?", (batch,)).fetchone()
    assert op["file_id"] == i and op["dst"] == str(e.root / "_フレーム切り抜き退避" / "grab.jpg")


def test_framegrab_cli_smoke(tmp_path, vid, frame, capsys):
    from pmm.cli import main

    e, v, i = setup_case(tmp_path, vid, frame)
    e.store.commit()
    e.conn.commit()
    e.store.close()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "data_dir = '" + str(e.settings.data_dir) + "'\n[[roots]]\nname = 'R'\npath = '" + str(e.root)
        + "'\nkind = 'unsorted'\n[analysis]\ndecode_workers = 0\n",
        encoding="utf-8",
    )
    assert main(["framegrab", "--config", str(cfg)]) == 0
    assert "candidates=1 matched=1 not_grab=0 errors=0" in capsys.readouterr().out


def test_refinement_runs_at_reduced_size(vid, frame, monkeypatch):
    sizes = []
    real = fine._features
    monkeypatch.setattr(fine, "_features", lambda g: (sizes.append(max(g.shape[:2])), real(g))[1])
    r = match_candidate(make_grab(frame), vid, 7.3, 3.0, default_settings([]))
    assert r is not None and abs(r.pts - 7.3) <= 1 / FPS
    # image + 3 top frames + the winner at full size; the ~31 neighbours are matched at <= REFINE_SIDE
    assert sum(1 for z in sizes if z > fine.REFINE_SIDE) <= 1 + fine.TOP_FRAMES + 1
    assert sum(1 for z in sizes if z <= fine.REFINE_SIDE) >= 1


def test_video_frames_are_downscaled_and_scale_folded_in(tmp_path, monkeypatch):
    big = make_video(tmp_path / "big.mp4", 3, fps=10, size=(1920, 1080), pattern="mandelbrot")
    f1 = min(decode_window(str(big), 1.0, 1.3), key=lambda x: abs(x[0] - 1.0))[1]
    seen = []
    real = fine._features
    monkeypatch.setattr(fine, "_features", lambda g: (seen.append(max(g.shape[:2])), real(g))[1])
    small = cv2.resize(f1, (960, 540), interpolation=cv2.INTER_AREA)
    r = match_candidate(small, str(big), 1.0, 0.5, default_settings([]))
    assert r is not None and max(seen) <= 1280
    assert 0.4 < r.scale < 0.6 and not r.not_grab  # 960/1920 although the video was matched at 1280 wide


def test_run_framegrab_survives_per_image_failure(tmp_path, vid, frame, monkeypatch):
    e, v, i = setup_case(tmp_path, vid, frame)

    def boom(rgb):
        raise MemoryError("boom")

    monkeypatch.setattr(fine, "image_thumb_jpeg", boom)
    assert e.run() == 0
    assert e.stats["errors"] == 1
    assert e.conn.execute("SELECT COUNT(*) FROM framegrab_matches").fetchone()[0] == 0


def test_run_framegrab_stops_on_locked_database(tmp_path, vid, frame, monkeypatch):
    e, v, i = setup_case(tmp_path, vid, frame)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(fine, "_store_match", locked)
    with pytest.raises(RuntimeError, match="database"):
        e.run()


def test_checked_images_are_not_candidates_again_unless_changed(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame)
    # an image whose frame does not match the video: a candidate by DINO only
    Image.fromarray(np.full((200, 300, 3), 90, np.uint8)).save(e.root / "flat.jpg")
    flat = e.add("image", "flat.jpg", [near(unit(1)[0], 0.9, 11)], w=300, h=200)
    e.conn.execute("UPDATE files SET fp='fp-1' WHERE id=?", (flat,))
    assert e.run() == 1
    assert e.stats["candidates"] == 2
    rows = {r["image_id"]: r for r in e.conn.execute("SELECT * FROM framegrab_checked")}
    assert set(rows) == {i, flat} and rows[i]["matched"] == 1 and rows[flat]["matched"] == 0
    assert rows[flat]["fp"] == "fp-1" and rows[flat]["checked_at"]
    assert e.run() == 0 and e.stats["candidates"] == 0  # nothing is looked at twice
    e.conn.execute("UPDATE files SET fp='fp-2' WHERE id=?", (flat,))  # the file changed
    e.run()
    assert e.stats["candidates"] == 1
    assert e.conn.execute("SELECT fp FROM framegrab_checked WHERE image_id=?", (flat,)).fetchone()[0] == "fp-2"


def test_read_errors_are_not_recorded_as_checked(tmp_path, vid, frame):
    e, v, i = setup_case(tmp_path, vid, frame)
    e.add("image", "gone.jpg", [near(unit(1)[0], 0.96, 10)], w=10, h=10)
    e.run()
    assert {r[0] for r in e.conn.execute("SELECT image_id FROM framegrab_checked")} == {i}
    e.run()
    assert e.stats["candidates"] == 1  # the unreadable one is retried


def test_progress_callback_and_bounded_pool(tmp_path, vid, frame, monkeypatch):
    # the pool's bound is tests/test_pool.py's; here the run with workers, without spawning (test_run_framegrab_real_pool)
    import pmm.pool
    from tests.pool_fixtures import BreakingPools

    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", BreakingPools(lambda job: False))
    e, v, i = setup_case(tmp_path, vid, frame, workers=2)
    seen = []
    e.store.commit()
    e.conn.commit()
    ro = FeatureStore(e.conn, e.root_dir, "dino", DIM, read_only=True)
    assert run_framegrab(e.conn, e.settings, ro, {}, lambda st, el: seen.append((st["processed"], el >= 0))) == 1
    assert seen == [(1, True)]


def test_database_error_cancels_pool_and_cli_prints_clean_message(tmp_path, vid, frame, monkeypatch, capsys):
    import pmm.pool
    from pmm.cli import main
    from tests.pool_fixtures import BreakingPools

    pools = BreakingPools(lambda job: False)  # inline: cancelling a real pool is tests/test_pool.py's
    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", pools)
    e, v, i = setup_case(tmp_path, vid, frame, workers=2)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(fine, "_store_match", locked)
    with pytest.raises(fine.FramegrabDatabaseError):
        e.run()
    e.store.close()
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"data_dir = '{e.settings.data_dir}'"+chr(10)+"[[roots]]"+chr(10)+"name = 'R'"+chr(10)+f"path = '{e.root}'"+chr(10)+"kind = 'unsorted'"+chr(10)+"[analysis]"+chr(10)+"decode_workers = 0"+chr(10),
        encoding="utf-8",
    )
    assert main(["framegrab", "--config", str(cfg)]) == 1
    out = capsys.readouterr()
    assert "止まりました: database error" in out.out and "Traceback" not in out.out + out.err


def test_a_worker_that_dies_does_not_stop_the_run(tmp_path, vid, frame, monkeypatch):
    """A decoder crash or out-of-memory kill takes down the worker and, with it, the pool. The run goes on in a
    fresh pool: the other images are still checked and nothing escapes (it used to stop pmm framegrab for good,
    at the same image every run)."""
    import pmm.pool
    from tests.pool_fixtures import BreakingPools

    e, v, i = setup_case(tmp_path, vid, frame, workers=2)
    crasher = e.add("image", "bad.jpg", [near(unit(1)[0], 0.95, 9)], w=10, h=10)
    e.add("image", "gone.jpg", [near(unit(1)[0], 0.96, 10)], w=10, h=10)
    pools = BreakingPools(lambda job: job[0] == crasher)
    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", pools)
    assert e.run() == 1
    assert {r[0] for r in e.conn.execute("SELECT image_id FROM framegrab_matches")} == {i}
    assert e.stats["processed"] == 3 and e.stats["errors"] == 2
