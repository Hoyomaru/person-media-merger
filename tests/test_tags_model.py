from __future__ import annotations

import numpy as np
import pytest

from pmm.tags.model import _preprocess, check_logit, load_tag_model, solve_scale_bias
from tests.tag_fixtures import FakeTagModel


def _img(rgb):
    return np.tile(np.array(rgb, dtype=np.uint8), (16, 16, 1))


def test_fake_model_prob_shape_and_range():
    m = FakeTagModel()
    img = m.embed_images([_img((255, 0, 0)), _img((0, 255, 0))])
    txt = m.embed_texts(["a photo of a person with blonde hair", "a photo taken outdoors", "nothing"])
    assert img.shape == (2, 8) and txt.shape == (3, 8) and img.dtype == np.float32
    assert np.allclose(np.linalg.norm(img, axis=1), 1) and np.allclose(np.linalg.norm(txt, axis=1), 1)
    p = m.prob(img, txt)
    assert p.shape == (2, 3) and (p >= 0).all() and (p <= 1).all()
    assert p[0, 0] > p[1, 0] and p[1, 1] > p[0, 1]  # red fits "blonde", green fits "outdoors"


def test_unknown_model_name_is_error(tmp_path):
    with pytest.raises(ValueError):
        load_tag_model(tmp_path, "other")


def test_preprocess_squeezes_and_scales():
    x = _preprocess(np.full((100, 300, 3), 255, dtype=np.uint8))
    assert x.shape == (3, 224, 224) and x.dtype == np.float32 and np.allclose(x, 1.0)
    assert np.allclose(_preprocess(np.zeros((10, 10, 3), dtype=np.uint8)), -1.0)


def test_solve_scale_bias():
    cos = np.array([0.1, 0.3])
    assert solve_scale_bias(cos, 12.0 * cos - 7.0) == pytest.approx((12.0, -7.0))
    with pytest.raises(RuntimeError):
        solve_scale_bias(np.array([0.2, 0.2]), np.array([1.0, 1.0]))


@pytest.mark.parametrize("scale,bias", [(0.0, 1.0), (-3.0, 0.0), (float("nan"), 0.0), (5.0, float("inf"))])
def test_bad_logit_is_rejected(scale, bias):
    with pytest.raises(RuntimeError):
        check_logit(scale, bias, "x")
    check_logit(10.0, -5.0, "x")


def test_solver_rejects_non_positive_scale():
    cos = np.array([0.1, 0.3])
    with pytest.raises(RuntimeError):
        solve_scale_bias(cos, -4.0 * cos + 1.0)


@pytest.mark.gpu
def test_siglip_real_embeds_and_prob(models_dir):
    m = load_tag_model(models_dir, "siglip2")
    img = m.embed_images([np.random.default_rng(0).integers(0, 256, (240, 320, 3), dtype=np.uint8)])
    txt = m.embed_texts(["a photo of a cat", "a photo taken outdoors", "a photo of a person with blonde hair"])
    assert img.shape == (1, m.dim) and txt.shape == (3, m.dim)
    p = m.prob(img, txt)
    assert p.shape == (1, 3) and np.isfinite(p).all() and (p >= 0).all() and (p <= 1).all()
    assert (models_dir / "siglip2" / "logit.json").exists()
    red = m.embed_images([np.full((64, 64, 3), (255, 0, 0), dtype=np.uint8)])
    words = m.embed_texts(["a photo of a red color", "a photo of a blue color"])
    q = m.prob(red, words)
    assert q[0, 0] > q[0, 1]
