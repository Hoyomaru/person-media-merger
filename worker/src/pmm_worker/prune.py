"""`prune [--dry-run]` (M5 plan 5.6): deletes the files the older models left under data_dir, which nothing reads any more:
the feature shards of DINOv2 and buffalo_l, and the model files of the old pmm. There is no way back.

Only files of the names below go, one by one; a folder goes only when that left it empty. Anything else in those folders
stays and is reported. A link or a junction on the way is not followed. The model files are looked for in
<data_dir>\\models only: a folder the settings name elsewhere may be shared.

The database of now does not know those shards (feature_shards has no such kind since version 5, and the worker opens no
other version), and the command holds the GPU lock, so no analysis is writing.
"""

import os
import re
from pathlib import Path
from typing import Any

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Models
from pmm_worker.dims import KIND_DIMS
from pmm_worker.protocol import Emitter

OLD_KINDS = ("dino", "face")  # features\<kind>: DINOv2's and buffalo_l's
SHARD = re.compile(r"\d{5}\.f16|\.writer\.lock")
BUFFALO = "insightface/models"
OLD_MODELS = {
    "dinov2-small": ("model.onnx", "model_fp16.onnx"),
    "siglip2": ("logit.json", "model.onnx", "text_model.onnx", "tokenizer.json", "vision_model.onnx"),
    BUFFALO: ("buffalo_l.zip",),
    # det_10g and 1k3d68 find the faces: they stay
    f"{BUFFALO}/buffalo_l": ("w600k_r50.onnx", "2d106det.onnx", "genderage.onnx"),
}


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _real_dir(data_dir: Path, rel: str) -> Path | None:
    """The folder `rel` of data_dir, unless it is not there or a part of the way is a link."""
    path = data_dir
    for part in rel.split("/"):
        path = path / part
        if _is_link(path) or not path.is_dir():
            return None
    return path


def _in(folder: Path) -> list[Path]:
    return sorted(folder.iterdir())


def find(data_dir: Path, models: Models) -> tuple[list[tuple[str, list[Path]]], list[Path]]:
    """(folder relative to data_dir, its files to delete) for each folder that has any, and what else is in the folders
    that are the older models' alone."""
    assert not set(OLD_KINDS) & set(KIND_DIMS)
    places: list[tuple[str, list[Path]]] = []
    others: list[Path] = []
    for kind in OLD_KINDS:
        rel = f"features/{kind}"
        if folder := _real_dir(data_dir, rel):
            files = [p for p in _in(folder) if SHARD.fullmatch(p.name) and p.is_file() and not _is_link(p)]
            places.append((rel, files))
            others += [p for p in _in(folder) if p not in files]
    for name, names in OLD_MODELS.items() if not models.dir else ():
        rel = f"models/{name}"
        if folder := _real_dir(data_dir, rel):
            files = [p for n in names if (p := folder / n).is_file() and not _is_link(p)]
            places.append((rel, files))
            if not name.startswith(BUFFALO):
                others += [p for p in _in(folder) if p not in files]
    return places, others


def prune(data_dir: Path, models: Models, emit: Emitter, cancel: CancelWatch, *, dry_run: bool) -> dict[str, Any]:
    found, others = find(data_dir, models)
    total = sum(len(files) for _rel, files in found)
    emit.phase("prune", "使わなくなったファイル", total)
    for p in others:
        emit.item("warn", "知らないものなので残します", path=str(p))
    places, done, errors = [], 0, 0
    for rel, files in found:
        n = size = 0
        for p in files:
            cancel.check()
            bytes_ = p.stat().st_size
            try:
                if not dry_run:
                    p.unlink()
            except OSError as e:
                errors += 1
                emit.item("error", f"消せませんでした（{type(e).__name__}）", path=str(p), retry=True)
            else:
                n, size = n + 1, size + bytes_
            done += 1
            emit.progress("prune", done, total, force=done == total)
        if n:
            places.append({"path": rel.replace("/", os.sep), "files": n, "bytes": size})
        folder = data_dir / rel
        if not dry_run and not any(folder.iterdir()):
            folder.rmdir()
    return {
        "dry_run": dry_run,
        "files": sum(p["files"] for p in places),
        "bytes": sum(p["bytes"] for p in places),
        "errors": errors,
        "places": places,
    }
