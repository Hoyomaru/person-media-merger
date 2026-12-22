"""`prune` (M5 plan 5.6): the older models' files go, and nothing else. Made-up files in a made-up data_dir."""

import subprocess
from pathlib import Path

import pytest
from conftest import run_worker
from pmm_worker import probe, prune
from pmm_worker.dims import KIND_DIMS

OLD = {
    "features/dino/00001.f16": 10,
    "features/dino/00003.f16": 20,
    "features/dino/.writer.lock": 0,
    "features/face/00002.f16": 30,
    "models/dinov2-small/model.onnx": 40,
    "models/dinov2-small/model_fp16.onnx": 50,
    "models/siglip2/vision_model.onnx": 60,
    "models/siglip2/tokenizer.json": 70,
    "models/insightface/models/buffalo_l.zip": 80,
    "models/insightface/models/buffalo_l/w600k_r50.onnx": 90,
    "models/insightface/models/buffalo_l/genderage.onnx": 100,
}


def put(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def tree(data_dir: Path) -> set[str]:
    """Everything but what a run itself makes."""
    out = {p.relative_to(data_dir).as_posix() for p in data_dir.rglob("*")}
    return {p for p in out if not p.startswith(("pmm.sqlite", "worker-gpu.lock"))}


@pytest.fixture
def filled(data_dir) -> tuple[Path, set[str]]:
    """A data_dir with the older files and those of now; the tree without the older ones."""
    for paths in probe.model_files(data_dir / "models").values():
        for p in paths:
            put(p, 5)
    for kind in KIND_DIMS:
        put(data_dir / "features" / kind / "00009.f16", 5)
    for rel in ("thumbs/0/1.jpg", "crops/1.jpg", "backups/pmm-v4-20261222-000000.sqlite", "pmm.toml"):
        put(data_dir / rel, 0)
    keep = tree(data_dir)
    for rel, size in OLD.items():
        put(data_dir / rel, size)
    return data_dir, keep


def run(protocol, data_dir: Path, *args: str) -> tuple[dict, list[dict]]:
    code, lines, err = run_worker(protocol, "prune", "--data-dir", data_dir, *args)
    assert code == 0, err
    return lines[-2], [x for x in lines if x["t"] == "item"]


def test_the_list_first_then_only_those_files_go(protocol, filled):
    data_dir, keep = filled
    before = tree(data_dir)
    listed, items = run(protocol, data_dir, "--dry-run")
    assert tree(data_dir) == before and items == []
    assert (listed["dry_run"], listed["files"], listed["bytes"]) == (True, len(OLD), sum(OLD.values()))
    assert listed["places"][0] == {"path": "features\\dino", "files": 3, "bytes": 30}

    gone, items = run(protocol, data_dir)
    assert tree(data_dir) == keep and items == []
    assert gone["dry_run"] is False and gone["places"] == listed["places"] and gone["errors"] == 0
    assert probe.missing_models(data_dir / "models") == {}  # all that analysis needs is there

    again, _ = run(protocol, data_dir)
    assert again["files"] == 0 and again["places"] == [] and tree(data_dir) == keep


def test_what_it_does_not_know_stays_with_its_folder(protocol, filled):
    data_dir, keep = filled
    mine = {"features/face/notes.txt", "features/dino/1.f16", "models/siglip2/other/a.onnx"}
    for rel in mine:
        put(data_dir / rel, 1)
    _, items = run(protocol, data_dir)
    assert {x["path"] for x in items} == {
        str(data_dir / p) for p in ("features/face/notes.txt", "features/dino/1.f16", "models/siglip2/other")
    }
    left = tree(data_dir) - keep
    assert left == mine | {"features/face", "features/dino", "models/siglip2", "models/siglip2/other"}


def test_models_kept_elsewhere_are_left_alone(protocol, filled, tmp_path):
    data_dir, _ = filled
    elsewhere = tmp_path / "shared"
    put(elsewhere / "dinov2-small" / "model.onnx", 7)
    (data_dir / "pmm.toml").write_text(
        f"[analysis]\nmodels_dir = '{elsewhere}'\n[[roots]]\nname = 'R'\npath = '{tmp_path}'\nkind = 'genre'\n",
        encoding="utf-8",
    )
    got, _ = run(protocol, data_dir)
    assert [p["path"] for p in got["places"]] == ["features\\dino", "features\\face"]
    assert (elsewhere / "dinov2-small" / "model.onnx").is_file()
    assert (data_dir / "models" / "dinov2-small" / "model.onnx").is_file()


def test_a_junction_is_not_followed(protocol, data_dir, tmp_path):
    outside = tmp_path / "outside"
    put(outside / "00001.f16", 5)
    (data_dir / "features").mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", data_dir / "features" / "dino", outside], check=True, capture_output=True
    )
    got, _ = run(protocol, data_dir)
    assert got["files"] == 0 and (outside / "00001.f16").is_file()


def test_the_older_names_are_none_of_those_in_use(tmp_path):
    needed = {p for paths in probe.model_files(tmp_path).values() for p in paths}
    old = {tmp_path / folder / n for folder, names in prune.OLD_MODELS.items() for n in names}
    assert not needed & old
