"""scripts/copy_models.py (models plan 3.19), on made-up files."""

import hashlib
import importlib.util
from pathlib import Path

import pytest
from conftest import REPO

from pmm_worker import probe

_spec = importlib.util.spec_from_file_location("copy_models", REPO / "scripts" / "copy_models.py")
cm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cm)


@pytest.fixture
def made(tmp_path, monkeypatch) -> tuple[Path, Path, Path]:
    """(source, data_dir, models_dir), with the real names and made-up contents."""
    source, data = tmp_path / "source", tmp_path / "data"
    data.mkdir()
    (data / "pmm.toml").write_text("", encoding="utf-8")
    files = {}
    for rel in cm.FILES:
        p = source / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(rel.encode())
        files[rel] = hashlib.sha256(rel.encode()).hexdigest()
    monkeypatch.setattr(cm, "FILES", files)
    return source, data, data / "models"


def run(source: Path, data: Path, *more: str) -> int:
    return cm.main(["--data-dir", str(data), "--source", str(source), *more])


def files_in(d: Path) -> set[str]:
    return {str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()}


def test_it_copies_what_analysis_needs(tmp_path):
    paths = probe.model_files(tmp_path)
    assert {str(p.relative_to(tmp_path)) for name in ("face_kprpe", "siglip2", "dinov3") for p in paths[name]} == set(cm.FILES)


def test_copies_once_and_then_finds_them(made, capsys):
    source, data, models = made
    assert run(source, data, "--check") == 1 and not models.exists()
    assert run(source, data) == 0
    assert files_in(models) == set(cm.FILES)  # no .part left
    times = {p: p.stat().st_mtime_ns for p in models.rglob("*.onnx")}
    assert run(source, data) == 0 and run(source, data, "--check") == 0
    assert {p: p.stat().st_mtime_ns for p in models.rglob("*.onnx")} == times
    assert "写しました" in capsys.readouterr().out


def test_a_file_already_there_is_not_written_over(made, capsys):
    source, data, models = made
    other = models / "siglip2-base" / "model.onnx"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"something else")
    assert run(source, data) == 1
    assert other.read_bytes() == b"something else" and "上書きしません" in capsys.readouterr().out
    assert files_in(models) == set(cm.FILES)  # the others are copied


def test_a_broken_source_is_not_put_in_place(made):
    source, data, models = made
    (source / "dinov3-base" / "model.onnx_data").write_bytes(b"cut")
    assert run(source, data) == 1
    assert files_in(models) == set(cm.FILES) - {r"dinov3-base\model.onnx_data"}


def test_nothing_is_copied_when_the_source_lacks_one(made):
    source, data, models = made
    (source / "dinov3-base" / "model.onnx_data").unlink()
    assert run(source, data) == 1 and not models.exists()


def test_the_settings_say_where(made, tmp_path):
    source, data, models = made
    (data / "pmm.toml").write_text(f"[analysis]\nmodels_dir = '{tmp_path / 'elsewhere'}'\n", encoding="utf-8")
    assert run(source, data) == 0
    assert files_in(tmp_path / "elsewhere") == set(cm.FILES) and not models.exists()
    (data / "pmm.toml").unlink()
    assert run(source, data) == 1
