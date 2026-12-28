"""analysis/models.py, the models plan's loaders (docs/history/rewrite-models-plan.md 3.16): what goes into each model, with
made-up sessions; and the real models (gpu) from PMM_MODELS_DIR on made-up pictures and InsightFace's own sample."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest
from insightface.utils import face_align
from pmm_worker import probe
from pmm_worker.analysis.models import (
    FACE_BATCH,
    KprpeModel,
    OneAtATime,
    SceneModel,
    align_face,
    load_dinov3,
    load_kprpe,
    load_siglip2,
)

MEAN, STD = np.array([0.5, 0.25, 0.125], np.float32), np.array([0.5, 0.25, 0.5], np.float32)


class Session:
    """Keeps what it was fed and answers with rows that are not of length 1."""

    def __init__(self, dim: int) -> None:
        self.dim, self.feeds = dim, []

    def get_inputs(self):
        return [SimpleNamespace(name="pixel_values")]

    def run(self, _names, feed):
        self.feeds.append(feed)
        n = len(next(iter(feed.values())))
        return [np.arange(1, n * self.dim + 1, dtype=np.float32).reshape(n, self.dim)]


def test_an_aligned_face_has_its_points_where_the_models_expect_them():
    # a face lying on its side, twice as large and far from the corner
    turned = face_align.arcface_dst @ np.array([[0.0, 2.0], [-2.0, 0.0]]) + [400, 90]
    rgb = np.zeros((500, 600, 3), np.uint8)
    for k, (x, y) in enumerate(turned):
        cv2.circle(rgb, (round(x), round(y)), 9, (40 * (k + 1), 0, 0), -1)
    crop, points = align_face(rgb, turned.astype(np.float32))
    assert crop.shape == (112, 112, 3) and points.dtype == np.float32
    np.testing.assert_allclose(points * 112, face_align.arcface_dst, atol=0.01)
    for k, (x, y) in enumerate(points * 112):  # the picture moved with its points: the same eye is the first one
        assert abs(int(crop[round(y), round(x), 0]) - 40 * (k + 1)) <= 2


def test_kprpe_gets_rgb_faces_and_their_points_in_batches():
    session = Session(512)
    rgb = np.full((300, 300, 3), (255, 0, 51), np.uint8)
    kps = face_align.arcface_dst + 60
    n = FACE_BATCH + 1
    got = KprpeModel(session).embed([(rgb, kps)] * n)
    assert got.shape == (n, 512) and got.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(got, axis=1), 1, atol=1e-6)
    assert [f["input"].shape for f in session.feeds] == [(FACE_BATCH, 3, 112, 112), (1, 3, 112, 112)]
    first = session.feeds[0]
    np.testing.assert_allclose(first["input"][0, :, 56, 56], [1, -1, -0.6], atol=1e-6)
    np.testing.assert_allclose(first["keypoints"][0], face_align.arcface_dst / 112, atol=1e-4)
    assert KprpeModel(session).embed([]).shape == (0, 512)


def test_only_one_model_runs_on_the_gpu_at_a_time():
    running, most = [], []

    class Slow(Session):
        def run(self, names, feed):
            running.append(1)
            most.append(len(running))
            time.sleep(0.01)
            running.pop()
            return super().run(names, feed)

    models = [KprpeModel(OneAtATime(Slow(512))), SceneModel(OneAtATime(Slow(768)), MEAN, STD, 768)]
    both = threading.Barrier(2)

    def work(k: int) -> None:
        both.wait()
        for _ in range(5):
            if k:
                models[1].embed([np.zeros((9, 9, 3), np.uint8)])
            else:
                models[0].embed_aligned([np.zeros((112, 112, 3), np.uint8)], [np.zeros((5, 2), np.float32)])

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(work, range(2)))
    assert most == [1] * 10
    assert models[1].session.dim == 768  # the rest of the session is as it was


def test_a_scene_model_gets_rgb_squares():
    session = Session(768)
    model = SceneModel(session, MEAN, STD, 768)
    pictures = [np.full((h, w, 3), (255, 0, 51), np.uint8) for h, w in ((640, 360), (90, 160), (224, 224))]
    got = model.embed(pictures)
    assert got.shape == (3, 768) and got.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(got, axis=1), 1, atol=1e-6)
    x = session.feeds[0]["pixel_values"]
    assert x.shape == (3, 3, 224, 224) and x.dtype == np.float32
    np.testing.assert_allclose(x[:, :, 112, 112], [[1, -1, 0.15]] * 3, atol=1e-6)
    assert model.embed([]).shape == (0, 768)


def test_a_scene_square_holds_the_whole_picture():
    for h, w in ((640, 360), (360, 640), (90, 60)):
        rgb = np.zeros((h, w, 3), np.uint8)
        rgb[: h // 2, :, 0] = 200  # the top half red, the right half green
        rgb[:, w // 2 :, 1] = 200
        square = SceneModel.square(rgb)
        assert square.shape == (224, 224, 3)
        assert [square[y, x].tolist() for y, x in ((5, 5), (5, 218), (218, 5), (218, 218))] == [
            [200, 0, 0],
            [200, 200, 0],
            [0, 0, 0],
            [0, 200, 0],
        ]


@pytest.fixture
def models_dir() -> Path:
    models = os.environ.get("PMM_MODELS_DIR")
    if not models:
        pytest.skip("PMM_MODELS_DIR (a copy of the models folder) is not set")
    if missing := probe.missing_models(Path(models)):
        pytest.skip(f"PMM_MODELS_DIR lacks {sorted(missing)}")
    return Path(models)


def noise(h: int, w: int, seed: int) -> np.ndarray:
    small = np.random.default_rng(seed).integers(0, 256, (h // 40, w // 40, 3), np.uint8)
    return cv2.resize(small, (w, h), interpolation=cv2.INTER_CUBIC)


def discs(h: int, w: int) -> np.ndarray:
    rgb = np.full((h, w, 3), 235, np.uint8)
    for k in (1, 2, 3):
        cv2.circle(rgb, (w * k // 4, h // 2), min(h, w) // 6, (200, 40, 40), -1)
    return rgb


@pytest.mark.gpu
def test_the_real_scene_models(models_dir):
    pictures = [noise(640, 360, 1), discs(360, 640), cv2.convertScaleAbs(noise(640, 360, 1), alpha=0.9, beta=8)]
    for load in (load_siglip2, load_dinov3):
        v = load(models_dir).embed(pictures)
        assert v.shape == (3, 768)
        np.testing.assert_allclose(np.linalg.norm(v, axis=1), 1, atol=1e-5)
        assert v[0] @ v[2] > 0.95 and v[0] @ v[1] < 0.85, load.__name__  # the same picture a little lighter, and another one


@pytest.mark.gpu
def test_the_real_kprpe_model(models_dir):
    from insightface.data import get_image
    from pmm_worker.analysis.models import load_face_model

    bgr = get_image("t1")
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    faces = load_face_model(models_dir).detect(rgb)
    assert len(faces) >= 4
    kps = [f.kps for f in faces]
    model = load_kprpe(models_dir)
    v = model.embed([(rgb, k) for k in kps])
    assert v.shape == (len(faces), 512)
    np.testing.assert_allclose(np.linalg.norm(v, axis=1), 1, atol=1e-5)

    # as the comparison of the models did it (models plan 3.1): BGR cut by InsightFace, then turned to RGB
    crops = np.stack([face_align.norm_crop(bgr, k) for k in kps])
    x = (crops[..., ::-1].transpose(0, 3, 1, 2).astype(np.float32) - 127.5) / 127.5
    m = [face_align.estimate_norm(k) for k in kps]
    points = np.stack([(k @ a[:, :2].T + a[:, 2]) / 112 for k, a in zip(kps, m, strict=True)]).astype(np.float32)
    want = model.session.run(None, {"input": x, "keypoints": points})[0]
    np.testing.assert_allclose(v, want / np.linalg.norm(want, axis=1, keepdims=True), atol=1e-3)

    # the same people on a smaller copy are themselves, not each other
    half = cv2.resize(rgb, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    sims = v @ model.embed([(half, k / 2) for k in kps]).T
    assert (sims.argmax(1) == np.arange(len(faces))).all() and sims.diagonal().min() > 0.6

    # the points matter, and so does which of them is which: left and right changed over gives another answer
    crops_rgb, pts = zip(*(align_face(rgb, k) for k in kps), strict=True)
    swapped = model.embed_aligned(list(crops_rgb), [p[[1, 0, 2, 4, 3]] for p in pts])
    assert ((v * swapped).sum(1) < 0.99).all()


def test_a_missing_face_model_is_an_error_and_is_not_downloaded(tmp_path):
    from pmm_worker.analysis.models import load_face_model

    with pytest.raises(FileNotFoundError, match="det_10g"):
        load_face_model(tmp_path, gpu=False)
    assert list(tmp_path.iterdir()) == []
