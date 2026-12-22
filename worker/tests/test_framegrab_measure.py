"""framegrab --measure (M4 plan 4.2): made-up files with made-up DINOv3 vectors written straight into the DB and the
feature store (no pictures, no videos, no models). Each image's likeness to a frame is set exactly: the image is the
frame turned by a known angle away from it."""

import json
import math
from pathlib import Path

import numpy as np
import pytest
from conftest import run_worker
from pmm_worker import config, db
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import KIND_DIMS
from pmm_worker.errors import Cancelled
from pmm_worker.framegrab import coarse, measure

DIM = KIND_DIMS["dinov3"]
ROOT = "R"


class Made:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.conn = db.open_db(data_dir)
        self.store = FeatureStore(self.conn, data_dir / "features" / "dinov3", "dinov3", DIM)
        self.rng = np.random.default_rng(3)
        self.frames: dict[str, list[np.ndarray]] = {}
        self.ids: dict[str, int] = {}

    def file(self, name: str, kind: str, fp: str | None, present: int = 1) -> int:
        fid = self.conn.execute(
            "INSERT INTO files (root, rel_path, kind, fp, present, analysis_state) VALUES (?, ?, ?, ?, ?, 'done')",
            (ROOT, name, kind, fp, present),
        ).lastrowid
        self.ids[name] = fid
        return fid

    def frame(self, fid: int, idx: int, vec: np.ndarray | None) -> None:
        frame = self.conn.execute(
            "INSERT INTO frames (file_id, idx, pts) VALUES (?, ?, ?)", (fid, idx, 5.0 * idx + 2.5)
        ).lastrowid
        if vec is not None:
            ((shard, row),) = self.store.append(vec[None].astype(np.float32))
            self.conn.execute("INSERT INTO frame_vecs VALUES (?, 'dinov3', ?, ?)", (frame, shard, row))

    def unit(self) -> np.ndarray:
        v = self.rng.standard_normal(DIM)
        return v / np.linalg.norm(v)

    def video(self, name: str, n: int = 5, same_as: str | None = None, vectors: bool = True, present: int = 1) -> None:
        fid = self.file(name, "video", f"fp-{same_as or name}", present)
        self.frames[name] = self.frames[same_as] if same_as else [self.unit() for _ in range(n)]
        for i, v in enumerate(self.frames[name]):
            self.frame(fid, i, v if vectors else None)

    def image(self, name: str, near: tuple[str, int, float] | None = None, vector: bool = True) -> int:
        """An image as alike as near[2] to frame near[1] of video near[0] (else like nothing)."""
        fid = self.file(name, "image", f"fp-{name}")
        if near is None:
            vec = self.unit()
        else:
            f = self.frames[near[0]][near[1]]
            n = self.unit()
            n -= (n @ f) * f
            n /= np.linalg.norm(n)
            vec = near[2] * f + math.sqrt(1 - near[2] ** 2) * n
        self.frame(fid, 0, vec if vector else None)
        return fid

    def match(self, image: str, video: str, status: str = "open") -> None:
        self.conn.execute(
            "INSERT INTO framegrab_matches (image_id, video_id, pts, status) VALUES (?, ?, 0, ?)",
            (self.ids[image], self.ids[video], status),
        )

    def checked(self, image: str, kind: str, fp: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO framegrab_checked (image_id, fp, checked_at, matched, kind) VALUES (?, ?, 't', 0, ?)",
            (self.ids[image], fp or f"fp-{image}", kind),
        )

    def done(self) -> None:
        self.store.commit()
        self.store.close()
        self.conn.commit()


@pytest.fixture
def made(data_dir: Path) -> Made:
    m = Made(data_dir)
    m.video("v1.mp4")
    m.video("v2.mp4")
    m.video("v1 copy.mp4", same_as="v1.mp4")  # the same content: as good as v1 for v1's matches
    m.video("v3.mp4", vectors=False)  # without its vectors
    m.video("gone.mp4", present=0)
    # known matches
    m.image("i1.jpg", ("v1.mp4", 2, 0.97))
    m.match("i1.jpg", "v1.mp4")
    m.image("i2.jpg", ("v2.mp4", 0, 0.605))
    m.match("i2.jpg", "v2.mp4", "dismissed")
    m.image("i3.jpg", ("v1.mp4", 0, 0.9))
    m.match("i3.jpg", "v3.mp4")  # its video has no vectors: left out
    m.image("i4.jpg", vector=False)
    m.match("i4.jpg", "v1.mp4")  # no vector of its own: left out
    m.image("i5.jpg", ("v1.mp4", 1, 0.9))
    m.match("i5.jpg", "gone.mp4")  # the video is gone: not counted at all
    # images to check
    m.image("t1.jpg", ("v2.mp4", 3, 0.905))
    m.image("t2.jpg")
    m.image("t3.jpg", ("v2.mp4", 1, 0.9))
    m.checked("t3.jpg", "dinov3")  # checked with DINOv3 as it is: skipped
    m.image("t4.jpg", ("v1.mp4", 1, 0.705))
    m.checked("t4.jpg", "dino")  # the old pmm's check: checked again
    m.image("t6.jpg")
    m.checked("t6.jpg", "dinov3", "fp-before")  # changed since
    m.done()
    return m


