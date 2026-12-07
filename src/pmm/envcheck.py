"""`pmm check-env`: verify the GPU stack, record FP16 / speed numbers, and check that the NAS folders and the
TrueNAS snapshot check answer. Each check is isolated."""
from __future__ import annotations

import importlib.metadata as md
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from pmm.config import Settings

FP16_MIN_COS = 0.99
N_EMBED_IMAGES = 256
EMBED_BATCH = 32
N_DETECT_FRAMES = 200
MIN_ORT_GPU = (1, 27)

NAME_PY = "Python 3.14"
NAME_ORT = "onnxruntime パッケージ"
NAME_CUDA = "CUDAExecutionProvider"
NAME_MODELS = "顔・DINOv2・SigLIP 2 の同時読み込みと推論"
NAME_CODECS = "H.264/HEVC/AV1 のデコード"
NAME_FP16 = "DINOv2 fp32 と fp16 の比較"
NAME_FACE = "顔検出の速度（1080p）"
NAME_ROOTS = "最上位フォルダ（roots・target_dir・retreat_dir）に届くか"
NAME_SNAPSHOT = "TrueNAS のスナップショットを確かめられるか"


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    detail: str


def check_python(version: tuple[int, int] | None = None) -> CheckResult:
    v = tuple(version) if version is not None else tuple(sys.version_info[:2])
    ok = v == (3, 14)
    return CheckResult(NAME_PY, ok, f"Python {v[0]}.{v[1]}" + ("" if ok else "（3.14 が必要）"))


