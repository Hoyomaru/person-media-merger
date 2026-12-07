"""onnxruntime-gpu wrappers: InsightFace (buffalo_l), DINOv2-small, SigLIP 2 vision.

All sessions are created with the CUDA execution provider only. There is no CPU fallback:
if CUDA is unavailable a ``RuntimeError("CUDA not available")`` is raised. The one exception is the face model
for the search screen (stage 1c-3), which may be loaded on the CPU on purpose (``gpu=False``).
"""

from __future__ import annotations

import contextlib
import io
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

CUDA = "CUDAExecutionProvider"
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_DINO_SIZE = 224

_preloaded = False


def preload_cuda() -> None:
    """Load CUDA/cuDNN DLLs from the nvidia-* wheels once, before any session is created."""
    global _preloaded
    if not _preloaded:
        ort.preload_dlls()
        _preloaded = True


def _require_cuda_available() -> None:
    preload_cuda()
    if CUDA not in ort.get_available_providers():
        raise RuntimeError("CUDA not available")


def _check_session(session: ort.InferenceSession) -> None:
    providers = session.get_providers()
    if not providers or providers[0] != CUDA:
        raise RuntimeError("CUDA not available")


def _make_session(path: Path) -> ort.InferenceSession:
    _require_cuda_available()
    session = ort.InferenceSession(str(path), providers=[CUDA])
    _check_session(session)
    return session


@dataclass(frozen=True)
class RawFace:
    bbox: tuple[float, float, float, float]
    det_score: float
    embedding: np.ndarray  # float32, 512, L2-normalized
    pose: tuple[float, float, float]  # pitch, yaw, roll


class FaceModel:
    def __init__(self, app) -> None:
        self.app = app

    def detect(self, rgb: np.ndarray) -> list[RawFace]:
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        out: list[RawFace] = []
        for f in self.app.get(bgr):
            x1, y1, x2, y2 = (float(v) for v in f.bbox)
            pitch, yaw, roll = (float(v) for v in f.pose)
            out.append(
                RawFace(
                    bbox=(x1, y1, x2, y2),
                    det_score=float(f.det_score),
                    embedding=np.asarray(f.normed_embedding, dtype=np.float32),
                    pose=(pitch, yaw, roll),
                )
            )
        return out


CPU = "CPUExecutionProvider"


def load_face_model(models_dir: Path, gpu: bool = True) -> FaceModel:
    """gpu=False (stage 1c-3 search, when the GPU is busy or missing): the same model on the CPU only."""
    if gpu:
        _require_cuda_available()
    from insightface.app import FaceAnalysis

    # InsightFace prints the model list to stdout while loading.
    with contextlib.redirect_stdout(io.StringIO()):
        app = FaceAnalysis(
            name="buffalo_l",
            root=str(Path(models_dir) / "insightface"),
            providers=[CUDA] if gpu else [CPU],
            allowed_modules=["detection", "recognition", "landmark_3d_68"],
        )
        app.prepare(ctx_id=0 if gpu else -1, det_size=(640, 640))
    if gpu:
        for model in app.models.values():
            _check_session(model.session)
    return FaceModel(app)


class DinoModel:
    def __init__(self, session: ort.InferenceSession) -> None:
        self.session = session
        inp = session.get_inputs()[0]
        self._input_name = inp.name
        self._dtype = np.float16 if inp.type == "tensor(float16)" else np.float32
        self._output_names = [o.name for o in session.get_outputs()]

    @staticmethod
    def _preprocess(rgb: np.ndarray) -> np.ndarray:
        h, w = rgb.shape[:2]
        scale = _DINO_SIZE / min(h, w)
        nh = max(_DINO_SIZE, round(h * scale))
        nw = max(_DINO_SIZE, round(w * scale))
        img = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
        top = (nh - _DINO_SIZE) // 2
        left = (nw - _DINO_SIZE) // 2
        img = img[top : top + _DINO_SIZE, left : left + _DINO_SIZE]
        x = (img.astype(np.float32) / 255.0 - _IMAGENET_MEAN) / _IMAGENET_STD
        return x.transpose(2, 0, 1)

    def embed(self, batch_rgb: list[np.ndarray]) -> np.ndarray:
        if len(batch_rgb) == 0:
            return np.zeros((0, 384), dtype=np.float32)
        x = np.stack([self._preprocess(im) for im in batch_rgb]).astype(self._dtype)
        outputs = dict(zip(self._output_names, self.session.run(None, {self._input_name: x}), strict=True))
        if "pooler_output" in outputs:
            emb = outputs["pooler_output"]
        else:
            emb = outputs["last_hidden_state"][:, 0, :]
        emb = np.asarray(emb, dtype=np.float32)
        norms = np.linalg.norm(emb, axis=1, keepdims=True)
        return emb / np.maximum(norms, 1e-12)


def load_dino(models_dir: Path, fp16: bool) -> DinoModel:
    name = "model_fp16.onnx" if fp16 else "model.onnx"
    return DinoModel(_make_session(Path(models_dir) / "dinov2-small" / name))


def load_siglip_vision(models_dir: Path) -> ort.InferenceSession:
    return _make_session(Path(models_dir) / "siglip2" / "vision_model.onnx")
