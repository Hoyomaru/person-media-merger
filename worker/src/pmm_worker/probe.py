"""`probe` (design doc 4.3): can this machine analyse? The model files, PyAV's decoders and CUDA, then the GPU's name
and memory and how long each model takes to load and to run once. Reads the models only; writes nothing.

The model files are checked before anything heavy is imported, so a missing model is a quick exit code 4 (and
InsightFace never gets the chance to download buffalo_l into models_dir). Which models analysis needs depends on
meta.face_model (models plan 3.17), and probe runs without a DB: it only insists on finding faces and on one of the two
models that tell them apart. Any other missing file is a warning.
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
# the models plan's: analysis uses all three or none
NEW_MODELS = ("face_kprpe", "siglip2", "dinov3")
# the video codecs the old pmm's check-env decoded
CODECS = ("h264", "hevc", "av1")


def model_files(models_dir: Path) -> dict[str, list[Path]]:
    """The files each model needs, where analysis/models.py reads them. `face` finds the faces and their pose,
    `face_buffalo` (until the switch) and `face_kprpe` tell them apart."""
    buffalo = models_dir / "insightface" / "models" / "buffalo_l"
    dinov3 = models_dir / "dinov3-base"
    return {
        "face": [buffalo / "det_10g.onnx", buffalo / "1k3d68.onnx"],
        "face_buffalo": [buffalo / "w600k_r50.onnx"],
        "face_kprpe": [models_dir / "adaface-vitb-kprpe-wf12m" / "model.onnx"],
        "siglip2": [models_dir / "siglip2-base" / "model.onnx"],
        "dinov3": [dinov3 / "model.onnx", dinov3 / "model.onnx_data"],
    }


def missing_models(models_dir: Path) -> dict[str, list[Path]]:
    """The models that cannot be loaded, each with its files that are not there."""
    files = model_files(models_dir)
    return {name: gone for name, paths in files.items() if (gone := [p for p in paths if not p.is_file()])}


def names_of(missing: dict[str, list[Path]], models_dir: Path) -> str:
    return "、".join(str(p.relative_to(models_dir)) for paths in missing.values() for p in paths)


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
    models: Callable[[Path], dict[str, Model]]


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


def _models(models_dir: Path) -> dict[str, Model]:
    import numpy as np

    from pmm_worker.analysis.models import load_dinov3, load_face_model, load_kprpe, load_siglip2

    blank = np.zeros((224, 224, 3), dtype=np.uint8)
    points = np.array([[80, 90], [144, 90], [112, 125], [86, 160], [138, 160]], dtype=np.float32)
    return {
        "face": Model(lambda: load_face_model(models_dir), lambda m: m.detect(np.zeros((640, 640, 3), dtype=np.uint8))),
        "face_kprpe": Model(lambda: load_kprpe(models_dir), lambda m: m.embed([(blank, points)])),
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


def check_model_files(models_dir: Path, needed: tuple[str, ...]) -> None:
    """Exit code 4 when a file of these models is missing (before anything heavy is imported)."""
    gone = missing_models(models_dir)
    missing = [p for name in needed for p in gone.get(name, [])]
    if missing:
        raise WorkerError(
            ExitCode.BAD_ARGS,
            "config",
            f"モデルファイルがありません（{models_dir}）。設定の analysis.models_dir か data_dir の models を確かめてください",
            "missing: " + ", ".join(str(p) for p in missing),
        )


def models_for(models_dir: Path, face_model: str) -> dict[str, list[Path]]:
    """What analysis does with the files there are (models plan 3.17). Until the switch (meta.face_model 'buffalo_l')
    buffalo_l tells the faces apart, and the new models run beside it if every file of theirs is there: returns
    those that are not (then analysis does without the new ones, as before). After the switch the new models are
    needed and w600k_r50.onnx is not. Exit code 4 when a needed file is missing."""
    if face_model != "buffalo_l":
        check_model_files(models_dir, ("face", *NEW_MODELS))
        return {}
    check_model_files(models_dir, ("face", "face_buffalo"))
    return {name: paths for name, paths in missing_models(models_dir).items() if name in NEW_MODELS}


def probe(models_dir: Path, emit: Emitter, cancel: CancelWatch, machine: Machine = REAL) -> dict[str, Any]:
    """Returns the `result` summary; a missing model is exit code 4, no CUDA exit code 2."""
    emit.phase("check", "モデルファイルと CUDA の確認", None)
    check_model_files(models_dir, ("face",))
    missing = missing_models(models_dir)
    if "face_buffalo" in missing and "face_kprpe" in missing:
        check_model_files(models_dir, ("face_buffalo", "face_kprpe"))
    if missing:
        emit.item("warn", f"ないモデルのファイルがあります（{models_dir}）: {names_of(missing, models_dir)}")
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
    models = {name: m for name, m in machine.models(models_dir).items() if name not in missing}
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
        "providers": providers,
        "gpu": gpu,
        "pyav": pyav,
        "models": timings,
        "missing_models": sorted(missing),
    }
