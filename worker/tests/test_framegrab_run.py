"""`framegrab` (pmm_worker/framegrab/run.py, M4 plan 4.3), carried over from the old pmm's run_framegrab tests: a
made-up video and frames cut from it, with made-up DINOv3 vectors written straight into the DB and the feature store
(make_framegrab.Made). Never real media."""

import json
import shutil
import sqlite3
from pathlib import Path

import cv2
import numpy as np
import pytest
from conftest import run_worker
from make_framegrab import ROOT, Made
from make_media import make_video
from PIL import Image
from pmm_worker import config
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled
from pmm_worker.framegrab import coarse, run
from pmm_worker.media.frames import decode_window
from test_framegrab_fine import FPS, make_grab

FRAMEGRAB = {
    "coarse_top_k": 5,
    "coarse_min_sim": 0.5,
    "fine_min_inliers": 30,
    "fine_min_ncc": 0.9,
    "not_grab_scale": 1.25,
    "gpu_search": False,
}


@pytest.fixture(scope="module")
def clips(tmp_path_factory) -> tuple[Path, Path]:
    d = tmp_path_factory.mktemp("fgclips")
    return (
        make_video(d / "a.mp4", 20, fps=FPS, size=(640, 360), pattern="mandelbrot"),
        make_video(d / "b.mp4", 20, fps=FPS, size=(640, 360), pattern="testsrc2"),
    )


def _frame(path: Path, at: float) -> np.ndarray:
    return min(decode_window(str(path), at - 0.3, at + 0.3), key=lambda x: abs(x[0] - at))[1]


class Env(Made):
    """Made with real files: v.mp4 (frames at 2.5, 7.5, 12.5, 17.5 s, as Made gives them) and its images."""

    def __init__(self, data_dir: Path, root: Path, clips: tuple[Path, Path]):
        super().__init__(data_dir)
        self.closed = False
        self.root = root
        root.mkdir()
        shutil.copyfile(clips[0], root / "v.mp4")
        self.video("v.mp4", n=4)
        self.conn.execute("UPDATE files SET frame_interval_s = 3.0 WHERE id = ?", (self.ids["v.mp4"],))
        self.a, self.b = clips

    def picture(self, name: str, rgb: np.ndarray | None, near: float | None, frame: int = 1) -> int:
        """An image file (`rgb`, or nothing on disk when None) whose vector is `near` alike to frame `frame` of v.mp4
        (like nothing when None)."""
        if rgb is not None:
            Image.fromarray(rgb).save(self.root / name, quality=90)
        return self.image(name, None if near is None else ("v.mp4", frame, near))

    def settings(self, **framegrab) -> config.Settings:
        return config.load(
            {
                "roots": [{"name": ROOT, "path": str(self.root), "kind": "person"}],
                "analysis": {"decode_workers": framegrab.pop("workers", 0), "frame_interval_s": 5.0},
                "framegrab": FRAMEGRAB | framegrab,
            }
        )

    def done(self) -> None:
        if not self.closed:
            super().done()
            self.closed = True
        self.conn.commit()

    def run(self, out, limit: int | None = None, cancel: CancelWatch | None = None, **framegrab) -> dict:
        self.done()
        s = self.settings(**framegrab)
        report = run.framegrab(self.conn, s, self.data_dir, out.emit, cancel or CancelWatch(), False, limit)
        return report.summary(s)

    def matches(self) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute("SELECT * FROM framegrab_matches ORDER BY id").fetchall()

    def checked(self) -> dict[int, tuple]:
        return {r[0]: r[1:] for r in self.conn.execute("SELECT image_id, fp, matched, kind FROM framegrab_checked")}


@pytest.fixture
def env(data_dir: Path, tmp_path: Path, clips) -> Env:
    return Env(data_dir, tmp_path / "R", clips)


def test_a_frame_grab_is_found_and_recorded(env, out):
    i = env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    s = env.run(out)
    assert (s["images"], s["candidates"], s["pairs"], s["processed"], s["matched"]) == (1, 1, 1, 1, 1)
    assert (s["not_grab"], s["nomatch"], s["errors"], s["left"], s["left_pairs"]) == (0, 0, 0, 0, 0)
    assert s["s_per_image"] > 0 and s["s_per_pair"] > 0 and (s["min_sim"], s["k"]) == (0.5, 5)
    (m,) = env.matches()
    assert (m["image_id"], m["video_id"], m["status"]) == (i, env.ids["v.mp4"], "open")
    assert abs(m["pts"] - 7.3) <= 1 / FPS and m["coarse_sim"] == pytest.approx(0.9, abs=1e-3)
    assert m["ncc"] >= 0.9 and m["inliers"] >= 30 and m["scale"] < 1.0 and m["not_grab"] == 0
    assert m["frame_thumb"] == f"thumbs/framegrab/{m['id']}.jpg"
    thumb = env.data_dir / m["frame_thumb"]
    assert thumb.is_file() and max(Image.open(thumb).size) == 256
    assert list(thumb.parent.iterdir()) == [thumb]  # no temporary file left
    assert env.checked() == {i: ("fp-grab.jpg", 1, "dinov3")}
    # second run: nothing to check
    s = env.run(out)
    assert (s["images"], s["processed"]) == (0, 0) and len(env.matches()) == 1


