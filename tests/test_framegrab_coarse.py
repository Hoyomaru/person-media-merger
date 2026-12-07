from __future__ import annotations

import dataclasses
import subprocess

import cv2
import numpy as np
import pytest

from pmm.analysis.pipeline import Models, analyze
from pmm.analysis.store import FeatureStore
from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.framegrab.coarse import Candidate, find_candidates
from pmm.scan.scanner import scan_roots
from tests.fixtures.make_media import make_video

DIM = 384


def unit(seed: int, n: int = 1) -> np.ndarray:
    v = np.random.default_rng(seed).normal(size=(n, DIM)).astype(np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


def near(base: np.ndarray, sim: float, seed: int) -> np.ndarray:
    """A unit vector whose dot product with `base` (unit) is `sim`."""
    r = np.random.default_rng(seed).normal(size=DIM).astype(np.float32)
    r -= (r @ base) * base
    r /= np.linalg.norm(r)
    return (sim * base + np.sqrt(1 - sim**2) * r).astype(np.float32)


def _cuda() -> bool:
    import onnxruntime as ort

    from pmm.analysis.models import preload_cuda

    preload_cuda()
    return "CUDAExecutionProvider" in ort.get_available_providers()


class Env:
    def __init__(self, tmp_path, shard_rows=4, gpu=False):
        self.settings = default_settings([Root("R", str(tmp_path), "unsorted")])
        self.settings = dataclasses.replace(self.settings, dup=dataclasses.replace(self.settings.dup, gpu_search=gpu))
        self.conn = open_db(tmp_path / "pmm.sqlite")
        self.root_dir = tmp_path / "features" / "dino"
        self.store = FeatureStore(self.conn, self.root_dir, "dino", DIM, shard_rows=shard_rows)
        self.n = 0

    def add_file(self, kind, vecs, pts=None, state="done", present=1, interval=None):
        self.n += 1
        fid = self.conn.execute(
            "INSERT INTO files(root, rel_path, kind, analysis_state, present, frame_interval_s) VALUES ('R', ?, ?, ?, ?, ?)",
            (f"f{self.n}", kind, state, present, interval),
        ).lastrowid
        locs = self.store.append(np.asarray(vecs, np.float32).reshape(-1, DIM))
        for i, (s, r) in enumerate(locs):
            self.conn.execute(
                "INSERT INTO frames(file_id, idx, pts, dino_shard, dino_row) VALUES (?,?,?,?,?)",
                (fid, i, None if pts is None else pts[i], s, r),
            )
        return fid

    def group(self, kind, members, status="open"):
        gid = self.conn.execute("INSERT INTO dup_groups(kind, status) VALUES (?, ?)", (kind, status)).lastrowid
        for fid, role in members:
            self.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,?)", (gid, fid, role))

    def set_top_k(self, k):
        self.settings = dataclasses.replace(
            self.settings, framegrab=dataclasses.replace(self.settings.framegrab, coarse_top_k=k)
        )

    def run(self):
        self.store.commit()
        self.conn.commit()
        ro = FeatureStore(self.conn, self.root_dir, "dino", DIM, read_only=True)
        return find_candidates(self.conn, self.settings, ro)

    def run_with(self, gpu: bool):
        keep = self.settings
        self.settings = dataclasses.replace(keep, dup=dataclasses.replace(keep.dup, gpu_search=gpu))
        try:
            return self.run()
        finally:
            self.settings = keep


@pytest.fixture(params=[True, False], ids=["gpu", "cpu"])
def e(tmp_path, request):
    """Every coarse-search test runs with the GPU search and with the CPU search."""
    if request.param and not _cuda():
        pytest.skip("no CUDA")
    env = Env(tmp_path, gpu=request.param)
    yield env
    env.store.close()
    env.conn.close()


def test_top_k_across_shards(e):
    q = unit(1)[0]
    e.set_top_k(3)
    img = e.add_file("image", q)
    sims = [0.6, 0.95, 0.65, 0.9, 0.7, 0.85, 0.75, 0.8, 0.55]
    vids = [e.add_file("video", near(q, s, 10 + i), pts=[float(i)]) for i, s in enumerate(sims)]
    out = e.run()
    assert len({s for s, in e.conn.execute("SELECT DISTINCT dino_shard FROM frames")}) == 3
    best = [1, 3, 5]  # sims 0.95, 0.9, 0.85, in three different shards
    assert [c.video_id for c in out] == [vids[i] for i in best]
    assert all(c.image_id == img for c in out)
    assert [c.sim for c in out] == pytest.approx([sims[i] for i in best], abs=1e-3)
    assert [c.pts for c in out] == [float(i) for i in best]


def test_top_k_best_in_later_shard(e):
    q = unit(2)[0]
    e.set_top_k(1)
    e.add_file("image", q)
    e.add_file("video", [near(q, 0.6, 3 + i) for i in range(6)], pts=[float(i) for i in range(6)])
    best = e.add_file("video", near(q, 0.99, 99), pts=[7.5])
    out = e.run()
    assert [(c.video_id, c.pts) for c in out] == [(best, 7.5)]


