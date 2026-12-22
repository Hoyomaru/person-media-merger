"""The worker's side of the database (design doc 2 and 5). The schema's master copy is schema/pmm.sql and its versions
belong to the Rust side (pmm-db): the worker only checks meta.schema_version and stops on a mismatch (exit code 5).
It makes a new database only for init, migrate and demo."""

import json
import sqlite3
from pathlib import Path
from typing import Any

from pmm_worker.dims import FACE_VEC_DIMS, FRAME_VEC_DIMS
from pmm_worker.errors import ExitCode, WorkerError
from pmm_worker.protocol import now_ts

SCHEMA_VERSION = "4"
FACE_MODELS = ("buffalo_l", "face_kprpe")
# the files `analyze` works on (a WHERE clause on `files`)
PENDING_MEDIA = "kind IN ('image','video') AND present=1 AND analysis_state='pending'"
# analyzed, but a frame or a face of it has no vector of a newer model yet: what `reembed` reads again
LACKS_NEW_VECTORS = (
    "kind IN ('image','video') AND present=1 AND analysis_state='done' AND ("
    + " OR ".join(
        f"EXISTS (SELECT 1 FROM {table} p WHERE p.file_id=files.id AND NOT EXISTS"
        f" (SELECT 1 FROM {vecs} v WHERE v.{key}=p.id AND v.kind='{kind}'))"
        for table, vecs, key, kinds in (
            ("frames", "frame_vecs", "frame_id", FRAME_VEC_DIMS),
            ("faces", "face_vecs", "face_id", FACE_VEC_DIMS),
        )
        for kind in kinds
    )
    + ")"
)
DB_NAME = "pmm.sqlite"
# worker/src/pmm_worker/db.py -> the repository root (the worker runs from the repository, as an editable install)
SCHEMA_SQL_PATH = Path(__file__).resolve().parents[3] / "schema" / "pmm.sql"


def schema_sql() -> str:
    return SCHEMA_SQL_PATH.read_text(encoding="utf-8")


def connect(path: Path, *, create: bool = False) -> sqlite3.Connection:
    """Open with the connection rules of design doc 5.1. Autocommit: writers use explicit BEGIN IMMEDIATE."""
    mode = "rwc" if create else "rw"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def create_db(path: Path) -> sqlite3.Connection:
    """Make a new database from schema/pmm.sql. Never touches an existing file."""
    if path.exists():
        raise FileExistsError(path)
    conn = connect(path, create=True)
    conn.executescript("BEGIN IMMEDIATE;\n" + schema_sql() + "\nCOMMIT;")
    return conn


def face_model(conn: sqlite3.Connection) -> str:
    """meta.face_model: whose face vectors the candidates are made from (schema/pmm.sql)."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'face_model'").fetchone()
    value = None if row is None else row[0]
    if value not in FACE_MODELS:
        raise WorkerError(ExitCode.FAILED, "db", "DB の顔のモデルの記録が読めません", f"meta.face_model: {value!r}")
    return value


def set_made_face_model(conn: sqlite3.Connection, model: str) -> None:
    """meta.face_model of a database this process is making (migrate, demo): the model of the vectors put into it. In an
    existing database only the app changes it."""
    conn.execute("UPDATE meta SET value = ? WHERE key = 'face_model'", (model,))


def read_schema_version(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return None if row is None else row[0]


def open_db(data_dir: Path) -> sqlite3.Connection:
    """Open <data_dir>/pmm.sqlite and check its schema version."""
    path = data_dir / DB_NAME
    if not path.is_file():
        raise WorkerError(ExitCode.BAD_ARGS, "config", "DB がありません", f"no database at {path}")
    conn = connect(path)
    try:
        version = read_schema_version(conn)
    except sqlite3.DatabaseError as e:
        conn.close()
        raise WorkerError(ExitCode.SCHEMA_MISMATCH, "db", "DB の形が違います", f"{path}: {e}") from e
    if version != SCHEMA_VERSION:
        conn.close()
        raise WorkerError(
            ExitCode.SCHEMA_MISMATCH,
            "db",
            "DB の版が合いません",
            f"{path}: schema_version {version!r}, this worker knows {SCHEMA_VERSION!r}",
        )
    return conn


def schema_objects(conn: sqlite3.Connection) -> dict[str, Any]:
    """The tables (with their columns) and indexes, in the shape of tests/golden/schema_objects.json.
    pmm-db's test builds the same from its own connection, so both sides prove they make the same database."""
    tables: dict[str, Any] = {}
    indexes: dict[str, Any] = {}
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    for table in names:
        tables[table] = [
            {"name": name, "type": type_, "notnull": bool(notnull), "default": default, "pk": pk}
            for _cid, name, type_, notnull, default, pk in conn.execute(f"PRAGMA table_info('{table}')")
        ]
        for _seq, name, unique, origin, partial in conn.execute(f"PRAGMA index_list('{table}')"):
            columns = [r[2] for r in conn.execute(f"PRAGMA index_info('{name}')")]
            indexes[name] = {
                "table": table,
                "unique": bool(unique),
                "origin": origin,
                "partial": bool(partial),
                "columns": columns,
            }
    return {"tables": tables, "indexes": dict(sorted(indexes.items()))}


def start_run(conn: sqlite3.Connection, command: str, args: dict[str, Any]) -> int:
    cur = conn.execute(
        "INSERT INTO worker_runs (command, args_json, started_at, status) VALUES (?, ?, ?, 'running')",
        (command, json.dumps(args, ensure_ascii=False, sort_keys=True), now_ts()),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def finish_run(conn: sqlite3.Connection, run_id: int, status: str, summary: dict[str, Any] | None) -> None:
    conn.execute(
        "UPDATE worker_runs SET status = ?, finished_at = ?, summary_json = ? WHERE id = ?",
        (status, now_ts(), None if summary is None else json.dumps(summary, ensure_ascii=False), run_id),
    )