def test_an_enlarged_image_is_marked_not_a_grab(env, out):
    f = _frame(env.a, 7.3)
    env.picture("big.jpg", cv2.resize(f, (f.shape[1] * 2, f.shape[0] * 2), interpolation=cv2.INTER_CUBIC), 0.9)
    s = env.run(out)
    assert (s["matched"], s["not_grab"]) == (1, 1)
    assert env.matches()[0]["not_grab"] == 1


def test_an_alike_image_from_elsewhere_is_checked_once_unless_it_changes(env, out):
    i = env.picture("other.jpg", make_grab(_frame(env.b, 7.3)), 0.9)
    s = env.run(out)
    assert (s["candidates"], s["matched"], s["nomatch"]) == (1, 0, 1)
    assert env.matches() == [] and env.checked() == {i: ("fp-other.jpg", 0, "dinov3")}
    assert env.run(out)["images"] == 0
    env.conn.execute("UPDATE files SET fp = 'fp-new' WHERE id = ?", (i,))  # its content changed
    assert env.run(out)["nomatch"] == 1
    assert env.checked() == {i: ("fp-new", 0, "dinov3")}


def test_a_match_is_looked_for_again_when_the_image_is_overwritten(env, out):
    i = env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    j = env.picture("said.jpg", make_grab(_frame(env.a, 12.3)), 0.9, frame=2)
    env.run(out)
    env.conn.execute("UPDATE framegrab_matches SET status = 'dismissed' WHERE image_id = ?", (j,))
    assert env.run(out)["images"] == 0
    # both are other pictures now
    for n, name in ((i, "grab.jpg"), (j, "said.jpg")):
        Image.fromarray(make_grab(_frame(env.b, 7.3))).save(env.root / name, quality=90)
        env.conn.execute("UPDATE files SET fp = ? WHERE id = ?", (f"new-{name}", n))
    s = env.run(out)
    assert (s["images"], s["matched"], s["nomatch"]) == (2, 0, 2)
    assert [(m["image_id"], m["status"]) for m in env.matches()] == [(j, "dismissed")]
    assert env.run(out)["images"] == 0


def test_the_old_pmms_checks_are_checked_again(env, out):
    i = env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    env.conn.execute(
        "INSERT INTO framegrab_checked (image_id, fp, checked_at, matched, kind) VALUES (?, 'fp-grab.jpg', 't', 0, 'dino')",
        (i,),
    )
    assert env.run(out)["matched"] == 1
    assert env.checked() == {i: ("fp-grab.jpg", 1, "dinov3")}


def test_an_image_without_a_candidate_is_not_recorded(env, out):
    env.picture("far.jpg", make_grab(_frame(env.a, 7.3)), 0.45)  # under coarse_min_sim
    env.picture("nothing.jpg", make_grab(_frame(env.a, 7.3)), None)
    s = env.run(out)
    assert (s["images"], s["candidates"], s["processed"]) == (2, 0, 0)
    assert env.checked() == {}
    # a lower threshold finds it
    s = env.run(out, coarse_min_sim=0.4)
    assert (s["candidates"], s["matched"]) == (1, 1)


def test_an_image_that_cannot_be_read_is_tried_again(env, out):
    env.picture("gone.jpg", None, 0.9)
    (env.root / "bad.jpg").write_bytes(b"not an image")
    env.image("bad.jpg", ("v.mp4", 1, 0.85))
    s = env.run(out)
    assert (s["processed"], s["errors"], s["matched"], s["nomatch"]) == (2, 2, 0, 0)
    assert env.checked() == {} and env.matches() == []
    warns = out.items("warn")
    assert len(warns) == 2 and all(w["retry"] for w in warns)
    assert env.run(out)["processed"] == 2


def test_a_video_that_cannot_be_read_leaves_the_image_open(env, out):
    env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    (env.root / "v.mp4").unlink()
    s = env.run(out)
    assert (s["errors"], s["nomatch"]) == (1, 0) and env.checked() == {}


def test_limit_checks_the_most_alike_first(env, out):
    low = env.picture("low.jpg", make_grab(_frame(env.a, 7.3)), 0.8)
    high = env.picture("high.jpg", make_grab(_frame(env.a, 12.3)), 0.95, frame=2)
    s = env.run(out, limit=1)
    assert (s["candidates"], s["processed"], s["left"], s["left_pairs"]) == (2, 1, 1, 1)
    assert [m["image_id"] for m in env.matches()] == [high]
    s = env.run(out, limit=1)
    assert (s["candidates"], s["processed"], s["left"]) == (1, 1, 0)
    assert [m["image_id"] for m in env.matches()] == [high, low]