def test_min_sim_filter(e):
    q = unit(3)[0]
    e.add_file("image", q)
    ok = e.add_file("video", near(q, 0.7, 4), pts=[1.0])
    e.add_file("video", near(q, 0.3, 5), pts=[1.0])
    out = e.run()
    assert [c.video_id for c in out] == [ok]


def test_one_candidate_per_image_video_pair(e):
    q = unit(4)[0]
    img = e.add_file("image", q)
    v = e.add_file("video", [near(q, 0.8, 6), near(q, 0.9, 7), near(q, 0.7, 8)], pts=[0.0, 5.0, 10.0])
    out = e.run()
    assert len(out) == 1
    assert (out[0].image_id, out[0].video_id, out[0].pts) == (img, v, 5.0)
    assert out[0].sim == pytest.approx(0.9, abs=1e-3)


def test_eligibility_filters(e):
    q = unit(5)[0]
    img = e.add_file("image", q)
    e.add_file("image", q, state="pending")
    e.add_file("image", q, present=0)
    e.add_file("video", near(q, 0.99, 1), pts=[0.0], state="error")
    e.add_file("video", near(q, 0.99, 2), pts=[0.0], present=0)
    good = e.add_file("video", near(q, 0.6, 3), pts=[2.0])
    out = e.run()
    assert [(c.image_id, c.video_id) for c in out] == [(img, good)]


def test_already_processed_image_is_skipped(e):
    q = unit(6)[0]
    done = e.add_file("image", q)
    other = e.add_file("image", q)
    v = e.add_file("video", near(q, 0.9, 1), pts=[0.0])
    e.conn.execute("INSERT INTO framegrab_matches(image_id, video_id) VALUES (?, ?)", (done, v))
    out = e.run()
    assert [(c.image_id, c.video_id) for c in out] == [(other, v)]


def test_only_idx0_is_query(e):
    q = unit(7)[0]
    img = e.add_file("image", [q, unit(8)[0]])
    v = e.add_file("video", near(q, 0.9, 1), pts=[0.0])
    assert [(c.image_id, c.video_id) for c in e.run()] == [(img, v)]


def test_candidate_video_replaced_by_keep_member(e):
    q = unit(9)[0]
    e.add_file("image", q)
    keep = e.add_file("video", near(q, 0.7, 1), pts=[1.0])
    retreat = e.add_file("video", near(q, 0.9, 2), pts=[4.0])
    e.group("video", [(keep, "keep"), (retreat, "retreat")])
    out = e.run()
    assert len(out) == 1
    c = out[0]
    assert c.video_id == keep and c.pts == 4.0 and c.sim == pytest.approx(0.9, abs=1e-3)


def test_keep_replacement_rules(e):
    q = unit(10)[0]
    e.add_file("image", q)
    k1 = e.add_file("video", near(q, 0.6, 1), pts=[0.0])
    r1 = e.add_file("video", near(q, 0.9, 2), pts=[1.0])
    r2 = e.add_file("video", near(q, 0.85, 3), pts=[2.0])
    r3 = e.add_file("video", near(q, 0.8, 4), pts=[3.0])
    k2a = e.add_file("video", near(q, 0.55, 5), pts=[0.0])
    k2b = e.add_file("video", near(q, 0.55, 6), pts=[0.0])
    r4 = e.add_file("video", near(q, 0.75, 7), pts=[4.0])
    e.group("exact", [(k1, "keep"), (r1, "retreat")])  # replaced
    e.group("visual", [(k1, "keep"), (r2, "retreat")])  # wrong kind: untouched
    e.group("video", [(k1, "keep"), (r3, "retreat")], status="dismissed")  # dismissed: untouched
    e.group("exact", [(k2a, "keep"), (k2b, "keep"), (r4, "retreat")])  # two keeps: untouched
    e.set_top_k(10)
    out = {c.video_id: c for c in e.run()}
    assert set(out) == {k1, r2, r3, r4, k2a, k2b}
    assert out[k1].sim == pytest.approx(0.9, abs=1e-3) and out[k1].pts == 1.0  # max of k1 (0.6) and r1 (0.9)


def test_sorted_by_image_then_sim_desc(e):
    qa, qb = unit(11)[0], unit(12)[0]
    ia = e.add_file("image", qa)
    ib = e.add_file("image", qb)
    v1 = e.add_file("video", [near(qa, 0.6, 1)], pts=[0.0])
    v2 = e.add_file("video", [near(qa, 0.8, 2)], pts=[0.0])
    v3 = e.add_file("video", [near(qb, 0.9, 3)], pts=[0.0])
    out = e.run()
    assert [(c.image_id, c.video_id) for c in out] == [(ia, v2), (ia, v1), (ib, v3)]
    assert isinstance(out[0], Candidate)


