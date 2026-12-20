"""onnxruntime-gpu wrappers: InsightFace (buffalo_l), AdaFace ViT-B KPRPE, SigLIP2-base, DINOv3-base and DINOv2-small.

InsightFace and DINOv2 are carried over from the old pmm's pmm/analysis/models.py (design doc 4.1). The other three
are the models plan's (docs/rewrite-models-plan.md): KPRPE takes over from buffalo_l's w600k_r50, DINOv3 from DINOv2.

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

from pmm_worker.dims import DINOV3_DIM, KPRPE_DIM, SIGLIP2_DIM

CUDA = "CUDAExecutionProvider"
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_HALF = np.array([0.5, 0.5, 0.5], dtype=np.float32)
_DINO_SIZE = 224
FACE_SIDE = 112  # an aligned face
SCENE_SIDE = 224
FACE_BATCH = 32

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
    kps: np.ndarray  # float32, 5x2, picture pixels: the eye, the other eye, nose, mouth corners (left first as seen)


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
                    kps=np.asarray(f.kps, dtype=np.float32),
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


def _unit(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, dtype=np.float32)
    return v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-12)


def align_face(rgb: np.ndarray, kps: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The face cut out and turned upright as InsightFace does for its own model (112x112), and where its 5 points are
    in that cut (0 to 1)."""
    from insightface.utils import face_align

    m = face_align.estimate_norm(np.asarray(kps, dtype=np.float32), FACE_SIDE)
    crop = cv2.warpAffine(rgb, m, (FACE_SIDE, FACE_SIDE), borderValue=0.0)
    return crop, ((kps @ m[:, :2].T + m[:, 2]) / FACE_SIDE).astype(np.float32)


class KprpeModel:
    """AdaFace ViT-B KPRPE (WebFace12M): a face's embedding from the aligned face and its 5 points."""

    def __init__(self, session: ort.InferenceSession) -> None:
        self.session = session

    def embed(self, rgb: np.ndarray, kps: list[np.ndarray]) -> np.ndarray:
        """One row per face of the picture (kps: RawFace.kps), float32, L2-normalized."""
        faces = [align_face(rgb, k) for k in kps]
        return self.embed_aligned([c for c, _ in faces], [p for _, p in faces])

    def embed_aligned(self, crops: list[np.ndarray], points: list[np.ndarray]) -> np.ndarray:
        parts = [np.zeros((0, KPRPE_DIM), dtype=np.float32)]
        for i in range(0, len(crops), FACE_BATCH):
            x = (np.stack(crops[i : i + FACE_BATCH]).astype(np.float32) - 127.5) / 127.5
            feed = {
                "input": np.ascontiguousarray(x.transpose(0, 3, 1, 2)),
                "keypoints": np.stack(points[i : i + FACE_BATCH]).astype(np.float32),
            }
            parts.append(_unit(self.session.run(["embedding"], feed)[0]))
        return np.concatenate(parts)


def load_kprpe(models_dir: Path) -> KprpeModel:
    return KprpeModel(_make_session(Path(models_dir) / "adaface-vitb-kprpe-wf12m" / "model.onnx"))


class SceneModel:
    """A picture's embedding from a vision transformer with a pooler_output: SigLIP2-base or DINOv3-base."""

    def __init__(self, session: ort.InferenceSession, mean: np.ndarray, std: np.ndarray, dim: int) -> None:
        self.session = session
        self._input_name = session.get_inputs()[0].name
        self._mean, self._std, self._dim = mean, std, dim

    @staticmethod
    def square(rgb: np.ndarray) -> np.ndarray:
        """The whole picture squeezed to a square, whatever its shape (models plan 3.5: better than cutting out the
        middle or padding for finding the same clothes, about even for finding a picture from a piece of it)."""
        h, w = rgb.shape[:2]
        how = cv2.INTER_AREA if h * w > SCENE_SIDE * SCENE_SIDE else cv2.INTER_CUBIC
        return cv2.resize(rgb, (SCENE_SIDE, SCENE_SIDE), interpolation=how)

    def embed(self, batch_rgb: list[np.ndarray]) -> np.ndarray:
        """One row per picture, float32, L2-normalized. The caller keeps the batch small enough for the GPU."""
        if len(batch_rgb) == 0:
            return np.zeros((0, self._dim), dtype=np.float32)
        x = np.stack([self.square(im) for im in batch_rgb]).astype(np.float32) / 255.0
        x = np.ascontiguousarray(((x - self._mean) / self._std).transpose(0, 3, 1, 2))
        return _unit(self.session.run(["pooler_output"], {self._input_name: x})[0])


def load_siglip2(models_dir: Path) -> SceneModel:
    return SceneModel(_make_session(Path(models_dir) / "siglip2-base" / "model.onnx"), _HALF, _HALF, SIGLIP2_DIM)


def load_dinov3(models_dir: Path) -> SceneModel:
    session = _make_session(Path(models_dir) / "dinov3-base" / "model.onnx")
    return SceneModel(session, _IMAGENET_MEAN, _IMAGENET_STD, DINOV3_DIM)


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
