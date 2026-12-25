"""Copy the models' files (docs/models.md) into the folder analysis reads them from:
[analysis] models_dir of <data-dir>\\pmm.toml, or <data-dir>\\models.

    worker\\.venv\\Scripts\\python scripts\\copy_models.py --data-dir E:\\Apps\\pmm\\data

Every file is checked against its SHA-256. A file that is already there is never written over: the right one is left as
it is, a wrong one stops the copy of it and is reported. --check only looks. Run it with the worker's Python.
"""

import argparse
import hashlib
import os
import shutil
import sys
import tomllib
from pathlib import Path

from pmm_worker import config
from pmm_worker.errors import WorkerError

# the owner's copy of the models, kept in the repository folder but not in git (.gitignore); the gpu tests use it too
SOURCE = Path(__file__).resolve().parents[1] / "models"
FILES = {
    r"insightface\models\buffalo_l\det_10g.onnx": "5838f7fe053675b1c7a08b633df49e7af5495cee0493c7dcf6697200b85b5b91",
    r"insightface\models\buffalo_l\1k3d68.onnx": "df5c06b8a0c12e422b2ed8947b8869faa4105387f199c477af038aa01f9a45cc",
    r"adaface-vitb-kprpe-wf12m\model.onnx": "1b697f85195deced9ea08e9f6e71d171aaf37527aee739b2ea70f8f0cf9254d7",
    r"siglip2-base\model.onnx": "c0573e3f4140c3a7c4e9cc5912bd6b26a033b46a6a8e8af26cbea262b163bcad",
    r"dinov3-base\model.onnx": "0d68aa8f33d21a5616a468239dbe80608abe53619a2663f05e269785eaceb746",
    r"dinov3-base\model.onnx_data": "6f292af27497d258257d256bf5eee4151edb67d92f586196beaa182767060353",
}


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def target_dir(data_dir: Path) -> Path:
    """Where this data_dir's analysis looks for the models."""
    with (data_dir / "pmm.toml").open("rb") as f:
        return config.load_models(tomllib.load(f)).path(data_dir)


def copy_one(src: Path, dest: Path, want: str) -> None:
    """Through a temporary file next to it, so `dest` is there only when it is whole and right."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        shutil.copyfile(src, part)
        if sha256(part) != want:
            raise ValueError("写したファイルの SHA-256 が合いません（写し元か写し先を確かめてください）")
        os.link(part, dest)  # fails when dest has appeared meanwhile, where a rename could write over it
    finally:
        part.unlink(missing_ok=True)


def copy_models(source: Path, models_dir: Path, files: dict[str, str], check: bool = False) -> bool:
    """True when every file is in place and right."""
    print(f"写し先: {models_dir}")
    ok = True
    todo = []
    for rel, want in files.items():
        dest = models_dir / rel
        if not dest.exists():
            todo.append(rel)
        elif sha256(dest) == want:
            print(f"あります: {rel}")
        else:
            ok = False
            print(f"違うファイルがもうあります（上書きしません）: {rel}")
    missing = [rel for rel in todo if not (source / rel).is_file()]
    for rel in missing:
        print(f"写し元にありません: {source / rel}")
    if check or missing:
        for rel in todo:
            print(f"まだありません: {rel}")
        return ok and not todo
    if todo:
        need = sum((source / rel).stat().st_size for rel in todo)
        models_dir.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(models_dir).free
        if free < need * 1.1:
            print(f"空きが足りません（要る: {need / 1e9:.1f} GB、空き: {free / 1e9:.1f} GB）")
            return False
    for rel in todo:
        try:
            copy_one(source / rel, models_dir / rel, files[rel])
            print(f"写しました: {rel}")
        except (OSError, ValueError) as e:
            ok = False
            print(f"写せませんでした: {rel}: {e}")
    return ok


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="モデルのファイルを、解析が読む場所へ写す")
    p.add_argument("--data-dir", type=Path, required=True, help="pmm.sqlite と pmm.toml のあるフォルダ")
    p.add_argument("--source", type=Path, default=SOURCE, help=f"写し元（既定は {SOURCE}）")
    p.add_argument("--check", action="store_true", help="あるかどうかと SHA-256 を確かめるだけ（何も書かない）")
    a = p.parse_args(argv)
    try:
        models_dir = target_dir(a.data_dir)
    except FileNotFoundError:
        print(f"pmm.toml がありません: {a.data_dir}")
        return 1
    except (tomllib.TOMLDecodeError, WorkerError) as e:
        print(f"設定を読めません: {e}")
        return 1
    ok = copy_models(a.source, models_dir, FILES, a.check)
    print("全部そろっています" if ok else "そろっていません（上を見てください）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
