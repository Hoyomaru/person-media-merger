from __future__ import annotations

import numpy as np
import onnxruntime as ort
import pytest

from pmm.analysis.models import preload_cuda

preload_cuda()
if "CUDAExecutionProvider" not in ort.get_available_providers():
    pytest.skip("no CUDA: the GPU search cannot be tested here", allow_module_level=True)

from pmm.dup import knn


def unit(n, d=384, seed=0):
    x = np.random.default_rng(seed).standard_normal((n, d)).astype(np.float32)
    return x / np.linalg.norm(x, axis=1, keepdims=True)


def brute(q, t, k):
    s = q @ t.T
    idx = np.argsort(-s, axis=1, kind="stable")[:, :k]
    return np.take_along_axis(s, idx, 1), idx


def test_matches_brute_force():
    t, q = unit(5000), unit(300, seed=1)
    sims, idx = knn.gpu_top_k(q, t, 16)
    _, want_i = brute(q, t, 16)
    assert sims.dtype == np.float32 and idx.dtype == np.int64 and sims.shape == (300, 16)
    # same members, except where the 16th and 17th are closer than half precision can tell apart
    for r in range(300):
        assert len(set(idx[r]) ^ set(want_i[r])) <= 2
    np.testing.assert_allclose(sims, np.take_along_axis(q @ t.T, idx, 1), atol=1e-6)  # float32 re-score
    assert np.all(np.diff(sims, axis=1) <= 0)


def test_near_duplicates_scored_exactly():
    t = unit(1000)
    q = t[:50] * 0.8 + unit(50, seed=3) * 0.6  # cosine about 0.8 with its source
    q /= np.linalg.norm(q, axis=1, keepdims=True)
    sims, idx = knn.gpu_top_k(q, t, 4)
    np.testing.assert_allclose(sims, np.take_along_axis(q @ t.T, idx, 1), atol=1e-6)
    assert (idx[:, 0] == np.arange(50)).all()


def test_many_near_identical_targets_give_the_exact_top_k():
    # Video frames: runs of near-identical neighbours whose scores half precision cannot order.
    # The float32 re-score must still pick exactly the true top k (it once took only the half-precision top k).
    base = unit(500, seed=7)
    t = np.repeat(base, 20, axis=0) + 0.02 * unit(10000, seed=8)
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    q = base[:200] + 0.3 * unit(200, seed=9)
    q /= np.linalg.norm(q, axis=1, keepdims=True)
    for k in (5, 64):
        _, want_i = brute(q, t, k)
        _, idx = knn.gpu_top_k(q, t, k)
        assert sum(set(a) != set(b) for a, b in zip(idx, want_i, strict=True)) == 0


def test_target_chunks_give_same_result(monkeypatch):
    # Each chunk gives its own top k and the float32 scores pick among them, so chunked and whole searches
    # agree except where half precision cannot order neighbours; both must match the exact answer that way.
    t, q = unit(3000), unit(100, seed=2)
    q[:5] = t[[10, 900, 1500, 2200, 2999]]  # a query whose best match is in each chunk (and the last row)
    _, want_i = brute(q, t, 8)
    monkeypatch.setattr(knn, "TARGET_CHUNK", 700)
    sims, idx = knn.gpu_top_k(q, t, 8)
    assert list(idx[:5, 0]) == [10, 900, 1500, 2200, 2999]
    assert all(len(set(a) ^ set(b)) <= 2 for a, b in zip(idx, want_i, strict=True))
    np.testing.assert_allclose(sims, np.take_along_axis(q @ t.T, idx, 1), atol=1e-6)


def test_fewer_targets_than_k_and_zero_vectors():
    t = unit(3)
    q = np.vstack([unit(1, seed=4), np.zeros((1, 384), np.float32)])
    sims, idx = knn.gpu_top_k(q, t, 5)
    assert (idx[:, 3:] == -1).all() and np.isneginf(sims[:, 3:]).all()
    assert (idx[:, :3] >= 0).all() and np.allclose(sims[1, :3], 0.0)


def test_query_count_not_a_multiple_of_batch_and_progress():
    t, q = unit(500), unit(knn.QUERY_BATCH * 2 + 7, seed=5)
    seen = []
    sims, idx = knn.gpu_top_k(q, t, 3, progress=lambda d, n: seen.append((d, n)))
    assert (idx >= 0).all() and seen[-1] == (len(q), len(q))
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)


def test_inner_product_when_not_normalized():
    t, q = unit(200) * 3.0, unit(10, seed=6) * 2.0
    sims, idx = knn.gpu_top_k(q, t, 5)
    _, want_i = brute(q, t, 5)
    np.testing.assert_allclose(sims, np.take_along_axis(q @ t.T, idx, 1), rtol=1e-5)
    assert all(len(set(a) ^ set(b)) <= 2 for a, b in zip(idx, want_i, strict=True))


def test_bad_input_is_a_value_error():
    with pytest.raises(ValueError):
        knn.gpu_top_k(unit(5, d=8), unit(5), 2)
    with pytest.raises(ValueError):
        knn.gpu_top_k(unit(5), unit(5), 0)
    with pytest.raises(ValueError):
        knn.gpu_top_k(unit(5)[0], unit(5), 2)


def test_onnxruntime_failure_becomes_unavailable(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(knn.ort.OrtValue, "ortvalue_from_numpy", boom)
    with pytest.raises(knn.GpuSearchUnavailable, match="out of memory"):
        knn.gpu_top_k(unit(10), unit(10), 2)


def test_ctrl_c_is_not_swallowed(monkeypatch):
    def stop(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(knn.ort.InferenceSession, "run_with_iobinding", stop)
    with pytest.raises(KeyboardInterrupt):
        knn.gpu_top_k(unit(10), unit(10), 2)


def test_reason_is_one_line(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("CUDA failure\n  at line 1\n  at line 2")

    monkeypatch.setattr(knn.ort.OrtValue, "ortvalue_from_numpy", boom)
    with pytest.raises(knn.GpuSearchUnavailable) as e:
        knn.gpu_top_k(unit(10), unit(10), 2)
    assert "\n" not in str(e.value) and "at line 2" in str(e.value)


def test_missing_onnx_package_means_cpu_not_a_crash(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "onnx", None)  # importing onnx now fails
    with pytest.raises(knn.GpuSearchUnavailable):
        knn.gpu_top_k(unit(10), unit(10), 2)


def test_rescore_on_gpu_gives_the_same_top_k():  # 2026-11-30: pmm lookup re-scores on the GPU
    base = unit(500, seed=7)
    t = np.repeat(base, 20, axis=0) + 0.02 * unit(10000, seed=8)
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    q = base[:300] + 0.3 * unit(300, seed=9)
    q /= np.linalg.norm(q, axis=1, keepdims=True)
    for k in (5, 64):
        _, want_i = brute(q, t, k)
        sims, idx = knn.gpu_top_k(q, t, k, rescore_on_gpu=True)
        assert sum(set(a) != set(b) for a, b in zip(idx, want_i, strict=True)) == 0
        np.testing.assert_allclose(sims, np.take_along_axis(q @ t.T, idx, 1), atol=1e-5)
        assert np.all(np.diff(sims, axis=1) <= 0)


def test_rescore_on_gpu_with_fewer_targets_than_k():
    t, q = unit(10), unit(3, seed=1)
    sims, idx = knn.gpu_top_k(q, t, 16, rescore_on_gpu=True)
    assert (idx[:, 10:] == -1).all() and np.isneginf(sims[:, 10:]).all()
    assert sorted(idx[0, :10].tolist()) == list(range(10))
