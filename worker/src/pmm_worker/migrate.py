"""`pmm-worker migrate` (design doc 2.6): makes a new data_dir from the old pmm's (schema version 25).

Carries over the analysis results (files, frames, faces, the dino and face feature shards, the thumbnails) and the
frame grab matches, and none of the owner's decisions. The old DB is only ever opened with ?mode=ro and nothing is
written under the old data_dir. The new DB is made as pmm.sqlite.partial and gets its name only after the checks pass.

The feature shards are copied, never linked: the old FeatureStore's writer cuts every shard back to its own DB's
committed_rows when it opens, so two DBs sharing one file would destroy each other's rows. Thumbnails are hard-linked
(the old pmm always writes them with os.replace, so a new file never changes the shared one), or copied when the
link cannot be made (another drive).
"""

import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pmm_worker import db, scan
from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.errors import ExitCode, WorkerError
from pmm_worker.protocol import Emitter, now_ts

OLD_SCHEMA_VERSION = "25"
PARTIAL_NAME = db.DB_NAME + ".partial"
SHARD_KINDS = ("dino", "face")
SHARD_SUFFIX = ".f16"
SPACE_MARGIN = 1.1
SAMPLE_FACES = 1000
CHUNK_BYTES = 8 << 20
# what an earlier try leaves in the new data_dir: the run stops instead of mixing with it
LEFTOVERS = (db.DB_NAME, PARTIAL_NAME, "features", "thumbs", "models")
MIGRATED_KEY = "migrated_from_v25"

# the rows carried over, in the order they are copied
TABLES = ("files", "frames", "faces", "feature_shards", "framegrab_matches", "framegrab_checked")

# the old pmm retreated the image of match m and did not bring it back (its move_ops row is done, or an undo could
# not move it back): the match is not carried over. {s} is the old DB's schema name.
_RETREATED = (
    "EXISTS (SELECT 1 FROM {s}.move_ops o JOIN {s}.batches b ON b.id = o.batch_id"
    " WHERE o.file_id = m.image_id AND b.kind IN ('dup_retreat', 'framegrab_retreat')"
    " AND o.state IN ('done', 'undo_skipped'))"
)

# the rows to copy from the old DB, per table ({s}: its schema name)
_OLD_COUNTS = {
    "files": "SELECT COUNT(*) FROM {s}.files",
    "frames": "SELECT COUNT(*) FROM {s}.frames",
    "faces": "SELECT COUNT(*) FROM {s}.faces",
    "feature_shards": "SELECT COUNT(*) FROM {s}.feature_shards WHERE kind IN ('dino', 'face')",
    "framegrab_matches": "SELECT COUNT(*) FROM {s}.framegrab_matches m WHERE NOT " + _RETREATED,
    "framegrab_checked": "SELECT COUNT(*) FROM {s}.framegrab_checked",
}
_SKIPPED_MATCHES = "SELECT COUNT(*) FROM {s}.framegrab_matches m WHERE " + _RETREATED

# a vector place (shard, row) that no committed row of a shard of the right kind backs
_OUT_OF_RANGE = (
    "SELECT COUNT(*) FROM {table} t LEFT JOIN feature_shards s ON s.id = t.{shard} AND s.kind = '{kind}'"
    " WHERE t.{shard} IS NOT NULL"
    " AND (s.id IS NULL OR t.{row} IS NULL OR t.{row} < 0 OR t.{row} >= COALESCE(s.committed_rows, 0))"
)


@dataclass(frozen=True)
class Shard:
    id: int
    kind: str
    dim: int
    rows: int

    @property
    def name(self) -> str:
        # the old FeatureStore names the file after the id, whatever feature_shards.path says
        return f"{self.id:05d}{SHARD_SUFFIX}"

    @property
    def nbytes(self) -> int:
        return self.rows * self.dim * 2  # float16

    def path(self, data_dir: Path) -> Path:
        return data_dir / "features" / self.kind / self.name


@dataclass(frozen=True)
class Survey:
    """What step 1 found in the old DB (its own read; the copy reads again in one snapshot)."""

    counts: dict[str, int]
    framegrab_skipped: int
    shards: tuple[Shard, ...]
    roots: tuple[str, ...]
    fp_settings: str | None
    free_bytes: int

    @property
    def shard_bytes(self) -> int:
        return sum(s.nbytes for s in self.shards)


def _bad(message: str, detail: str) -> WorkerError:
    return WorkerError(ExitCode.BAD_ARGS, "config", message, detail)


