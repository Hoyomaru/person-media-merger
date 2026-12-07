"""pmm tags: GPU falls back to the CPU, and a bad vocabulary or a busy feature store ends in words, not a traceback."""
from __future__ import annotations

import dataclasses

import pytest

from pmm import cli
from pmm.config import Root, default_settings


@pytest.fixture
def setup(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    settings = dataclasses.replace(default_settings([Root("R", str(root), "unsorted")]), data_dir=tmp_path / "data")
    monkeypatch.setattr("pmm.config.load_settings", lambda p: settings)
    loads: list[bool] = []
    monkeypatch.setattr("pmm.tags.model.load_tag_model", lambda d, n, gpu=True: loads.append(gpu) or object())
    monkeypatch.setattr("pmm.tags.run.run_tags", lambda *a, **k: None)
    return settings, loads


def test_gpu_failure_falls_back_to_cpu(setup, monkeypatch, capsys):
    _, _ = setup
    loads: list[bool] = []

    def load(d, n, gpu=True):
        loads.append(gpu)
        if gpu:
            raise RuntimeError("CUDA not available")
        return object()

    monkeypatch.setattr("pmm.tags.model.load_tag_model", load)
    assert cli._cmd_tags("x.toml") == 0
    assert loads == [True, False]
    assert "CPU" in capsys.readouterr().out


def test_cpu_flag_forces_cpu(setup):
    _, loads = setup
    assert cli._cmd_tags("x.toml", cpu=True) == 0
    assert loads == [False]


def test_bad_vocab_is_a_message(setup, monkeypatch, capsys):
    def boom(*a, **k):
        raise ValueError("語彙ファイル v.toml を読めません: x")

    monkeypatch.setattr("pmm.tags.run.run_tags", boom)
    assert cli._cmd_tags("x.toml") == 1
    err = capsys.readouterr().err
    assert "語彙ファイル" in err and "Traceback" not in err


def test_second_writer_is_a_message(setup, monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("feature store is in use by another writer")

    monkeypatch.setattr("pmm.tags.run.run_tags", boom)
    assert cli._cmd_tags("x.toml") == 1
    err = capsys.readouterr().err
    assert "同時" in err and "Traceback" not in err and "feature store" not in err
