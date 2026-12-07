from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from pmm.analysis.models import load_dino, load_face_model, load_siglip_vision

pytestmark = pytest.mark.gpu


def _sample_rgb() -> np.ndarray:
    from insightface.data import get_image

    return cv2.cvtColor(get_image("t1"), cv2.COLOR_BGR2RGB)


def _different_rgb() -> np.ndarray:
    # A natural-looking image unrelated to the t1 group photo.
    from skimage import data

    return np.ascontiguousarray(data.coffee())


def _cos(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))


@pytest.fixture(scope="module")
def face_model(models_dir: Path):
    return load_face_model(models_dir)


@pytest.fixture(scope="module")
def dino(models_dir: Path):
    return load_dino(models_dir, fp16=True)


def test_face_model_detects_face_on_sample(face_model):
    faces = face_model.detect(_sample_rgb())
    assert len(faces) >= 1
    for f in faces:
        assert f.embedding.shape == (512,)
        assert f.embedding.dtype == np.float32
        assert np.linalg.norm(f.embedding) == pytest.approx(1.0, abs=1e-3)
        x1, y1, x2, y2 = f.bbox
        assert x2 > x1 and y2 > y1
        assert len(f.pose) == 3
        assert 0.0 < f.det_score <= 1.0


def test_dino_embed_shape_and_norm(dino):
    out = dino.embed([_sample_rgb(), _different_rgb()])
    assert out.shape == (2, 384)
    assert out.dtype == np.float32
    assert np.linalg.norm(out, axis=1) == pytest.approx([1.0, 1.0], abs=1e-3)
    assert dino.embed([]).shape == (0, 384)


def test_dino_similar_for_resized_crop(dino):
    img = _sample_rgb()
    h, w = img.shape[:2]
    small = cv2.resize(img, (w // 2, h // 2), interpolation=cv2.INTER_AREA)
    dy, dx = int(h * 0.08), int(w * 0.08)
    cropped = img[dy : h - dy, dx : w - dx]
    other = _different_rgb()
    e = dino.embed([img, small, cropped, other])
    assert _cos(e[0], e[1]) >= 0.8
    assert _cos(e[0], e[2]) >= 0.8
    assert _cos(e[0], e[3]) < 0.5


def test_sessions_use_cuda(face_model, dino, models_dir):
    assert dino.session.get_providers()[0] == "CUDAExecutionProvider"
    siglip = load_siglip_vision(models_dir)
    assert siglip.get_providers()[0] == "CUDAExecutionProvider"
    for m in face_model.app.models.values():
        assert m.session.get_providers()[0] == "CUDAExecutionProvider"


def test_face_model_on_cpu(models_dir: Path):
    model = load_face_model(models_dir, gpu=False)
    assert all(m.session.get_providers() == ["CPUExecutionProvider"] for m in model.app.models.values())
    faces = model.detect(_sample_rgb())
    assert faces and faces[0].embedding.shape == (512,)
