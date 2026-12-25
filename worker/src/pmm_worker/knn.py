"""Exact top-k search by inner product: on the GPU (onnxruntime-gpu: MatMul + TopK) or with numpy (the old pmm's
dup/knn.py and people/score.py's top_k).

The GPU only chooses candidates: the top k + EXTRA by half precision, which cannot order near-identical neighbours
(frames of one video). Their scores are computed again in float32 and the best k kept, so both the top k and the
thresholds are judged as precisely as on the CPU. With unit-length vectors the score is the cosine similarity. Any
onnxruntime / CUDA failure (or a missing `onnx` package) is raised as GpuSearchUnavailable, and `top_k` then runs
the numpy search instead, which gives the same answer (and says why on stderr, the log). A few queries go to numpy at
once: the targets need not be sent to the GPU for them.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any

import numpy as np

QUERY_BATCH = 256  # query vectors per GPU call
TARGET_CHUNK = 2_000_000  # target vectors held on the GPU at once (about 2 GB at 512 dims)
EXTRA = 64  # candidates picked beyond k, so half-precision rounding cannot push a true top-k one out
CPU_BLOCK = 1024  # query rows per block in the numpy search, at most
CPU_SCORES = 1 << 26  # and at most this many scores (256 MB) at a time
CPU_QUERIES = 32  # up to this many queries, numpy is the faster one
_CUDA = "CUDAExecutionProvider"


class GpuSearchUnavailable(RuntimeError):
    """The GPU cannot be used, or failed during the search. str(e) says why."""


@contextmanager
def _gpu():
    try:
        yield
    except GpuSearchUnavailable:
        raise
    except Exception as e:  # onnxruntime / CUDA: out of memory, no device, driver error, no onnx package, ...
        raise GpuSearchUnavailable(" ".join(f"{type(e).__name__}: {e}".split())[:300]) from e  # one line


def _matrix(a, name: str) -> np.ndarray:
    a = np.asarray(a)
    if a.ndim != 2:
        raise ValueError(f"{name} must be a 2-D array, got shape {a.shape}")
    return np.ascontiguousarray(a, dtype=np.float32)


def _cuda_session(graph) -> Any:
    """A CUDA session for a graph built here; GpuSearchUnavailable when the GPU cannot run it."""
    import onnxruntime as ort
    from onnx import helper

    from pmm_worker.analysis.models import preload_cuda

    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=8)
    preload_cuda()
    if _CUDA not in ort.get_available_providers():
        raise GpuSearchUnavailable("onnxruntime has no CUDA provider")
    sess = ort.InferenceSession(model.SerializeToString(), providers=[_CUDA])
    if sess.get_providers()[0] != _CUDA:
        raise GpuSearchUnavailable("the CUDA provider could not be used")
    return sess


def _session(dim: int) -> Any:
    from onnx import TensorProto, helper

    q = helper.make_tensor_value_info("q", TensorProto.FLOAT16, ["b", dim])
    t = helper.make_tensor_value_info("t", TensorProto.FLOAT16, ["n", dim])
    k = helper.make_tensor_value_info("k", TensorProto.INT64, [1])
    vals = helper.make_tensor_value_info("vals", TensorProto.FLOAT16, ["b", "kk"])
    idx = helper.make_tensor_value_info("idx", TensorProto.INT64, ["b", "kk"])
    nodes = [
        helper.make_node("Transpose", ["t"], ["tt"], perm=[1, 0]),
        helper.make_node("MatMul", ["q", "tt"], ["s"]),
        helper.make_node("TopK", ["s", "k"], ["vals", "idx"], axis=1, largest=1, sorted=1),
    ]
    return _cuda_session(helper.make_graph(nodes, "top_k", [q, t, k], [vals, idx]))


def _rescoring_session(dim: int) -> Any:
    """Like _session, then the float32 re-score on the GPU too: the candidates' float32 vectors are gathered and
    scored there and only the best k come back."""
    from onnx import TensorProto, helper

    v = helper.make_tensor_value_info
    ins = [
        v("q", TensorProto.FLOAT16, ["b", dim]),
        v("t", TensorProto.FLOAT16, ["n", dim]),
        v("pick", TensorProto.INT64, [1]),
        v("q32", TensorProto.FLOAT, ["b", dim]),
        v("t32", TensorProto.FLOAT, ["n", dim]),
        v("k", TensorProto.INT64, [1]),
    ]
    outs = [v("vals", TensorProto.FLOAT, ["b", "kk"]), v("idx", TensorProto.INT64, ["b", "kk"])]
    axis2 = helper.make_tensor("axis2", TensorProto.INT64, [1], [2])
    n = helper.make_node
    nodes = [
        n("Transpose", ["t"], ["tt"], perm=[1, 0]),
        n("MatMul", ["q", "tt"], ["s"]),
        n("TopK", ["s", "pick"], ["_", "cand"], axis=1, largest=1, sorted=1),
        n("Gather", ["t32", "cand"], ["g"], axis=0),  # [b, pick, dim]
        n("Unsqueeze", ["q32", "axis2"], ["q3"]),  # [b, dim, 1]
        n("MatMul", ["g", "q3"], ["s3"]),  # [b, pick, 1]
        n("Squeeze", ["s3", "axis2"], ["score"]),
        n("TopK", ["score", "k"], ["vals", "pos"], axis=1, largest=1, sorted=1),
        n("GatherElements", ["cand", "pos"], ["idx"], axis=1),
    ]
    return _cuda_session(helper.make_graph(nodes, "top_k_rescored", ins, outs, initializer=[axis2]))


def _gpu_top_k_rescored(q: np.ndarray, t: np.ndarray, k: int, progress) -> tuple[np.ndarray, np.ndarray]:
    """gpu_top_k with the re-score on the GPU; the targets fit in one chunk (both precisions on the GPU)."""
    nq, n = len(q), len(t)
    sims = np.full((nq, k), -np.inf, np.float32)
    idx = np.full((nq, k), -1, np.int64)
    kk = min(k, n)
    with _gpu():
        import onnxruntime as ort

        sess = _rescoring_session(q.shape[1])
        binding = sess.io_binding()
        binding.bind_ortvalue_input("t", ort.OrtValue.ortvalue_from_numpy(t.astype(np.float16), "cuda", 0))
        binding.bind_ortvalue_input("t32", ort.OrtValue.ortvalue_from_numpy(t, "cuda", 0))
        binding.bind_cpu_input("pick", np.array([min(k + EXTRA, n)], np.int64))
        binding.bind_cpu_input("k", np.array([kk], np.int64))
    for a in range(0, nq, QUERY_BATCH):
        qb = q[a : a + QUERY_BATCH]
        with _gpu():
            binding.bind_ortvalue_input("q", ort.OrtValue.ortvalue_from_numpy(qb.astype(np.float16), "cuda", 0))
            binding.bind_ortvalue_input("q32", ort.OrtValue.ortvalue_from_numpy(qb, "cuda", 0))
            binding.bind_output("vals", "cpu")
            binding.bind_output("idx", "cpu")
            sess.run_with_iobinding(binding)
            vals, got = binding.copy_outputs_to_cpu()
        sims[a : a + len(qb), :kk] = vals
        idx[a : a + len(qb), :kk] = got
        if progress is not None:
            progress(a + len(qb), nq)
    return sims, idx


def gpu_top_k(
    queries: np.ndarray,
    targets: np.ndarray,
    k: int,
    progress: Callable[[int, int], None] | None = None,
    rescore_on_gpu: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """For each query row, the k target rows with the largest inner product, best first.

    Returns (sims float32 [nq, k], idx int64 [nq, k]); when there are fewer than k targets the rest is idx -1 /
    sims -inf. `progress(done, total)` is called after each batch of queries. `rescore_on_gpu`: the float32 re-score
    runs on the GPU as well, when the targets fit in one chunk (the GPU sums in another order, so a score can differ
    from the CPU's in the last float32 digits).
    """
    q = _matrix(queries, "queries")
    t = _matrix(targets, "targets")
    if q.shape[1] != t.shape[1]:
        raise ValueError(f"queries have {q.shape[1]} columns, targets {t.shape[1]}")
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    nq, n = len(q), len(t)
    sims = np.full((nq, k), -np.inf, np.float32)
    idx = np.full((nq, k), -1, np.int64)
    if nq == 0 or n == 0:
        return sims, idx
    if rescore_on_gpu and n <= TARGET_CHUNK:
        return _gpu_top_k_rescored(q, t, k, progress)
    kk = min(k, n)
    pick = min(k + EXTRA, n)  # per chunk, before the float32 re-score
    with _gpu():
        import onnxruntime as ort

        sess = _session(q.shape[1])
        chunks = []  # (first target row, rows, target vectors on the GPU)
        for a in range(0, n, TARGET_CHUNK):
            part = t[a : a + TARGET_CHUNK].astype(np.float16)
            chunks.append((a, len(part), ort.OrtValue.ortvalue_from_numpy(part, "cuda", 0)))
        binding = sess.io_binding()
    for a in range(0, nq, QUERY_BATCH):
        qb = q[a : a + QUERY_BATCH]
        found = []
        with _gpu():
            qv = ort.OrtValue.ortvalue_from_numpy(qb.astype(np.float16), "cuda", 0)
            binding.bind_ortvalue_input("q", qv)
            for start, rows, tv in chunks:
                binding.bind_ortvalue_input("t", tv)
                binding.bind_cpu_input("k", np.array([min(pick, rows)], np.int64))
                binding.bind_output("vals", "cpu")
                binding.bind_output("idx", "cpu")
                sess.run_with_iobinding(binding)
                found.append(binding.copy_outputs_to_cpu()[1] + start)
        cand = np.concatenate(found, axis=1)
        score = np.einsum("bd,bmd->bm", qb, t[cand])  # float32, the precision the thresholds are judged in
        order = np.argsort(-score, axis=1, kind="stable")[:, :kk]
        sims[a : a + len(qb), :kk] = np.take_along_axis(score, order, 1)
        idx[a : a + len(qb), :kk] = np.take_along_axis(cand, order, 1)
        if progress is not None:
            progress(a + len(qb), nq)
    return sims, idx


def cpu_top_k(
    queries: np.ndarray, targets: np.ndarray, k: int, progress: Callable[[int, int], None] | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """gpu_top_k with numpy (same shape and order)."""
    q = np.ascontiguousarray(queries, np.float32)
    t = np.ascontiguousarray(targets, np.float32)
    sims = np.full((len(q), k), -np.inf, np.float32)
    idx = np.full((len(q), k), -1, np.int64)
    kk = min(k, len(t))
    if kk == 0:
        return sims, idx
    step = max(1, min(CPU_BLOCK, CPU_SCORES // len(t)))
    for s in range(0, len(q), step):
        block = q[s : s + step] @ t.T
        part = np.argpartition(-block, kk - 1, axis=1)[:, :kk]
        vals = np.take_along_axis(block, part, 1)
        o = np.argsort(-vals, axis=1, kind="stable")
        idx[s : s + len(block), :kk] = np.take_along_axis(part, o, 1)
        sims[s : s + len(block), :kk] = np.take_along_axis(vals, o, 1)
        if progress is not None:
            progress(s + len(block), len(q))
    return sims, idx


def top_k(
    queries: np.ndarray,
    targets: np.ndarray,
    k: int,
    use_gpu: bool = True,
    rescore_on_gpu: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """The k most alike target rows per query row (inner product), best first: on the GPU when it can be used,
    otherwise with numpy. `progress(done, total)` is called after each batch of queries (from 0 again when the GPU
    fails on the way)."""
    if use_gpu and len(queries) > CPU_QUERIES:
        try:
            return gpu_top_k(queries, targets, k, progress, rescore_on_gpu=rescore_on_gpu)
        except GpuSearchUnavailable as e:
            print(f"knn: the GPU search failed, going on with numpy: {e}", file=sys.stderr)
    return cpu_top_k(queries, targets, k, progress)
