"""onnxruntime-gpu wrappers: InsightFace (buffalo_l: only what finds the faces and their pose), AdaFace ViT-B KPRPE, SigLIP2-base and DINOv3-base.

InsightFace is carried over from the old pmm's pmm/analysis/models.py (design doc 4.1). The other three are the models
plan's (docs/models.md): KPRPE tells the faces apart, not buffalo_l's own recognition model.

All sessions are created with the CUDA execution provider only. There is no CPU fallback:
if CUDA is unavailable a ``RuntimeError("CUDA not available")`` is raised. The one exception is the face models
of the search (`serve`: InsightFace and KPRPE), which may be loaded on the CPU on purpose (``gpu=False``).
"""

from __future__ import annotations

import contextlib
import io
import threading
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

from pmm_worker.dims import DINOV3_DIM, FACE_DIM, SIGLIP2_DIM
from pmm_worker.probe import model_files

CUDA = "CUDAExecutionProvider"
_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32)
_HALF = np.array([0.5, 0.5, 0.5], dtype=np.float32)
FACE_SIDE = 112  # an aligned face
SCENE_SIDE = 224
# KPRPE takes far more GPU memory per item than the others: 32 faces at once took 4.5 GB (8: 1.1 GB), and onnxruntime
# keeps what the largest batch took. With all the models loaded that did not fit in 8 GB, and Windows then moved the
# GPU's memory to and from RAM: a run came to a near standstill.
FACE_BATCH = 8

ort.disable_telemetry_events()  # the Windows builds have them on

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


_gpu_turn = threading.Lock()


class OneAtATime:
    """A session on the GPU that runs only while no other one of this process does. analyze has several GPU threads so
    that one prepares its pictures while another's are on the GPU; two on the GPU at once are no faster, and each
    needs its own working memory there."""

    def __init__(self, session: ort.InferenceSession) -> None:
        self._session = session

    def run(self, *args, **kwargs):
        with _gpu_turn:
            return self._session.run(*args, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._session, name)


def _make_session(path: Path, gpu: bool = True) -> ort.InferenceSession | OneAtATime:
    if not gpu:  # only the search's face models (serve), when the GPU cannot be used
        return ort.InferenceSession(str(path), providers=[CPU])
    _require_cuda_available()
    session = ort.InferenceSession(str(path), providers=[CUDA])
    _check_session(session)
    return OneAtATime(session)


@dataclass(frozen=True)
class RawFace:
    bbox: tuple[float, float, float, float]
    det_score: float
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
            out.append(
                RawFace(
                    bbox=(x1, y1, x2, y2),
                    det_score=float(f.det_score),
                    pose=tuple(float(v) for v in f.pose),
                    kps=np.asarray(f.kps, dtype=np.float32),
                )
            )
        return out


CPU = "CPUExecutionProvider"


def load_face_model(models_dir: Path, gpu: bool = True) -> FaceModel:
    """Finds the faces and their pose. gpu=False (the search, when the GPU is busy or missing): on the CPU only.
    FileNotFoundError when its files are not there: InsightFace would download them."""
    for path in model_files(models_dir)["face"]:
        if not path.is_file():
            raise FileNotFoundError(f"no model file at {path}")
    if gpu:
        _require_cuda_available()
    from insightface.app import FaceAnalysis

    # InsightFace prints the model list to stdout while loading.
    with contextlib.redirect_stdout(io.StringIO()):
        app = FaceAnalysis(
            name="buffalo_l",
            root=str(Path(models_dir) / "insightface"),
            providers=[CUDA] if gpu else [CPU],
            allowed_modules=["detection", "landmark_3d_68"],
        )
        app.prepare(ctx_id=0 if gpu else -1, det_size=(640, 640))
    if gpu:
        for model in app.models.values():
            _check_session(model.session)
            model.session = OneAtATime(model.session)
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

    def __init__(self, session: ort.InferenceSession | OneAtATime) -> None:
        self.session = session

    def embed(self, faces: list[tuple[np.ndarray, np.ndarray]]) -> np.ndarray:
        """One row per face, given as its picture and its RawFace.kps there; float32, L2-normalized."""
        aligned = [align_face(rgb, kps) for rgb, kps in faces]
        return self.embed_aligned([c for c, _ in aligned], [p for _, p in aligned])

    def embed_aligned(self, crops: list[np.ndarray], points: list[np.ndarray]) -> np.ndarray:
        parts = [np.zeros((0, FACE_DIM), dtype=np.float32)]
        for i in range(0, len(crops), FACE_BATCH):
            x = (np.stack(crops[i : i + FACE_BATCH]).astype(np.float32) - 127.5) / 127.5
            feed = {
                "input": np.ascontiguousarray(x.transpose(0, 3, 1, 2)),
                "keypoints": np.stack(points[i : i + FACE_BATCH]).astype(np.float32),
            }
            parts.append(_unit(self.session.run(["embedding"], feed)[0]))
        return np.concatenate(parts)


def load_kprpe(models_dir: Path, gpu: bool = True) -> KprpeModel:
    """gpu=False: on the CPU only (the search, as load_face_model)."""
    return KprpeModel(_make_session(Path(models_dir) / "adaface-vitb-kprpe-wf12m" / "model.onnx", gpu))


class SceneModel:
    """A picture's embedding from a vision transformer with a pooler_output: SigLIP2-base or DINOv3-base."""

    def __init__(
        self, session: ort.InferenceSession | OneAtATime, mean: np.ndarray, std: np.ndarray, dim: int
    ) -> None:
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
