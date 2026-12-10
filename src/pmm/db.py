"""SQLite connection, schema and backups."""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from pathlib import Path

# How to change the schema (schema.sql always describes the newest version; nothing reads it to upgrade):
#   1. Save the current schema as tests/fixtures/schema_v{SCHEMA_VERSION}.sql
#      (git show HEAD:src/pmm/schema.sql > tests/fixtures/schema_v24.sql, say).
#   2. Change schema.sql.
#   3. Bump SCHEMA_VERSION, and record the new schema.sql hash in tests/test_db_schema.py (its test says which).
#   4. Add a Step to _STEPS with its own SQL, from the old version to the new one. tests/test_db_schema.py upgrades
#      the saved schema with it and checks the result has the same tables, columns, indexes and triggers as a new
#      database.
SCHEMA_VERSION = "25"
OLDEST_VERSION = "24"  # the oldest database this tool opens: _STEPS go from here to SCHEMA_VERSION
_OLD_PMM = "a1d5282"  # the last commit that still upgrades databases of versions 2 to 23 to version 24


@dataclass(frozen=True)
class Step:
    """One upgrade: a database at `version` becomes the next version. `run` holds its own SQL. `fk_off`: foreign
    keys are off around a step that rebuilds a table others reference (only possible outside a transaction); it
    checks them itself before it ends."""
    version: str
    run: Callable[[sqlite3.Connection], None]
    fk_off: bool = False


def _to_25(conn: sqlite3.Connection) -> None:
    """Indexes for the lookups by file (undo_blockers) and by folder (relocate's placed)."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_move_ops_file ON move_ops(file_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_placed_path ON placed(path)")


_STEPS: tuple[Step, ...] = (Step("24", _to_25),)


def version_problem(found: str | None) -> str | None:
    """Why a database at version `found` cannot be opened by this tool (in Japanese, for the owner), or None when
    it can (as it is, or after open_db upgrades it). Shared by open_db and the menu, which only reads."""
    if found == SCHEMA_VERSION:
        return None
    try:
        n = int(found or "")
    except ValueError:
        return f"データベースの版（{found}）が読めません。このツールの版は {SCHEMA_VERSION} です。"
    if n < int(OLDEST_VERSION):
        return (f"データベースの版が {found} で、このツールは版 {OLDEST_VERSION} からしか開けません（データベースは変えていません）。"
                f" 前の版の pmm（コミット {_OLD_PMM}）でどれかのコマンドを一度動かすと版 {OLDEST_VERSION} に上がるので、"
                "そのあとこの版で開いてください。")
    if n > int(SCHEMA_VERSION):
        return (f"データベースの版が {found} で、このツールの版 {SCHEMA_VERSION} より新しい pmm で作られています"
                "（データベースは変えていません）。新しい版の pmm で開いてください。")
    return None


def _step_from(version: str) -> Step | None:
    return next((s for s in _STEPS if s.version == version), None)


def db_key(conn: sqlite3.Connection) -> str:
    """Which database file a connection is on, for caches kept per database (an in-memory one is its own)."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or f"memory:{id(conn)}"
    return f"memory:{id(conn)}"



def nav_version(conn: sqlite3.Connection) -> int:
    """How many times a table the sidebar counts has changed (0 when the row is missing)."""
    row = conn.execute("SELECT value FROM meta WHERE key='nav_version'").fetchone()
    return int(row[0]) if row else 0


class SchemaMismatch(RuntimeError):
    """The database was made by a different version of the tool."""


IN_CHUNK = 900  # ids per "IN (?, ...)": below SQLite's limit of 999 variables, with room for a few more


def rows_in(conn: sqlite3.Connection, sql: str, ids, before: tuple = ()):
    """The rows of `sql` for all of `ids`, read IN_CHUNK ids at a time. `sql` holds {marks} where one chunk's
    "?,?,..." goes (so no other braces); `before` are the parameters that come before the ids."""
    ids = list(ids)
    for i in range(0, len(ids), IN_CHUNK):
        chunk = ids[i:i + IN_CHUNK]
        yield from conn.execute(sql.format(marks=",".join("?" * len(chunk))), (*before, *chunk))


