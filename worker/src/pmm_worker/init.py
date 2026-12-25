"""`init --data-dir <empty folder> --person-root <folder> [--unsorted-root <folder>]` (M5 plan 5.3): a new data_dir with
an empty database and a pmm.toml that names the roots. Nothing is read from the roots; the app's scan does that.

The folder must be empty, so an existing data_dir can never be written over; and not in a git repository, which would
take in the database and the pictures of faces.
"""

import json
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

from pmm_worker import config, db
from pmm_worker.errors import ExitCode, WorkerError

PERSON_ROOT = "人物別"
UNSORTED_ROOT = "Pre"


def _bad(message: str, detail: str) -> WorkerError:
    return WorkerError(ExitCode.BAD_ARGS, "config", message, detail)


def _toml(data_dir: Path, roots: list[tuple[str, str, Path]]) -> str:
    # json.dumps gives a valid TOML basic string (with \\ escapes)
    def text(v: object) -> str:
        return json.dumps(str(v), ensure_ascii=False)

    lines = [
        "# The settings of pmm. Keys left out take the values of schema/config_defaults.toml.",
        f"data_dir = {text(data_dir)}",
        "",
        "# kind: person (a folder for each person), unsorted (files still to sort) or genre (neither)",
    ]
    for name, kind, path in roots:
        lines += ["[[roots]]", f"name = {text(name)}", f"path = {text(path)}", f"kind = {text(kind)}", ""]
    return "\n".join(lines)


def init(data_dir: Path, person_root: Path, unsorted_root: Path | None, args_json: dict[str, Any]) -> dict[str, Any]:
    if any(data_dir.iterdir()):
        raise _bad("新しい data_dir は空のフォルダにしてください（今あるものに書かないように止めました）", str(data_dir))
    data_dir = data_dir.resolve()
    if any((d / ".git").exists() for d in (data_dir, *data_dir.parents)):
        raise _bad(
            "data_dir は git のリポジトリの外に作ってください（DB や顔の画像が git に入らないように止めました）", str(data_dir)
        )
    roots = [(PERSON_ROOT, "person", person_root)]
    if unsorted_root is not None:
        roots.append((UNSORTED_ROOT, "unsorted", unsorted_root))
    for _name, _kind, path in roots:
        if not path.is_absolute() or not path.is_dir():
            raise _bad("最上位フォルダは、あるフォルダをドライブか \\\\サーバー から書いてください", str(path))
        if data_dir.is_relative_to(path.resolve()):
            raise _bad("data_dir は、写真・動画の最上位フォルダの外に作ってください", f"{data_dir} is in {path}")
    text = _toml(data_dir, roots)
    config.load(tomllib.loads(text))  # refused here rather than by the first scan
    conn: sqlite3.Connection = db.create_db(data_dir / db.DB_NAME)
    try:
        run_id = db.start_run(conn, "init", args_json)
        with (data_dir / "pmm.toml").open("x", encoding="utf-8") as f:
            f.write(text)
        summary = {"run_id": run_id, "data_dir": str(data_dir), "roots": {n: str(p) for n, _k, p in roots}}
        db.finish_run(conn, run_id, "done", summary)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return summary
    finally:
        conn.close()