def _broken(message: str, detail: str) -> WorkerError:
    return WorkerError(ExitCode.FAILED, "db", message, detail)


def _ro_uri(path: Path) -> str:
    # immutable: even a read-only connection to a WAL database makes -shm and -wal next to it, and those would be
    # writes into the old data_dir. Safe only while nobody writes the old DB: check_paths wants no WAL content
    # (the old pmm closed), and _old_state is compared again before the new DB gets its name.
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def _wal(old_db: Path) -> Path:
    return old_db.with_name(old_db.name + "-wal")


def _old_state(old_db: Path) -> tuple[int, int, int]:
    """The old DB's size and mtime, and its WAL's size: a change means someone wrote it while it was read."""
    st, wal = old_db.stat(), _wal(old_db)
    return st.st_size, st.st_mtime_ns, wal.stat().st_size if wal.is_file() else 0


def _scalar(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> Any:
    return conn.execute(sql, params).fetchone()[0]


def check_paths(old_db: Path, old_data: Path, new_data: Path) -> None:
    """The places make sense, and the new data_dir holds nothing of an earlier try (pmm.sqlite is never overwritten)."""
    if not old_db.is_file():
        raise _bad("旧 DB（--from）がありません", f"no file {old_db}")
    if not old_data.is_dir():
        raise _bad("旧 data_dir（--from-data）がありません", f"no directory {old_data}")
    old, new = old_data.resolve(), new_data.resolve()
    if old == new or old in new.parents or new in old.parents:
        raise _bad(
            "新しい data_dir（--to-data）は、旧 data_dir の中でも外側でもない別のフォルダにしてください",
            f"{new} and {old} overlap",
        )
    if new in old_db.resolve().parents:
        raise _bad("旧 DB が新しい data_dir の中にあります", f"{old_db} is in {new}")
    if _old_state(old_db)[2]:
        raise _bad(
            "旧 DB に書きかけの WAL があります。旧 pmm（画面・解析）をすべて閉じてからやり直してください",
            f"{_wal(old_db)} is not empty",
        )
    for name in LEFTOVERS:
        if (new_data / name).exists():
            if name == db.DB_NAME:
                raise _bad(
                    "新しい data_dir に pmm.sqlite が既にあります（上書きしません）", f"{new_data / name} exists"
                )
            raise _bad(
                f"新しい data_dir に前の移行の残り（{name}）があります。空のフォルダを指定してください",
                f"{new_data / name} exists",
            )


def _check_version(conn: sqlite3.Connection, old_db: Path) -> None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.DatabaseError as e:
        raise WorkerError(ExitCode.SCHEMA_MISMATCH, "db", "旧 DB を読めません", f"{old_db}: {e}") from e
    version = None if row is None else row[0]
    if version != OLD_SCHEMA_VERSION:
        raise WorkerError(
            ExitCode.SCHEMA_MISMATCH,
            "db",
            f"旧 DB の版が {OLD_SCHEMA_VERSION} ではありません",
            f"{old_db}: schema_version {version!r}, migrate reads {OLD_SCHEMA_VERSION!r}",
        )


def _integrity(conn: sqlite3.Connection, schema: str, what: str) -> None:
    rows = [r[0] for r in conn.execute(f"PRAGMA {schema}.integrity_check")]
    if rows != ["ok"]:
        raise _broken(f"{what}の検査（integrity_check）が通りません", "; ".join(map(str, rows[:5])))


def _shards(conn: sqlite3.Connection, schema: str) -> tuple[Shard, ...]:
    out = []
    for sid, kind, dim, committed in conn.execute(
        f"SELECT id, kind, dim, committed_rows FROM {schema}.feature_shards WHERE kind IN ('dino', 'face') ORDER BY id"
    ):
        rows = int(committed or 0)
        if rows and not (isinstance(dim, int) and dim > 0):
            raise _broken("旧 DB の特徴量シャードの次元が読めません", f"feature_shards {sid}: dim {dim!r}")
        out.append(Shard(int(sid), kind, int(dim or 0), rows))
    return tuple(out)


def _check_shard_files(shards: tuple[Shard, ...], old_data: Path) -> None:
    for s in shards:
        p = s.path(old_data)
        size = p.stat().st_size if p.is_file() else None
        if s.rows and (size is None or size < s.nbytes):
            raise _broken(
                "旧 data_dir の特徴量シャードのファイルが足りません",
                f"{p}: {size} bytes, committed_rows needs {s.nbytes}",
            )


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def survey(old_db: Path, old_data: Path, new_data: Path) -> Survey:
    """Step 1: the old DB's version and integrity, the shard files, the free space; and what would be copied."""
    conn = sqlite3.connect(_ro_uri(old_db), uri=True)
    try:
        _check_version(conn, old_db)
        _integrity(conn, "main", "旧 DB ")
        counts = {t: int(_scalar(conn, sql.format(s="main"))) for t, sql in _OLD_COUNTS.items()}
        skipped = int(_scalar(conn, _SKIPPED_MATCHES.format(s="main")))
        shards = _shards(conn, "main")
        roots = tuple(r[0] for r in conn.execute("SELECT DISTINCT root FROM files ORDER BY root"))
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (scan.FP_SETTINGS_KEY,)).fetchone()
    finally:
        conn.close()
    _check_shard_files(shards, old_data)
    found = Survey(counts, skipped, shards, roots, None if row is None else row[0], _free_bytes(new_data))
    need = int(found.shard_bytes * SPACE_MARGIN)
    if found.free_bytes < need:
        raise _bad(
            "新しい data_dir のドライブの空きが足りません（特徴量シャードの合計の 1.1 倍が要ります）",
            f"free {found.free_bytes} bytes, needs {need}",
        )
    return found