def execute_in(conn: sqlite3.Connection, sql: str, ids) -> None:
    """Run a statement that writes (DELETE, UPDATE) for all of `ids`, IN_CHUNK at a time; sql as in rows_in."""
    ids = list(ids)
    for i in range(0, len(ids), IN_CHUNK):
        chunk = ids[i:i + IN_CHUNK]
        conn.execute(sql.format(marks=",".join("?" * len(chunk))), chunk)


_BACKUP_RE = re.compile(r"^pmm-\d{8}-\d{6}-\d{6}(?:-\d+)?-[A-Za-z0-9_-]+\.sqlite$")


def db_path(settings) -> Path:
    """The single place that decides where the database lives."""
    return Path(settings.data_dir) / "pmm.sqlite"


def open_db(path: Path, *, any_thread: bool = False) -> sqlite3.Connection:
    """any_thread: the review app's connections, opened by a request's dependency on one worker thread and used by
    the route on another (one request at a time each; pmm.web.deps)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=not any_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")  # the web server reads while `pmm analyze` may write
    if not _initialized(conn):  # an initialized DB is not written to again: readers stay readers
        schema = resources.files("pmm").joinpath("schema.sql").read_text(encoding="utf-8")
        # one transaction, so a database either has the whole schema and its version or nothing
        conn.executescript(f"BEGIN IMMEDIATE;\n{schema}\n"
                           f"INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '{SCHEMA_VERSION}');\nCOMMIT;")
    found = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    problem = version_problem(found)
    if problem:  # nothing was written: the database stays as it was
        conn.close()
        raise SchemaMismatch(f"データベース {path}: {problem}")
    if found != SCHEMA_VERSION:
        _upgrade(conn, path, found)
    return conn


def _upgrade(conn: sqlite3.Connection, path: Path, found: str) -> None:
    """Run the steps from `found` up to SCHEMA_VERSION, one transaction each, after a copy of the database."""
    # keep everything here: pruning is left to the batch backups, which know the configured count
    backup_db(conn, path.parent / "backups", f"before-migrate-{found}", keep=10**6)
    while found != SCHEMA_VERSION:
        step = _step_from(found)
        if step is None:  # a hole in _STEPS: tests/test_db_schema.py stops this before it ships
            conn.close()
            raise SchemaMismatch(f"データベース {path}: 版 {found} から上げる手順がありません。")
        if step.fk_off:
            conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            # read again under the write lock: another process may have upgraded meanwhile
            now = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            if now != found:
                conn.rollback()
                found = now
                continue
            step.run(conn)
            found = str(int(found) + 1)
            conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (found,))
            conn.commit()
        except BaseException:
            conn.rollback()
            conn.close()
            raise
        finally:
            if step.fk_off:
                try:
                    conn.execute("PRAGMA foreign_keys=ON")
                except sqlite3.ProgrammingError:  # closed after a failure
                    pass


def _initialized(conn: sqlite3.Connection) -> bool:
    has_meta = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
    return bool(has_meta and conn.execute("SELECT 1 FROM meta WHERE key='schema_version'").fetchone())


def _safe_label(label: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", label).strip("_")
    return s[:40] or "backup"


def backup_db(conn: sqlite3.Connection, backups_dir: Path, label: str, keep: int) -> Path:
    """Copy the DB into backups_dir, then prune only our own older backups down to `keep`."""
    if keep < 1:
        raise ValueError("keep must be >= 1")
    backups_dir = Path(backups_dir)
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    safe = _safe_label(label)
    dest = backups_dir / f"pmm-{stamp}-{safe}.sqlite"
    n = 1
    while dest.exists():  # same-microsecond collision
        dest = backups_dir / f"pmm-{stamp}-{n}-{safe}.sqlite"
        n += 1
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
    finally:
        out.close()
    mine = sorted(
        p.name for p in backups_dir.iterdir() if p.is_file() and _BACKUP_RE.match(p.name)
    )
    for name in mine[:-keep]:
        (backups_dir / name).unlink()
    return dest
