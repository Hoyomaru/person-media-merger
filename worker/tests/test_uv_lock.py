"""worker/uv.lock must never bring in the CPU builds that insightface depends on (M1 plan, section 3; the same rule
as the old pmm's tests/test_uv_lock.py). pyproject.toml removes them with [tool.uv] exclude-dependencies."""

import tomllib
from pathlib import Path

WORKER = Path(__file__).resolve().parents[1]


def test_uv_lock_has_no_cpu_builds():
    with (WORKER / "uv.lock").open("rb") as f:
        names = {p["name"] for p in tomllib.load(f)["package"]}
    assert "onnxruntime" not in names
    assert "opencv-python" not in names


def test_pyproject_excludes_them_and_requires_a_uv_that_knows_how():
    # an older uv ignores [tool.uv] exclude-dependencies with only a warning; `uv lock` would then bring them in
    with (WORKER / "pyproject.toml").open("rb") as f:
        uv = tomllib.load(f)["tool"]["uv"]
    assert set(uv["exclude-dependencies"]) >= {"onnxruntime", "opencv-python"}
    assert uv.get("required-version") == ">=0.13.12"
