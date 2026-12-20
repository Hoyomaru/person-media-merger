"""`probe` (design doc 4.3): can this machine analyse? The model files, PyAV's decoders and CUDA, then the GPU's name
and memory and how long each model takes to load and to run once. Reads the models only; writes nothing.

The model files are checked before anything heavy is imported, so a missing model is a quick exit code 4 (and
InsightFace never gets the chance to download buffalo_l into models_dir). The newer models' files may be missing: they
are copied into models_dir later than the app is updated (models plan 3.19), so that is only a warning.
"""

import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import ExitCode, WorkerError
from pmm_worker.protocol import Emitter

CUDA = "CUDAExecutionProvider"
# the buffalo_l modules analysis loads (analysis/models.py: detection, recognition, landmark_3d_68)
FACE_FILES = ("det_10g.onnx", "w600k_r50.onnx", "1k3d68.onnx")
# the video codecs the old pmm's check-env decoded
CODECS = ("h264", "hevc", "av1")


def model_files(models_dir: Path, use_fp16: bool) -> dict[str, list[Path]]:
    """The files each model needs, where analysis/models.py reads them."""
    face_dir = models_dir / "insightface" / "models" / "buffalo_l"
    return {
        "face": [face_dir / name for name in FACE_FILES],
        "dino": [models_dir / "dinov2-small" / ("model_fp16.onnx" if use_fp16 else "model.onnx")],
    }


def new_model_files(models_dir: Path) -> dict[str, list[Path]]:
    """The files of the models plan's models (docs/rewrite-models-plan.md)."""
    dinov3 = models_dir / "dinov3-base"
    return {
        "face_kprpe": [models_dir / "adaface-vitb-kprpe-wf12m" / "model.onnx"],
        "siglip2": [models_dir / "siglip2-base" / "model.onnx"],
        "dinov3": [dinov3 / "model.onnx", dinov3 / "model.onnx_data"],
    }


def missing_new_models(models_dir: Path) -> dict[str, list[Path]]:
    """The newer models that cannot be loaded, each with its files that are not there."""
    files = new_model_files(models_dir)
    return {name: gone for name, paths in files.items() if (gone := [p for p in paths if not p.is_file()])}


@dataclass(frozen=True)
class Model:
    """How to load one model and run it once on a blank picture."""

    load: Callable[[], Any]
    run: Callable[[Any], Any]


@dataclass(frozen=True)
class Machine:
    """What probe asks of the machine: the real one by default, a made-up one in the tests."""

    providers: Callable[[], list[str]]  # onnxruntime's providers once the CUDA DLLs are loaded
    gpu: Callable[[], dict[str, Any] | None]  # the GPU's name and memory, None if nvidia-smi cannot tell
    models: Callable[[Path, bool], dict[str, Model]]


def _providers() -> list[str]:
    import onnxruntime as ort

    from pmm_worker.analysis.models import preload_cuda

    preload_cuda()
    return list(ort.get_available_providers())


def _gpu() -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if proc.returncode != 0:
            return None
        name, total = (s.strip() for s in proc.stdout.strip().splitlines()[0].rsplit(",", 1))
        return {"name": name, "vram_mb": int(total)}
    except OSError, ValueError, IndexError, subprocess.SubprocessError:
        return None


def _models(models_dir: Path, use_fp16: bool) -> dict[str, Model]:
    import numpy as np

    from pmm_worker.analysis.models import load_dino, load_dinov3, load_face_model, load_kprpe, load_siglip2

    blank = np.zeros((224, 224, 3), dtype=np.uint8)
    points = np.array([[80, 90], [144, 90], [112, 125], [86, 160], [138, 160]], dtype=np.float32)
    return {
        "face": Model(lambda: load_face_model(models_dir), lambda m: m.detect(np.zeros((640, 640, 3), dtype=np.uint8))),
        "dino": Model(lambda: load_dino(models_dir, use_fp16), lambda m: m.embed([blank])),
        "face_kprpe": Model(lambda: load_kprpe(models_dir), lambda m: m.embed(blank, [points])),
        "siglip2": Model(lambda: load_siglip2(models_dir), lambda m: m.embed([blank])),
        "dinov3": Model(lambda: load_dinov3(models_dir), lambda m: m.embed([blank])),
    }


REAL = Machine(_providers, _gpu, _models)


def _pyav(emit: Emitter) -> dict[str, Any]:
    import av

    decoders = {}
    for name in CODECS:
        try:
            av.codec.Codec(name, "r")
            decoders[name] = True
        except av.codec.codec.UnknownCodecError:
            decoders[name] = False
            emit.item("warn", f"PyAV に {name} のデコーダーがありません（その動画は解析できません）")
    return {"version": av.__version__, "decoders": decoders}


def check_model_files(models_dir: Path, use_fp16: bool) -> None:
    """Exit code 4 when a model file is missing (before anything heavy is imported; analyze checks this too)."""
    files = model_files(models_dir, use_fp16)
    missing = [p for paths in files.values() for p in paths if not p.is_file()]
    if missing:
        raise WorkerError(
            ExitCode.BAD_ARGS,
            "config",
            f"モデルファイルがありません（{models_dir}）。設定の analysis.models_dir か data_dir の models を確かめてください",
            "missing: " + ", ".join(str(p) for p in missing),
        )


def probe(
    models_dir: Path, use_fp16: bool, emit: Emitter, cancel: CancelWatch, machine: Machine = REAL
) -> dict[str, Any]:
    """Returns the `result` summary; a missing model is exit code 4, no CUDA exit code 2."""
    emit.phase("check", "モデルファイルと CUDA の確認", None)
    check_model_files(models_dir, use_fp16)
    missing = missing_new_models(models_dir)
    if missing:
        names = "、".join(str(p.relative_to(models_dir)) for paths in missing.values() for p in paths)
        emit.item("warn", f"新しいモデルのファイルがまだありません（{models_dir}）: {names}")
    pyav = _pyav(emit)
    cancel.check()
    providers = machine.providers()
    if CUDA not in providers:
        raise WorkerError(
            ExitCode.GPU_ABORTED,
            "gpu",
            "CUDA が使えません。GPU のドライバーと onnxruntime-gpu を確かめてください",
            f"available providers: {providers}",
        )
    gpu = machine.gpu()
    models = {name: m for name, m in machine.models(models_dir, use_fp16).items() if name not in missing}
    emit.phase("load_models", "モデルを読み込み中", len(models))
    timings: dict[str, dict[str, float]] = {}
    for done, (name, model) in enumerate(models.items(), start=1):
        cancel.check()
        started = time.perf_counter()
        loaded = model.load()
        loaded_at = time.perf_counter()
        model.run(loaded)
        timings[name] = {
            "load_s": round(loaded_at - started, 3),
            "first_run_s": round(time.perf_counter() - loaded_at, 3),
        }
        emit.progress("load_models", done, len(models), force=done == len(models))
    return {
        "models_dir": str(models_dir),
        "use_fp16": use_fp16,
        "providers": providers,
        "gpu": gpu,
        "pyav": pyav,
        "models": timings,
        "missing_models": sorted(missing),
    }
