"""uv.lock must never bring back the CPU builds that insightface depends on (they replace the GPU onnxruntime / the
headless OpenCV). pyproject.toml removes them with [tool.uv] exclude-dependencies; this catches a lock made without it."""
import tomllib
from pathlib import Path

LOCK = Path(__file__).resolve().parent.parent / "uv.lock"


def _names() -> set[str]:
    with LOCK.open("rb") as f:
        return {p["name"] for p in tomllib.load(f)["package"]}


def test_uv_lock_has_no_cpu_builds():
    names = _names()
    assert "onnxruntime" not in names
    assert "opencv-python" not in names


def test_uv_lock_has_gpu_builds():
    names = _names()
    assert "onnxruntime-gpu" in names
    assert "opencv-python-headless" in names


def test_pyproject_requires_a_uv_that_knows_exclude_dependencies():
    # an older uv ignores [tool.uv] exclude-dependencies with only a warning; `uv lock` would then bring the CPU builds back
    with (LOCK.parent / "pyproject.toml").open("rb") as f:
        uv = tomllib.load(f)["tool"]["uv"]
    assert "exclude-dependencies" in uv
    assert uv.get("required-version") == ">=0.13.12"