def _version_tuple(text: str) -> tuple[int, int]:
    nums = []
    for p in text.split(".")[:2]:
        digits = "".join(ch for ch in p if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 2:
        nums.append(0)
    return nums[0], nums[1]


def check_onnxruntime_packages() -> CheckResult:
    problems: list[str] = []
    try:
        md.distribution("onnxruntime")
        problems.append("CPU 版 onnxruntime が入っている（削除が必要）")
    except md.PackageNotFoundError:
        pass
    info = ""
    try:
        version = md.distribution("onnxruntime-gpu").version
        info = f"onnxruntime-gpu {version}"
        if _version_tuple(version) < MIN_ORT_GPU:
            problems.append(f"onnxruntime-gpu {version} は 1.27 未満")
    except md.PackageNotFoundError:
        problems.append("onnxruntime-gpu が入っていない")
    if problems:
        return CheckResult(NAME_ORT, False, "; ".join(problems))
    return CheckResult(NAME_ORT, True, info + "、CPU 版なし")


def check_cuda_provider() -> CheckResult:
    from pmm.analysis.models import preload_cuda

    preload_cuda()
    import onnxruntime as ort

    providers = ort.get_available_providers()
    return CheckResult(NAME_CUDA, "CUDAExecutionProvider" in providers, ", ".join(providers))


def _gpu_memory_mb() -> int | None:
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=20,
        )
        if proc.returncode != 0:
            return None
        return int(proc.stdout.strip().splitlines()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def _t1_rgb() -> np.ndarray:
    import cv2
    from insightface.data import get_image

    return cv2.cvtColor(get_image("t1"), cv2.COLOR_BGR2RGB)


def check_models_together(models_dir: Path) -> CheckResult:
    from pmm.analysis.models import load_dino, load_face_model, load_siglip_vision
    from pmm.tags.model import MODEL_NAMES, load_tag_model

    before = _gpu_memory_mb()
    face = load_face_model(models_dir)
    dino = load_dino(models_dir, fp16=False)
    siglip = load_siglip_vision(models_dir)
    after = _gpu_memory_mb()
    img = _t1_rgb()
    faces = face.detect(img)
    if not faces:
        raise RuntimeError("顔モデルが t1 画像で顔を検出できなかった")
    emb = dino.embed([img])
    if emb.shape != (1, 384) or not np.isfinite(emb).all():
        raise RuntimeError(f"DINOv2 の出力が不正: shape={emb.shape}")
    pix = np.zeros((1, 3, 224, 224), dtype=np.float32)
    out = siglip.run(None, {siglip.get_inputs()[0].name: pix})
    if not out or not np.isfinite(out[0]).all():
        raise RuntimeError("SigLIP 2 の出力が不正")
    # the text side and the probability (stage 1c-2): a sentence through text_model.onnx, logit.json finite
    tag = load_tag_model(models_dir, MODEL_NAMES[0])  # the siglip2 folder this check reads below
    tv = tag.embed_images([img])
    tt = tag.embed_texts(["a photo of a person"])
    tp = tag.prob(tv, tt)
    if tv.shape != (1, tag.dim) or tt.shape != (1, tag.dim) or not np.isfinite(tp).all() or not ((tp >= 0) & (tp <= 1)).all():
        raise RuntimeError("SigLIP 2 の文の側の出力が不正")
    logit = json.loads((Path(models_dir) / "siglip2" / "logit.json").read_text(encoding="utf-8"))
    if not all(np.isfinite(float(logit[k])) for k in ("scale", "bias")):
        raise RuntimeError("logit.json の値が数ではありません")
    if before is None or after is None:
        mem = "GPU メモリ: nvidia-smi で取得できず（記録なし）"
    else:
        mem = f"GPU メモリ使用量 {before} MB -> {after} MB（読み込み後、+{after - before} MB）"
    return CheckResult(NAME_MODELS, True, f"顔 {len(faces)} 件検出、DINOv2/SigLIP 2（画像・文）推論 OK、{mem}")


def check_video_codecs() -> CheckResult:
    from pmm.media.frames import iter_keyframes
    from pmm.media.synth import make_video

    codecs = [("H.264", ["libx264"]), ("HEVC", ["libx265"]), ("AV1", ["libsvtav1", "libaom-av1"])]
    notes: list[str] = []
    failures: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        for label, encoders in codecs:
            path = Path(tmp) / f"{label.replace('.', '')}.mp4"
            err = ""
            used = None
            for enc in encoders:
                try:
                    make_video(path, seconds=4, fps=30, size=(320, 180), codec=enc, gop=30)
                    used = enc
                    break
                except FileNotFoundError:
                    return CheckResult(NAME_CODECS, False, "ffmpeg が見つからない（PATH を確認）")
                except RuntimeError as e:
                    err = str(e)
            if used is None:
                failures.append(f"{label}: 動画の生成に失敗 ({err[:200]})")
                continue
            try:
                frames = list(iter_keyframes(str(path), [0.5, 2.0]))
            except Exception as e:  # noqa: BLE001 - each sample's failure is listed
                failures.append(f"{label}: デコード失敗 ({e})")
                continue
            if not frames:
                failures.append(f"{label}: フレームが取れない")
            else:
                notes.append(f"{label}({used}) {len(frames)} 枚")
    return CheckResult(NAME_CODECS, not failures, "; ".join(notes + failures))


def _synthetic_images(n: int) -> list[np.ndarray]:
    import cv2

    base = _t1_rgb()
    rng = np.random.default_rng(12345)
    h, w = base.shape[:2]
    out: list[np.ndarray] = []
    for i in range(n):
        if i % 4 == 3:
            small = rng.integers(0, 256, size=(12, 16, 3), dtype=np.uint8)
            out.append(cv2.resize(small, (640, 480), interpolation=cv2.INTER_CUBIC))
            continue
        ch = int(rng.integers(300, h + 1))
        cw = int(rng.integers(300, w + 1))
        y = int(rng.integers(0, h - ch + 1))
        x = int(rng.integers(0, w - cw + 1))
        crop = base[y : y + ch, x : x + cw]
        scale = float(rng.uniform(0.5, 1.0))
        out.append(cv2.resize(crop, (max(224, int(cw * scale)), max(224, int(ch * scale)))))
    return out


def _timed_embed(model, images: list[np.ndarray]) -> tuple[float, np.ndarray]:
    model.embed(images[:EMBED_BATCH])  # warm-up, not timed
    t0 = time.perf_counter()
    parts = [model.embed(images[i : i + EMBED_BATCH]) for i in range(0, len(images), EMBED_BATCH)]
    return time.perf_counter() - t0, np.concatenate(parts)


def check_fp16_benchmark(models_dir: Path) -> CheckResult:
    from pmm.analysis.models import load_dino

    images = _synthetic_images(N_EMBED_IMAGES)
    t32, e32 = _timed_embed(load_dino(models_dir, fp16=False), images)
    t16, e16 = _timed_embed(load_dino(models_dir, fp16=True), images)
    cos = np.sum(e32 * e16, axis=1) / (np.linalg.norm(e32, axis=1) * np.linalg.norm(e16, axis=1))
    min_cos = float(cos.min())
    verdict = "fp16 を使ってよい" if min_cos >= FP16_MIN_COS else "fp16 は使わない（fp32 を使う）"
    n = len(images)
    detail = (
        f"{n} 枚 fp32 {t32 / n * 1000:.2f} ms/枚、fp16 {t16 / n * 1000:.2f} ms/枚、"
        f"速度比 {t32 / t16:.2f} 倍、cos 最小 {min_cos:.5f} -> {verdict}"
    )
    return CheckResult(NAME_FP16, True, detail)


def check_face_speed(models_dir: Path) -> CheckResult:
    from pmm.analysis.models import load_face_model

    base = _t1_rgb()
    h, w = base.shape[:2]
    frames = []
    for i in range(N_DETECT_FRAMES):
        canvas = np.full((1080, 1920, 3), 20 + (i % 7) * 10, dtype=np.uint8)
        y0 = min(1080 - h, (i * 3) % 190)
        x0 = min(1920 - w, (i * 5) % 640)
        canvas[y0 : y0 + h, x0 : x0 + w] = base
        frames.append(canvas)
    face = load_face_model(models_dir)
    face.detect(frames[0])  # warm-up, not timed
    t0 = time.perf_counter()
    found = sum(len(face.detect(f)) for f in frames)
    dt = time.perf_counter() - t0
    n = len(frames)
    return CheckResult(NAME_FACE, found > 0, f"{n} 枚 {dt / n * 1000:.1f} ms/枚（検出 計{found} 件）")


def check_roots(settings: Settings) -> CheckResult:
    """Each root (with [people] target_dir, which loads as one) and [move] retreat_dir can be seen: the folder, or
    for one not made yet, the folder above it. Only the folders themselves are asked, nothing is listed."""
    from pmm.scan.scanner import root_answers

    bad: list[str] = []
    later: list[str] = []
    places = [(r.name, r.path) for r in settings.roots]
    if settings.move.retreat_dir:
        places.append(("[move] retreat_dir", settings.move.retreat_dir))
    for name, path in places:
        if Path(path).is_dir():
            continue
        (later if root_answers(path) else bad).append(f"{name}（{path}）")
    if bad:
        return CheckResult(NAME_ROOTS, False, "届きません: " + "、".join(bad)
                           + "。NAS と共有がつながっているか、パスの書き方を確かめてください")
    note = f"。まだないフォルダ（最初の移動で作られます）: {'、'.join(later)}" if later else ""
    return CheckResult(NAME_ROOTS, True, f"{len(places)} か所すべて見えます{note}")


def check_snapshot(settings: Settings, checker=None) -> CheckResult:
    """The same check a move runs before it starts (TrueNAS API key, certificate, datasets, a fresh snapshot), so
    a mistake in [snapshot] shows here instead of on the move page."""
    if checker is None:
        from pmm.move.snapshot import SnapshotChecker

        checker = SnapshotChecker(settings)
    st = checker.check()
    if st.ok:
        return CheckResult(NAME_SNAPSHOT, True, f"確かめられました（最新: {st.newest_name}）")
    return CheckResult(NAME_SNAPSHOT, False, st.message or "確かめられません")


def _run_check(name: str, fn: Callable[[], CheckResult]) -> CheckResult:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - each check is isolated
        return CheckResult(name, False, f"{type(e).__name__}: {e}")


def _render_report(results: list[CheckResult]) -> str:
    def cell(s: str) -> str:
        return s.replace("|", "\\|").replace("\n", " ")

    lines = [
        "# 動作確認レポート",
        "",
        f"実行日時: {datetime.now():%Y-%m-%d %H:%M}",
        "",
        "| 項目 | 結果 | 詳細 |",
        "|---|---|---|",
    ]
    for r in results:
        lines.append(f"| {cell(r.name)} | {'OK' if r.ok else 'NG'} | {cell(r.detail)} |")
    lines.append("")
    lines.append("全項目 OK" if all(r.ok for r in results) else "NG の項目あり")
    return "\n".join(lines) + "\n"


def run_env_check(settings: Settings, report_path: Path, models_dir: Path | None = None,
                  snapshot_checker=None) -> list[CheckResult]:
    models = Path(models_dir) if models_dir is not None else settings.models_dir
    cuda = _run_check(NAME_CUDA, check_cuda_provider)

    def gpu(name: str, fn: Callable[[Path], CheckResult]) -> CheckResult:
        if not cuda.ok:
            return CheckResult(name, False, "CUDA が使えないため実行しない")
        return _run_check(name, lambda: fn(models))

    results = [
        _run_check(NAME_PY, check_python),
        _run_check(NAME_ORT, check_onnxruntime_packages),
        cuda,
        gpu(NAME_MODELS, check_models_together),
        _run_check(NAME_CODECS, check_video_codecs),
        gpu(NAME_FP16, check_fp16_benchmark),
        gpu(NAME_FACE, check_face_speed),
        _run_check(NAME_ROOTS, lambda: check_roots(settings)),
        _run_check(NAME_SNAPSHOT, lambda: check_snapshot(settings, snapshot_checker)),
    ]
    report_path = Path(report_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(_render_report(results), encoding="utf-8")
    return results