def _warn_settings(found: Survey, settings: Settings, emit: Emitter) -> tuple[list[str], bool]:
    """Warnings that do not stop the migration: old roots the new settings do not name (scan never visits their rows),
    and fingerprint settings that differ from the copied ones (scan would stop with exit code 4)."""
    known = {r.name.casefold() for r in settings.roots}
    unknown = [name for name in found.roots if name.casefold() not in known]
    for name in unknown:
        emit.item("warn", f"旧 DB のルート「{name}」が新しい設定の [[roots]] にありません（その行は走査されません）")
    fp_differs = found.fp_settings is not None and found.fp_settings != scan.fp_settings_json(settings)
    if fp_differs:
        emit.item(
            "warn",
            "設定の analysis.video_fp_points・video_fp_chunk_bytes が旧 DB と違います。このままでは scan が止まるので、"
            "旧 pmm と同じ値にしてください",
        )
    return unknown, fp_differs


def _columns(conn: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA {schema}.table_info('{table}')")]


def _copy_table(conn: sqlite3.Connection, table: str, where: str = "") -> None:
    """INSERT the new table's columns from the old one of the same name (every column must exist there)."""
    cols = _columns(conn, "main", table)
    missing = sorted(set(cols) - set(_columns(conn, "old", table)))
    if missing:
        raise _broken("旧 DB の表の形が想定と違います", f"old.{table} lacks {missing}")
    names = ", ".join(cols)
    conn.execute(f"INSERT INTO main.{table} ({names}) SELECT {names} FROM old.{table} {where}")


def _copy_rows(conn: sqlite3.Connection, emit: Emitter, cancel: CancelWatch) -> None:
    """Steps 3, 4, 5 (the rows) and 7. ids are kept as they are: frames and faces point at them."""
    emit.phase("rows", "表の写し", len(TABLES))
    steps: list[Callable[[], None]] = [
        lambda: _copy_table(conn, "files"),  # detail_q / detail_fp are not in the new table: dropped
        lambda: _copy_table(conn, "frames"),
        lambda: _copy_table(conn, "faces"),
        lambda: conn.execute(
            "INSERT INTO main.feature_shards (id, kind, path, dim, committed_rows)"
            " SELECT id, kind, printf('%05d" + SHARD_SUFFIX + "', id), dim, COALESCE(committed_rows, 0)"
            " FROM old.feature_shards WHERE kind IN ('dino', 'face')"
        ),
        # every carried-over match starts open: the old pmm's "not a frame grab" (dismissed) is a decision too
        lambda: conn.execute(
            "INSERT INTO main.framegrab_matches"
            " (id, image_id, video_id, pts, coarse_sim, ncc, inliers, scale, not_grab, frame_thumb, status)"
            " SELECT id, image_id, video_id, pts, coarse_sim, ncc, inliers, scale, not_grab, frame_thumb, 'open'"
            " FROM old.framegrab_matches m WHERE NOT " + _RETREATED.format(s="old")
        ),
        # the old pmm checked with DINOv2: kept as such, so framegrab checks them again with DINOv3 (M4 plan)
        lambda: conn.execute(
            "INSERT INTO main.framegrab_checked (image_id, fp, checked_at, matched, kind)"
            " SELECT image_id, fp, checked_at, matched, 'dino' FROM old.framegrab_checked"
        ),
    ]
    for done, step in enumerate(steps, 1):
        cancel.check()
        step()
        emit.progress("rows", done, len(steps), force=done == len(steps))


def _copy_shards(shards: tuple[Shard, ...], old_data: Path, new_data: Path, emit: Emitter, cancel: CancelWatch) -> None:
    """Step 5 (the files): exactly committed_rows rows of each shard; bytes past them are garbage by definition."""
    total = sum(s.nbytes for s in shards)
    emit.phase("shards", "特徴量シャードのコピー", total)
    done = 0
    for s in shards:
        src, dst = s.path(old_data), s.path(new_data)
        dst.parent.mkdir(parents=True, exist_ok=True)
        left = s.nbytes
        if not left:  # a shard with no committed row may have no file at all (the old store makes it on first use)
            dst.open("xb").close()
            continue
        with src.open("rb") as f, dst.open("xb") as g:
            while left:
                cancel.check()
                buf = f.read(min(CHUNK_BYTES, left))
                if not buf:
                    raise _broken("旧 data_dir の特徴量シャードのファイルが足りません", f"{src} ended early")
                g.write(buf)
                left -= len(buf)
                done += len(buf)
                emit.progress("shards", done, total)
            g.flush()
            os.fsync(g.fileno())
        if dst.stat().st_size != s.nbytes:
            raise _broken("特徴量シャードのコピーの長さが合いません", f"{dst}: {dst.stat().st_size} != {s.nbytes}")
    emit.progress("shards", done, total, force=True)


def _link_tree(
    name: str, label: str, old_data: Path, new_data: Path, emit: Emitter, cancel: CancelWatch
) -> dict[str, int]:
    """Step 6: old_data/<name> (thumbs/ with framegrab/, or models/) as hard links, or copies where a link cannot be
    made."""
    src_root, dst_root = old_data / name, new_data / name
    emit.phase(name, label, None)
    linked = copied = 0
    if not src_root.is_dir():
        return {"linked": 0, "copied": 0}
    for dirpath, _dirnames, filenames in os.walk(src_root):
        cancel.check()
        here = dst_root / Path(dirpath).relative_to(src_root)
        here.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            src, dst = Path(dirpath) / filename, here / filename
            try:
                os.link(src, dst)
                linked += 1
            except OSError:
                if dst.exists():
                    raise
                shutil.copy2(src, dst)
                copied += 1
        emit.progress(name, linked + copied, None, counts={"linked": linked, "copied": copied})
    emit.progress(name, linked + copied, None, counts={"linked": linked, "copied": copied}, force=True)
    return {"linked": linked, "copied": copied}


def _compare_vectors(conn: sqlite3.Connection, old_data: Path, new_data: Path) -> int:
    """Up to SAMPLE_FACES random face vectors read from the old and the new shard file: the same bytes."""
    sample = conn.execute(
        "SELECT f.emb_shard, f.emb_row, s.dim FROM main.faces f JOIN main.feature_shards s ON s.id = f.emb_shard"
        " WHERE s.kind = 'face' ORDER BY random() LIMIT ?",
        (SAMPLE_FACES,),
    ).fetchall()
    handles: dict[tuple[int, str], Any] = {}
    try:
        for sid, row, dim in sample:
            size = dim * 2
            got = []
            for side, base in (("old", old_data), ("new", new_data)):
                f = handles.get((sid, side))
                if f is None:
                    f = handles[(sid, side)] = Shard(sid, "face", dim, 0).path(base).open("rb")
                f.seek(row * size)
                got.append(f.read(size))
            if got[0] != got[1] or len(got[0]) != size:
                raise _broken("写した顔のベクトルが旧シャードと違います", f"shard {sid} row {row}")
    finally:
        for f in handles.values():
            f.close()
    return len(sample)


def _verify(conn: sqlite3.Connection, old_data: Path, new_data: Path, expected: dict[str, int], emit: Emitter) -> int:
    """Step 9 (in the copy's transaction, so the old side is the snapshot that was copied)."""
    emit.phase("verify", "写した結果の検査", 4)
    for table, want in expected.items():
        got = int(_scalar(conn, f"SELECT COUNT(*) FROM main.{table}"))
        if got != want:
            raise _broken("写した行の数が旧 DB と合いません", f"{table}: {got} rows, the old DB has {want}")
    emit.progress("verify", 1, 4)
    bad = conn.execute("PRAGMA main.foreign_key_check").fetchall()
    if bad:
        raise _broken("写した行の参照（外部キー）が合いません", f"{len(bad)} rows, e.g. {bad[:3]}")
    emit.progress("verify", 2, 4)
    for table, shard, row, kind in (
        ("faces", "emb_shard", "emb_row", "face"),
        ("frames", "dino_shard", "dino_row", "dino"),
    ):
        n = int(_scalar(conn, _OUT_OF_RANGE.format(table=f"main.{table}", shard=shard, row=row, kind=kind)))
        if n:
            raise _broken(
                "特徴量の場所がシャードの範囲の外を指しています",
                f"{n} rows of {table}.{shard}/{row} are outside committed_rows",
            )
    emit.progress("verify", 3, 4)
    checked = _compare_vectors(conn, old_data, new_data)
    emit.progress("verify", 4, 4, force=True)
    return checked


def _old_counts(conn: sqlite3.Connection) -> tuple[dict[str, int], int]:
    counts = {t: int(_scalar(conn, sql.format(s="old"))) for t, sql in _OLD_COUNTS.items()}
    return counts, int(_scalar(conn, _SKIPPED_MATCHES.format(s="old")))


def migrate(
    old_db: Path,
    old_data: Path,
    new_data: Path,
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    args: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Steps 1 to 10 of design doc 2.6 (only step 1 and the counts with dry_run). Returns the `result` summary."""
    check_paths(old_db, old_data, new_data)
    emit.phase("check", "旧 DB の検査", None)
    found = survey(old_db, old_data, new_data)
    unknown, fp_differs = _warn_settings(found, settings, emit)
    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "counts": found.counts,
        "framegrab_skipped": found.framegrab_skipped,
        "shards": {"files": len(found.shards), "bytes": found.shard_bytes},
        "free_bytes": found.free_bytes,
        "unknown_roots": unknown,
        "fp_settings_differ": fp_differs,
    }
    if dry_run:
        return summary

    partial = new_data / PARTIAL_NAME
    state = _old_state(old_db)
    conn = db.create_db(partial)
    try:
        conn.execute("ATTACH DATABASE ? AS old", (_ro_uri(old_db),))
        run_id = db.start_run(conn, "migrate", args)
        conn.execute("BEGIN")
        try:
            conn.execute("PRAGMA defer_foreign_keys = ON")  # files.parent_id may point at a later id
            counts, skipped = _old_counts(conn)  # this snapshot is the one copied
            shards = _shards(conn, "old")
            _check_shard_files(shards, old_data)
            _copy_rows(conn, emit, cancel)
            _copy_shards(shards, old_data, new_data, emit, cancel)
            thumbs = _link_tree("thumbs", "サムネのリンク", old_data, new_data, emit, cancel)
            # the models stay where the new settings say, when they say (design doc 12, Q12)
            models = (
                None
                if settings.models.dir
                else _link_tree("models", "モデルファイルのリンク", old_data, new_data, emit, cancel)
            )
            row = conn.execute("SELECT value FROM old.meta WHERE key = ?", (scan.FP_SETTINGS_KEY,)).fetchone()
            if row is not None:
                conn.execute("INSERT INTO main.meta (key, value) VALUES (?, ?)", (scan.FP_SETTINGS_KEY, row[0]))
            db.set_made_face_model(conn, "buffalo_l")  # the copied face vectors are the old pmm's
            st = old_db.stat()
            source = {
                "from": str(old_db),
                "from_data": str(old_data),
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "migrated_at": now_ts(),
                "counts": counts,
                "framegrab_skipped": skipped,
            }
            conn.execute(
                "INSERT INTO main.meta (key, value) VALUES (?, ?)",
                (MIGRATED_KEY, json.dumps(source, ensure_ascii=False, sort_keys=True)),
            )
            checked = _verify(conn, old_data, new_data, counts, emit)
            summary.update(
                run_id=run_id,
                counts=counts,
                framegrab_skipped=skipped,
                shards={"files": len(shards), "bytes": sum(s.nbytes for s in shards)},
                thumbs=thumbs,
                models=models,
                fp_settings_copied=row is not None,
                vectors_checked=checked,
            )
            db.finish_run(conn, run_id, "done", summary)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("DETACH DATABASE old")
        _integrity(conn, "main", "新しい DB ")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    if _old_state(old_db) != state:
        raise _broken(
            "移行の間に旧 DB が書き換わりました。旧 pmm をすべて閉じて、新しい data_dir でやり直してください",
            f"{old_db}: size, mtime or WAL changed while it was read",
        )
    partial.rename(new_data / db.DB_NAME)  # step 10 (never replaces: the name was checked free at the start)
    return summary