def settings(**framegrab) -> config.Settings:
    return config.load({"roots": [{"name": ROOT, "path": "C:\\pmm-test\\r", "kind": "person"}], "framegrab": framegrab})


def run(made: Made, out, use_gpu: bool = False, **framegrab) -> dict:
    return measure.measure(made.conn, settings(**framegrab), made.data_dir, out.emit, CancelWatch(), use_gpu=use_gpu)


def test_the_known_matches_are_found_down_to_their_likeness(made, out):
    s = run(made, out)
    assert (s["k"], s["wide"], s["current"]) == (5, 20, 0.5)
    t = s["thresholds"]
    assert t[0] == 0.3 and t[-1] == 0.95 and len(t) == 14
    known = s["known"]
    assert (known["pairs"], known["excluded"]) == (2, 2)
    want = [2 if x <= 0.6 else 1 for x in t]  # i1 at 0.97, i2 at 0.605
    assert known["found"] == want and known["found_wide"] == want
    assert known["lowest"] == {"0.99": 0.6, "0.95": 0.6}


def test_the_images_to_check_and_what_the_fine_step_would_read(made, out):
    assert sorted(coarse.images_to_check(made.conn)) == sorted(
        made.ids[n] for n in ("t1.jpg", "t2.jpg", "t4.jpg", "t6.jpg")
    )
    s = run(made, out)["to_check"]
    t = list(measure.THRESHOLDS)
    assert (s["images"], s["videos"]) == (4, 3)
    # t1: v2 at 0.905; t4: v1 and its copy at 0.705 (the copy is a pair of its own, as the fine step would see it)
    assert s["with_candidates"] == [2 if x <= 0.7 else 1 if x <= 0.9 else 0 for x in t]
    assert s["pairs"] == [3 if x <= 0.7 else 1 if x <= 0.9 else 0 for x in t]


def test_a_small_k_misses_what_a_wide_one_finds(tmp_path, out):
    data_dir = tmp_path / "other"
    data_dir.mkdir()
    db.create_db(data_dir / db.DB_NAME).close()
    m = Made(data_dir)
    m.video("a.mp4")
    m.video("b.mp4")
    # the image is a frame of b, but looks more like a frame of a (0.91) than its own (0.41)
    fid = m.file("x.jpg", "image", "fp-x")
    v = 0.9 * m.frames["a.mp4"][0] + 0.4 * m.frames["b.mp4"][0]
    m.frame(fid, 0, v / np.linalg.norm(v))
    m.match("x.jpg", "b.mp4")
    m.done()
    s = run(m, out, coarse_top_k=1)
    assert s["known"]["pairs"] == 1
    assert s["known"]["found"][0] == 0 and s["known"]["found_wide"][0] == 1  # at 0.30
    assert s["known"]["lowest"] == {"0.99": None, "0.95": None}


def test_lowest_for():
    assert measure.lowest_for([], 0.99) is None
    assert measure.lowest_for([0.9, -math.inf], 0.99) is None
    assert measure.lowest_for([0.9, -math.inf], 0.5) == 0.9
    assert measure.lowest_for([0.919, 0.8, 0.7, 0.6], 0.75) == 0.7


def test_gpu_and_cpu_count_the_same(made, out):
    pytest.importorskip("onnx")
    cpu = run(made, out)
    gpu = run(made, out, use_gpu=True)  # falls back to numpy without a GPU: the same either way
    assert gpu == cpu


def test_cancel_stops_it(made, out):
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        measure.measure(made.conn, settings(), made.data_dir, out.emit, cancel, use_gpu=False)


def test_the_command_writes_only_its_run(protocol, made):
    tables = [r[0] for r in made.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]

    def rows() -> dict[str, list]:
        return {t: made.conn.execute(f"SELECT * FROM {t}").fetchall() for t in tables if t != "worker_runs"}

    before = rows()
    (made.data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = '{ROOT}'\npath = 'C:\\\\pmm-test\\\\r'\nkind = 'person'\n", encoding="utf-8"
    )
    code, lines, err = run_worker(protocol, "framegrab", "--data-dir", made.data_dir, "--measure", "--cpu")
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    assert result["known"]["pairs"] == 2 and result["to_check"]["images"] == 4
    assert rows() == before
    (summary,) = made.conn.execute("SELECT summary_json FROM worker_runs WHERE command='framegrab'").fetchone()
    assert json.loads(summary)["known"] == result["known"]


def test_nothing_known_and_nothing_to_check(data_dir, out):
    m = Made(data_dir)
    m.done()
    s = run(m, out)
    assert s["known"] == {
        "pairs": 0,
        "excluded": 0,
        "found": [0] * 14,
        "found_wide": [0] * 14,
        "lowest": {"0.99": None, "0.95": None},
    }
    assert s["to_check"] == {"images": 0, "videos": 0, "with_candidates": [0] * 14, "pairs": [0] * 14}


def test_content_groups_link_by_either_key():
    got = measure.content_groups(
        {1: ("a", None), 2: ("a", "x"), 3: (None, "x"), 4: ("b", None), 5: (None, None), 6: (None, None)}
    )
    assert got[1] == got[2] == got[3]
    assert len({got[1], got[4], got[5], got[6]}) == 4
