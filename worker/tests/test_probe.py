"""probe (design doc 4.3): made-up model files and a made-up machine, except the gpu test, which loads the real
models from PMM_MODELS_DIR (a copy the owner made; never the old data_dir itself)."""

import os
from pathlib import Path
from typing import Any

import pytest
from conftest import Lines, run_worker
from pmm_worker import probe
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled, ExitCode, WorkerError


MODELS = ("face", "face_kprpe", "siglip2", "dinov3")


def put_models(models_dir: Path) -> None:
    for paths in probe.model_files(models_dir).values():
        for p in paths:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"not a real model")


def machine(providers: list[str], calls: list[str]) -> probe.Machine:
    def models(models_dir: Path) -> dict[str, probe.Model]:
        def model(name: str) -> probe.Model:
            return probe.Model(lambda: calls.append(f"load {name}") or name, lambda m: calls.append(f"run {m}"))

        return {name: model(name) for name in MODELS}

    return probe.Machine(lambda: providers, lambda: {"name": "Made-up GPU", "vram_mb": 8192}, models)


def test_probe_reports_the_gpu_decoders_and_model_times(tmp_path, out: Lines):
    put_models(tmp_path)
    calls: list[str] = []
    summary = probe.probe(tmp_path, out.emit, CancelWatch(), machine([probe.CUDA, "CPUExecutionProvider"], calls))
    out.emit.result(summary)  # the summary must be a valid result line
    assert calls == [f"{what} {name}" for name in MODELS for what in ("load", "run")]
    assert summary["gpu"] == {"name": "Made-up GPU", "vram_mb": 8192}
    assert summary["models_dir"] == str(tmp_path)
    assert set(summary["models"]) == set(MODELS) and summary["missing_models"] == []
    assert all(t["load_s"] >= 0 and t["first_run_s"] >= 0 for t in summary["models"].values())
    # the worker's own PyAV decodes the codecs the old pmm checked
    assert summary["pyav"]["decoders"] == dict.fromkeys(probe.CODECS, True) and out.items() == []
    assert [x["id"] for x in out.lines if x["t"] == "phase"] == ["check", "load_models"]


def test_missing_newer_models_are_a_warning_and_the_rest_still_runs(tmp_path, out: Lines):
    put_models(tmp_path)
    (tmp_path / "dinov3-base" / "model.onnx_data").unlink()  # the weights: model.onnx alone cannot be loaded
    (tmp_path / "siglip2-base" / "model.onnx").unlink()
    calls: list[str] = []
    summary = probe.probe(tmp_path, out.emit, CancelWatch(), machine([probe.CUDA], calls))
    assert list(summary["models"]) == ["face", "face_kprpe"] and summary["missing_models"] == ["dinov3", "siglip2"]
    assert calls[-1] == "run face_kprpe"
    (item,) = out.items()
    assert item["level"] == "warn" and "model.onnx_data" in item["message"] and "siglip2-base" in item["message"]


def test_one_of_the_two_models_that_tell_faces_apart_is_enough(tmp_path, out: Lines):
    old, new = (probe.model_files(tmp_path)[name][0] for name in ("face_buffalo", "face_kprpe"))
    for gone, name in (
        (old, "face_buffalo"),
        (new, "face_kprpe"),
    ):  # as after the switch, and before the new files came
        put_models(tmp_path)
        gone.unlink()
        summary = probe.probe(tmp_path, out.emit, CancelWatch(), machine([probe.CUDA], []))
        assert summary["missing_models"] == [name] and "face" in summary["models"]
    old.unlink()
    with pytest.raises(WorkerError) as e:
        probe.probe(tmp_path, out.emit, CancelWatch(), machine([probe.CUDA], []))
    assert e.value.code == ExitCode.BAD_ARGS and "w600k_r50.onnx" in e.value.detail


def test_finding_faces_is_always_needed(tmp_path, out: Lines):
    put_models(tmp_path)
    probe.model_files(tmp_path)["face"][0].unlink()
    with pytest.raises(WorkerError) as e:
        probe.probe(tmp_path, out.emit, CancelWatch(), machine([probe.CUDA], []))
    assert e.value.code == ExitCode.BAD_ARGS and "det_10g.onnx" in e.value.detail


def test_no_cuda_is_exit_code_2_before_any_model_loads(tmp_path, out: Lines):
    put_models(tmp_path)
    calls: list[str] = []
    with pytest.raises(WorkerError) as e:
        probe.probe(tmp_path, out.emit, CancelWatch(), machine(["CPUExecutionProvider"], calls))
    assert e.value.code == ExitCode.GPU_ABORTED and e.value.kind == "gpu"
    assert calls == []


def test_cancel_stops_between_models(tmp_path, out: Lines):
    put_models(tmp_path)
    calls: list[str] = []
    cancel = CancelWatch()
    m = machine([probe.CUDA], calls)

    def stop_after_face(models_dir: Path) -> dict[str, probe.Model]:
        got = m.models(models_dir)
        face = got["face"]
        got["face"] = probe.Model(face.load, lambda x: (face.run(x), cancel.cancel()))
        return got

    with pytest.raises(Cancelled):
        probe.probe(tmp_path, out.emit, cancel, probe.Machine(m.providers, m.gpu, stop_after_face))
    assert calls == ["load face", "run face"]


def test_cli_without_models_is_exit_code_4_and_writes_nothing(protocol, tmp_path):
    # no DB and no settings either: probe can run before there is any
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    code, lines, err = run_worker(protocol, "probe", "--data-dir", data_dir)
    assert code == 4, err
    assert [x["t"] for x in lines] == ["hello", "phase", "error", "bye"]
    assert lines[0]["run_id"] is None
    assert lines[2]["kind"] == "config" and "モデルファイルがありません" in lines[2]["message"]
    assert str(data_dir / "models") in lines[2]["message"]
    assert os.listdir(data_dir) == ["worker-gpu.lock"]


def test_cli_reads_models_dir_from_the_settings(protocol, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "pmm.toml").write_text("[analysis]\nmodels_dir = 'models'\n", encoding="utf-8")
    code, lines, _ = run_worker(protocol, "probe", "--data-dir", data_dir)
    assert code == 4 and "models_dir" in lines[-2]["message"]  # a relative path is refused
    elsewhere = tmp_path / "モデル"
    (data_dir / "pmm.toml").write_text(f"[analysis]\nmodels_dir = '{elsewhere}'\n", encoding="utf-8")
    code, lines, _ = run_worker(protocol, "probe", "--data-dir", data_dir)
    assert code == 4 and str(elsewhere) in lines[-2]["message"]


@pytest.mark.gpu
def test_probe_loads_the_real_models(protocol, tmp_path):
    models = os.environ.get("PMM_MODELS_DIR")
    if not models:
        pytest.skip("PMM_MODELS_DIR (a copy of the models folder) is not set")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "pmm.toml").write_text(f"[analysis]\nmodels_dir = '{models}'\n", encoding="utf-8")
    code, lines, err = run_worker(protocol, "probe", "--data-dir", data_dir)
    assert code == 0, err
    result: dict[str, Any] = lines[-2]
    assert probe.CUDA in result["providers"] and result["gpu"] is not None
    missing = probe.missing_models(Path(models))
    assert set(result["models"]) == set(MODELS) - set(missing)