def test_cancel_keeps_what_was_written(env, out):
    env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        env.run(out, cancel=cancel)
    assert env.matches() == [] and env.checked() == {}


def test_cancel_stops_between_images(env, out, monkeypatch):
    env.picture("a.jpg", make_grab(_frame(env.a, 7.3)), 0.95)
    env.picture("b.jpg", make_grab(_frame(env.a, 12.3)), 0.9, frame=2)
    cancel = CancelWatch()
    real = run.store_match

    def store_then_cancel(*a, **k):
        cancel.cancel()
        return real(*a, **k)

    monkeypatch.setattr(run, "store_match", store_then_cancel)
    with pytest.raises(Cancelled):
        env.run(out, cancel=cancel)
    assert len(env.matches()) == 1 and len(env.checked()) == 1  # the first image whole, the second not begun


def test_a_thumbnail_that_cannot_be_written_rolls_the_image_back(env, out, monkeypatch):
    env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)

    def fail(*a):
        raise OSError("disk full")

    monkeypatch.setattr(run, "_write_thumb", fail)
    s = env.run(out)
    assert (s["errors"], s["matched"]) == (1, 0)
    assert env.matches() == [] and env.checked() == {}
    assert "disk full" in out.items("warn")[0]["message"]


def test_an_image_that_changed_while_it_was_checked_is_not_recorded(env, out, monkeypatch):
    i = env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    real = run.check_image

    def check_then_rescan(job):
        res = real(job)
        env.conn.execute("UPDATE files SET fp = 'fp-rescanned' WHERE id = ?", (i,))  # a scan saw new content
        return res

    monkeypatch.setattr(run, "check_image", check_then_rescan)
    s = env.run(out)
    assert (s["processed"], s["skipped"], s["matched"], s["errors"]) == (1, 1, 0, 0)
    assert env.matches() == [] and env.checked() == {}
    assert not (env.data_dir / "thumbs" / "framegrab").exists() or not any(
        (env.data_dir / "thumbs" / "framegrab").iterdir()
    )


def test_a_database_error_stops_the_run(env, out, monkeypatch):
    env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(run, "store_match", locked)
    with pytest.raises(sqlite3.OperationalError):
        env.run(out)


def test_a_root_that_is_not_in_the_settings_is_an_error(env, out):
    env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    env.conn.execute("UPDATE files SET root = 'elsewhere' WHERE rel_path = 'grab.jpg'")
    s = env.run(out)
    assert (s["processed"], s["errors"], s["left"]) == (1, 1, 0) and env.checked() == {}


def test_the_process_pool_finds_the_same(env, out):
    env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    env.picture("other.jpg", make_grab(_frame(env.b, 7.3)), 0.9)
    s = env.run(out, workers=2)
    assert (s["matched"], s["nomatch"], s["errors"]) == (1, 1, 0)


def test_the_command(protocol, env):
    i = env.picture("grab.jpg", make_grab(_frame(env.a, 7.3)), 0.9)
    env.done()
    (env.data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = '{ROOT}'\npath = '{env.root.as_posix()}'\nkind = 'person'\n"
        "[analysis]\ndecode_workers = 0\n[framegrab]\ncoarse_min_sim = 0.5\n",
        encoding="utf-8",
    )
    code, lines, err = run_worker(protocol, "framegrab", "--data-dir", env.data_dir, "--cpu", "--limit", "5")
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    assert (result["matched"], result["processed"]) == (1, 1)
    assert [r[0] for r in env.conn.execute("SELECT image_id FROM framegrab_matches")] == [i]
    (args, summary) = env.conn.execute(
        "SELECT args_json, summary_json FROM worker_runs WHERE command = 'framegrab'"
    ).fetchone()
    assert json.loads(args)["limit"] == 5
    assert json.loads(summary)["matched"] == 1


def test_the_images_to_check(data_dir):
    made = Made(data_dir)
    made.video("v.mp4")
    made.image("new.jpg")
    made.image("matched.jpg", ("v.mp4", 2, 0.97))
    made.match("matched.jpg", "v.mp4", "dismissed")
    made.image("no vector.jpg", vector=False)
    made.image("checked.jpg")
    made.checked("checked.jpg", "dinov3")
    made.image("by the old pmm.jpg")
    made.checked("by the old pmm.jpg", "dino")  # with DINOv2: checked again
    made.image("changed since.jpg")
    made.checked("changed since.jpg", "dinov3", "fp-before")
    made.done()
    want = [made.ids[n] for n in ("new.jpg", "by the old pmm.jpg", "changed since.jpg")]
    assert coarse.images_to_check(made.conn) == want
    made.conn.close()