def test_no_data(e):
    assert e.run() == []


@pytest.mark.gpu
def test_real_frame_grab_found_in_top_k(tmp_path, models_dir):
    from pmm.analysis.models import load_dino, load_face_model

    root = tmp_path / "root"
    root.mkdir()
    base = default_settings([Root("R", str(root), "unsorted")])
    # test override: frames come from keyframes only, so sample every 1 s with a keyframe every second
    settings = dataclasses.replace(
        base, data_dir=tmp_path / "data",
        analysis=dataclasses.replace(base.analysis, decode_workers=0, io_threads=2, gpu_threads=1, frame_interval_s=1.0),
    )
    make_video(root / "m.mp4", seconds=20, fps=30, size=(640, 360), gop=30, pattern="mandelbrot")
    png = tmp_path / "grab.png"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "7.3", "-i", str(root / "m.mp4"),
                    "-frames:v", "1", str(png)], check=True)
    frame = cv2.imread(str(png))
    small = cv2.resize(frame, None, fx=0.6, fy=0.6, interpolation=cv2.INTER_AREA)
    h, w = small.shape[:2]
    canvas = np.zeros((h + 100, w, 3), np.uint8)
    canvas[50 : 50 + h] = small
    cv2.imwrite(str(root / "grab.jpg"), canvas, [cv2.IMWRITE_JPEG_QUALITY, 50])

    conn = open_db(settings.data_dir / "pmm.sqlite")
    try:
        scan_roots(conn, settings)
        models = Models(face=load_face_model(models_dir), dino=load_dino(models_dir, False))
        analyze(conn, settings, models)
        vid = conn.execute("SELECT id, frame_interval_s FROM files WHERE kind='video'").fetchone()
        img = conn.execute("SELECT id FROM files WHERE kind='image'").fetchone()[0]
        store = FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", DIM, read_only=True)
        out = find_candidates(conn, settings, store)
        hits = [c for c in out if c.image_id == img and c.video_id == vid["id"]]
        assert len(hits) == 1
        assert abs(hits[0].pts - 7.3) <= vid["frame_interval_s"]
    finally:
        conn.close()


def _same(a: list[Candidate], b: list[Candidate]) -> None:
    assert [(c.image_id, c.video_id, c.pts) for c in a] == [(c.image_id, c.video_id, c.pts) for c in b]
    assert [c.sim for c in a] == pytest.approx([c.sim for c in b], abs=1e-6)


def test_gpu_and_cpu_give_the_same_candidates(tmp_path):
    if not _cuda():
        pytest.skip("no CUDA")
    env = Env(tmp_path)
    try:
        env.set_top_k(3)
        rng = np.random.default_rng(7)
        images = [unit(100 + i)[0] for i in range(3)]
        for q in images:
            env.add_file("image", q)
        for v in range(10):
            frames = [near(images[v % 3], float(rng.uniform(0.6, 0.95)), 200 + 4 * v + f) if f == v % 4
                      else unit(300 + 4 * v + f)[0] for f in range(4)]
            env.add_file("video", frames, pts=[float(f) for f in range(4)])
        cpu = env.run_with(False)
        assert cpu  # the near copies are found
        _same(env.run_with(True), cpu)
    finally:
        env.store.close()
        env.conn.close()


def test_framegrab_gpu_failure_falls_back(tmp_path, monkeypatch):
    import pmm.dup.knn as knn

    if not _cuda():
        pytest.skip("no CUDA")
    env = Env(tmp_path)
    try:
        q = unit(1)[0]
        env.set_top_k(3)
        env.add_file("image", q)
        for i, s in enumerate([0.6, 0.95, 0.65, 0.9, 0.7]):
            env.add_file("video", near(q, s, 10 + i), pts=[float(i)])
        want = env.run_with(False)

        def no_memory(*a, **k):
            raise RuntimeError("CUDA out of memory")

        monkeypatch.setattr(knn.ort.OrtValue, "ortvalue_from_numpy", no_memory)
        _same(env.run_with(True), want)
    finally:
        env.store.close()
        env.conn.close()


def test_gpu_setting_uses_the_gpu_search(tmp_path, monkeypatch):
    import pmm.framegrab.coarse as coarse

    if not _cuda():
        pytest.skip("no CUDA")
    calls = []
    real = coarse.gpu_top_k
    monkeypatch.setattr(coarse, "gpu_top_k", lambda *a, **k: calls.append(1) or real(*a, **k))
    env = Env(tmp_path)
    try:
        q = unit(1)[0]
        env.add_file("image", q)
        env.add_file("video", near(q, 0.9, 5), pts=[0.0])
        assert len(env.run_with(True)) == 1 and calls == [1]
        assert len(env.run_with(False)) == 1 and calls == [1]  # gpu_search = false never touches the GPU
    finally:
        env.store.close()
        env.conn.close()
