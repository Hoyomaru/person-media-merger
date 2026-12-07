"""SQLite connection, schema and backups."""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = "24"  # bump whenever schema.sql changes; must match the INSERT at its end; add a _MIGRATIONS step


def _statements(schema: str) -> list[str]:
    """schema.sql as single statements: comment lines dropped, split at ';' except inside CREATE TRIGGER ... END;"""
    out, cur = [], []
    for raw in schema.split(";"):
        body = "\n".join(ln for ln in raw.splitlines() if not ln.lstrip().startswith("--")).strip()
        if not body and not cur:
            continue
        cur.append(body)
        joined = "; ".join(cur).strip()
        if joined.upper().startswith("CREATE TRIGGER") and not joined.upper().endswith("END"):
            continue  # the trigger's own statements end in ';': keep collecting up to END
        out.append(joined)
        cur = []
    return out


def _schema_statements() -> list[str]:
    return _statements(resources.files("pmm").joinpath("schema.sql").read_text(encoding="utf-8"))


def _migrate_2_to_3(conn: sqlite3.Connection) -> None:
    """Add the video pair check cache. Videos analyzed before this version may have been sampled by the
    keyframe bug (long-GOP videos got few or no frames), so every video is analyzed again, and images are
    checked for frame grabs again against the new frames."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS video_pair_checks (a_id INTEGER NOT NULL REFERENCES files(id),"
        " b_id INTEGER NOT NULL REFERENCES files(id), a_fp TEXT, b_fp TEXT, matched INTEGER NOT NULL,"
        " cand_offset_s REAL, max_dist INTEGER, offset_s REAL, checked INTEGER, passed INTEGER, checked_at TEXT, PRIMARY KEY (a_id, b_id))"
    )
    conn.execute(
        "UPDATE files SET analysis_state='pending', analysis_error=NULL, model_failures=0 WHERE kind='video'"
    )
    conn.execute("DELETE FROM framegrab_checked")


def _migrate_3_to_4(conn: sqlite3.Connection) -> None:
    """Per-file measure of real detail (dup.detail), to tell enlarged copies from true high resolution."""
    conn.execute("ALTER TABLE files ADD COLUMN detail_q TEXT NULL")
    conn.execute("ALTER TABLE files ADD COLUMN detail_fp TEXT NULL")


def _migrate_4_to_5(conn: sqlite3.Connection) -> None:
    """Sound bit rate per video (dup.bitrate takes it off before judging the video's bit rate). Filled when a
    video is analyzed; until then a typical allowance is used."""
    conn.execute("ALTER TABLE files ADD COLUMN audio_bps INTEGER NULL")


def _migrate_5_to_6(conn: sqlite3.Connection) -> None:
    """Stage 1b tables (people_*). Only adds tables: nothing of stage 1a changes. The statements are taken from
    schema.sql itself, so a migrated database and a new one have the same tables."""
    for stmt in _schema_statements():
        if "people_" in stmt and stmt.upper().startswith(("CREATE TABLE", "CREATE INDEX")):
            conn.execute(stmt)


_STRUCTURE_TABLES = ("categories", "persons", "person_folders", "combos", "person_files", "main_choices", "main_pending",
                     "counters",
                     "placed", "dir_ops")


def _migrate_6_to_7(conn: sqlite3.Connection) -> None:
    """Stage 1c: the new structure's tables, and batches rebuilt so its kind may be 'person_move' (SQLite cannot
    change a CHECK). The rows are copied as they are; foreign keys are checked before the step commits."""
    stmts = [s for s in _schema_statements() if not s.upper().startswith("CREATE TRIGGER")]
    batches_sql = next(s for s in stmts if s.upper().startswith("CREATE TABLE IF NOT EXISTS BATCHES"))
    # foreign keys are off for this step (see _FK_OFF): SQLite's table-rebuild recipe
    # SQLite's own recipe: new table, copy, drop the old one, rename the new one. Renaming the OLD table instead
    # would rewrite move_ops' and created_dirs' references to point at it.
    conn.execute(batches_sql.replace("EXISTS batches", "EXISTS batches_v7", 1))
    conn.execute("INSERT INTO batches_v7 SELECT * FROM batches")
    conn.execute("DROP TABLE batches")
    conn.execute("ALTER TABLE batches_v7 RENAME TO batches")
    for stmt in stmts:
        if any(stmt.split("(")[0].split()[-1:] == [t] for t in _STRUCTURE_TABLES):
            conn.execute(stmt)
    if "analyzed_at" not in {r[1] for r in conn.execute("PRAGMA table_info(files)")}:
        conn.execute("ALTER TABLE files ADD COLUMN analyzed_at TEXT NULL")  # stage 1c-3: when analysis finished
    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise RuntimeError(f"foreign keys broken after migrating to 7: {len(bad)} rows")


_TAG_TABLES = ("tag_runs", "tag_scene_feats", "tag_look_feats", "unit_tags", "tag_hidden")


def _migrate_7_to_8(conn: sqlite3.Connection) -> None:
    """Stage 1c-2: feature tags. feature_shards is rebuilt so its kind may be 'siglip' (SQLite cannot change a
    CHECK), the tag tables are added, and persons gets name_tags (persons already placed start with '[]' = no tags
    yet, the rest NULL = never tagged). Foreign keys are off for this step (see _FK_OFF)."""
    stmts = _schema_statements()
    shards_sql = next(s for s in stmts if s.upper().startswith("CREATE TABLE IF NOT EXISTS FEATURE_SHARDS"))
    conn.execute(shards_sql.replace("EXISTS feature_shards", "EXISTS feature_shards_v8", 1))
    conn.execute("INSERT INTO feature_shards_v8 SELECT * FROM feature_shards")
    conn.execute("DROP TABLE feature_shards")
    conn.execute("ALTER TABLE feature_shards_v8 RENAME TO feature_shards")
    for stmt in stmts:
        upper = stmt.upper()
        if upper.startswith("CREATE TABLE IF NOT EXISTS") and stmt.split("(")[0].split()[-1] in _TAG_TABLES:
            conn.execute(stmt)
        elif upper.startswith("CREATE INDEX IF NOT EXISTS IDX_UNIT_TAGS"):
            conn.execute(stmt)
    if "name_tags" not in {r[1] for r in conn.execute("PRAGMA table_info(persons)")}:  # a 6 -> 7 step takes persons from the new schema
        conn.execute("ALTER TABLE persons ADD COLUMN name_tags TEXT NULL")
    conn.execute("UPDATE persons SET name_tags='[]' WHERE id IN (SELECT person_id FROM placed WHERE person_id IS NOT NULL)")
    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise RuntimeError(f"foreign keys broken after migrating to 8: {len(bad)} rows")


def _migrate_8_to_9(conn: sqlite3.Connection) -> None:
    """Stage 0 of the lumps design: triggers that bump meta.nav_version whenever a table the sidebar counts
    changes. Only adds triggers and one meta row: no data changes."""
    for stmt in _schema_statements():
        if stmt.upper().startswith("CREATE TRIGGER IF NOT EXISTS TRG_NAV_") or "'nav_version'" in stmt and stmt.upper().startswith("INSERT"):
            conn.execute(stmt)


def _migrate_9_to_10(conn: sqlite3.Connection) -> None:
    """Stage 1-1 of the lumps design: the lump tables, and person_files rebuilt so its reason may be 'folder'
    (SQLite cannot change a CHECK). Nothing references person_files, so foreign keys stay on."""
    stmts = _schema_statements()
    for stmt in stmts:
        upper = stmt.upper()
        if upper.startswith(("CREATE TABLE IF NOT EXISTS LUMP", "CREATE INDEX IF NOT EXISTS IDX_LUMP")):
            conn.execute(stmt)
    pf_sql = next(s for s in stmts if s.upper().startswith("CREATE TABLE IF NOT EXISTS PERSON_FILES"))
    conn.execute(pf_sql.replace("EXISTS person_files", "EXISTS person_files_v10", 1))
    conn.execute("INSERT INTO person_files_v10 SELECT * FROM person_files")
    conn.execute("DROP TABLE person_files")
    conn.execute("ALTER TABLE person_files_v10 RENAME TO person_files")


def _migrate_10_to_11(conn: sqlite3.Connection) -> None:
    """Stage 1-3: the owner's unknown destination (lump_unknown), and lumps.why may be 'unknown'. lumps and
    lump_files only hold what pmm.lumps.assemble works out, so they are made again empty and filled on next use."""
    conn.execute("DROP TABLE IF EXISTS lump_files")
    conn.execute("DROP TABLE IF EXISTS lumps")
    for stmt in _schema_statements():
        if stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS LUMP", "CREATE INDEX IF NOT EXISTS IDX_LUMP")):
            conn.execute(stmt)


def _migrate_11_to_12(conn: sqlite3.Connection) -> None:
    """Stage 2: Pre candidates and the owner's Pre answers (new tables), and lumps may be Pre lumps. lumps and
    lump_files only hold what pmm.lumps.assemble works out, so they are made again empty and filled on next use."""
    conn.execute("DROP TABLE IF EXISTS lump_files")
    conn.execute("DROP TABLE IF EXISTS lumps")
    for stmt in _schema_statements():
        if stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS LUMP", "CREATE INDEX IF NOT EXISTS IDX_LUMP",
                                    "CREATE TABLE IF NOT EXISTS PRE_", "CREATE INDEX IF NOT EXISTS IDX_PRE_")) \
                and not stmt.upper().startswith(_V16_INDEX):
            conn.execute(stmt)


# on a column v16 adds: the earlier steps that replay the PRE_ statements leave it to _migrate_15_to_16
_V16_INDEX = "CREATE INDEX IF NOT EXISTS IDX_PRE_CANDIDATES_QUESTION"


def _migrate_12_to_13(conn: sqlite3.Connection) -> None:
    """Stage 3: the owner's Pre person / main answers and the match candidates (new tables), lumps.why and
    person_files.reason take new values. lumps and lump_files only hold what assemble works out, so they are made
    again empty. person_files is copied into a table with the widened CHECK (SQLite cannot change one), keeping
    every row: its 'single' rows (a one-file person whose file left its folder) are not worked out again.
    Nothing references person_files, so foreign keys stay on."""
    conn.execute("DROP TABLE IF EXISTS lump_files")
    conn.execute("DROP TABLE IF EXISTS lumps")
    stmts = _schema_statements()
    for stmt in stmts:
        if stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS LUMP", "CREATE INDEX IF NOT EXISTS IDX_LUMP",
                                    "CREATE TABLE IF NOT EXISTS PRE_", "CREATE INDEX IF NOT EXISTS IDX_PRE_")) \
                and not stmt.upper().startswith(_V16_INDEX):
            conn.execute(stmt)
    pf_sql = next(s for s in stmts if s.upper().startswith("CREATE TABLE IF NOT EXISTS PERSON_FILES"))
    conn.execute(pf_sql.replace("EXISTS person_files", "EXISTS person_files_v13", 1))
    conn.execute("INSERT INTO person_files_v13(file_id, person_id, combo_id, reason)"
                 " SELECT file_id, person_id, combo_id, reason FROM person_files")
    conn.execute("DROP TABLE person_files")
    conn.execute("ALTER TABLE person_files_v13 RENAME TO person_files")


def _migrate_13_to_14(conn: sqlite3.Connection) -> None:
    """Scene links: the scene_pairs table, lumps.why gains 'scene' (lumps is rebuilt with the widened CHECK, rows kept
    by id; lump_files references it, so foreign keys are off for this step, see _FK_OFF) and
    pre_match_candidates.via_scene."""
    stmts = _schema_statements()
    for stmt in stmts:
        if stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS SCENE_PAIRS", "CREATE INDEX IF NOT EXISTS IDX_SCENE_PAIRS")):
            conn.execute(stmt)
    lumps_sql = next(s for s in stmts if s.upper().startswith("CREATE TABLE IF NOT EXISTS LUMPS"))
    conn.execute(lumps_sql.replace("EXISTS lumps", "EXISTS lumps_v14", 1))
    conn.execute("INSERT INTO lumps_v14(id, kind, root, rel_dir, file_id, dest, person_root, person_dir, combo, why,"
                 " maybe_mixed) SELECT id, kind, root, rel_dir, file_id, dest, person_root, person_dir, combo, why,"
                 " maybe_mixed FROM lumps")
    conn.execute("DROP TABLE lumps")
    conn.execute("ALTER TABLE lumps_v14 RENAME TO lumps")
    for stmt in stmts:
        if stmt.upper().startswith(("CREATE INDEX IF NOT EXISTS IDX_LUMPS_",)):
            conn.execute(stmt)
    # a database coming through 12 -> 13 in the same run already has the table from the current schema, with the column
    if "via_scene" not in {r[1] for r in conn.execute("PRAGMA table_info(pre_match_candidates)")}:
        conn.execute("ALTER TABLE pre_match_candidates ADD COLUMN via_scene INTEGER NOT NULL DEFAULT 0")
    bad = conn.execute("PRAGMA foreign_key_check").fetchall()
    if bad:
        raise RuntimeError(f"foreign keys broken after migrating to 14: {len(bad)} rows")


def _migrate_14_to_15(conn: sqlite3.Connection) -> None:
    """The cleanup of emptied folders: the cleaned_dirs table."""
    for stmt in _schema_statements():
        if stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS CLEANED_DIRS", "CREATE INDEX IF NOT EXISTS IDX_CLEANED_DIRS")):
            conn.execute(stmt)


def _migrate_15_to_16(conn: sqlite3.Connection) -> None:
    """Pre questions of tiles (spec 2026-11-23-pre-tiles): the pre_questions table and three pre_candidates columns.
    Old candidates keep no question; the page asks for pmm pre to be run again."""
    for stmt in _schema_statements():
        if stmt.upper().startswith("CREATE TABLE IF NOT EXISTS PRE_QUESTIONS"):
            conn.execute(stmt)
    have = {r[1] for r in conn.execute("PRAGMA table_info(pre_candidates)")}
    for col, decl in (("question_id", "INTEGER NULL REFERENCES pre_questions(id)"), ("rep_file_id", "INTEGER NULL"),
                      ("tile_rank", "INTEGER NULL")):
        if col not in have:
            conn.execute(f"ALTER TABLE pre_candidates ADD COLUMN {col} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pre_candidates_question ON pre_candidates(question_id)")


def nav_version(conn: sqlite3.Connection) -> int:
    """How many times a table the sidebar counts has changed (0 when the row is missing)."""
    row = conn.execute("SELECT value FROM meta WHERE key='nav_version'").fetchone()
    return int(row[0]) if row else 0


def _migrate_16_to_17(conn: sqlite3.Connection) -> None:
    """The Pre lookup window (spec 2026-11-23-pre-lookup-design): the lookup_runs and lookup_files tables, empty."""
    for stmt in _schema_statements():
        if stmt.upper().startswith(("CREATE TABLE IF NOT EXISTS LOOKUP_RUNS", "CREATE TABLE IF NOT EXISTS LOOKUP_FILES")):
            conn.execute(stmt)


def _migrate_17_to_18(conn: sqlite3.Connection) -> None:
    """Faces side by side in the lookup window (spec 2026-11-23-lookup-move 5.1): the most alike face pair of a
    lookup row. Rows already there keep NULL until the next pmm lookup."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(lookup_files)")}  # made by 16->17 from today's schema
    for col in ("q_face_id", "ref_face_id"):
        if col not in have:
            conn.execute(f"ALTER TABLE lookup_files ADD COLUMN {col} INTEGER")


# The lookups by person, combo, group and run that the move plans, the person screens and the
# review pages make in loops scanned whole tables
_INDEXES_19 = ("idx_fgm_group", "idx_move_ops_batch_file", "idx_people_proposals_run", "idx_person_folders_person",
               "idx_persons_merged", "idx_person_files_person", "idx_person_files_combo")


def _migrate_18_to_19(conn: sqlite3.Connection) -> None:
    """Indexes only (taken from schema.sql, so a migrated database and a new one have the same ones): no data
    changes."""
    stmts = {s.split()[5]: s for s in _schema_statements() if s.upper().startswith("CREATE INDEX IF NOT EXISTS")}
    for name in _INDEXES_19:
        conn.execute(stmts[name])


def _migrate_19_to_20(conn: sqlite3.Connection) -> None:
    """The by-person page's plan (予定制, 2026-11-29): a new table, nothing else changes."""
    stmts = [s for s in _schema_statements() if s.upper().startswith("CREATE TABLE IF NOT EXISTS BP_PLANS")]
    conn.execute(stmts[0])


def _migrate_20_to_21(conn: sqlite3.Connection) -> None:
    """The by-person page's skipped folders (見送る, 2026-11-29): a new table, nothing else changes."""
    stmts = [s for s in _schema_statements() if s.upper().startswith("CREATE TABLE IF NOT EXISTS BP_SKIPS")]
    conn.execute(stmts[0])


def _migrate_21_to_22(conn: sqlite3.Connection) -> None:
    """The lookup accuracy (spec 2026-12-03-lookup-accuracy): two new tables, nothing else changes."""
    for name in ("LOOKUP_ACCURACY_RUNS", "LOOKUP_ACCURACY_PAIRS"):
        stmts = [s for s in _schema_statements() if s.upper().startswith(f"CREATE TABLE IF NOT EXISTS {name} ")]
        conn.execute(stmts[0])


def _migrate_22_to_23(conn: sqlite3.Connection) -> None:
    """Indexes for the columns the pages filter by (pre runs, a batch's created folders, one file's decisions)."""
    for s in _schema_statements():
        if s.upper().startswith("CREATE INDEX IF NOT EXISTS") and any(
                n in s for n in ("idx_pre_candidates_run", "idx_pre_main_candidates_run", "idx_created_dirs_batch",
                                 "idx_people_decisions_file")):
            conn.execute(s)


def _migrate_23_to_24(conn: sqlite3.Connection) -> None:
    """The skipped leftovers of a move (spec 2026-12-06-pre-leftovers): a new table, nothing else changes."""
    stmts = [s for s in _schema_statements() if s.upper().startswith("CREATE TABLE IF NOT EXISTS LEFTOVER_SKIPS")]
    conn.execute(stmts[0])


_FK_OFF = {"6", "7", "13"}  # steps that rebuild a referenced table: foreign keys off around them (only possible outside a transaction)

_MIGRATIONS = {
    "2": ("3", _migrate_2_to_3), "3": ("4", _migrate_3_to_4), "4": ("5", _migrate_4_to_5), "5": ("6", _migrate_5_to_6), "6": ("7", _migrate_6_to_7), "7": ("8", _migrate_7_to_8),
    "8": ("9", _migrate_8_to_9),
    "9": ("10", _migrate_9_to_10),
    "10": ("11", _migrate_10_to_11),
    "11": ("12", _migrate_11_to_12),
    "12": ("13", _migrate_12_to_13),
    "13": ("14", _migrate_13_to_14),
    "14": ("15", _migrate_14_to_15),
    "15": ("16", _migrate_15_to_16),
    "16": ("17", _migrate_16_to_17),
    "17": ("18", _migrate_17_to_18),
    "18": ("19", _migrate_18_to_19),
    "19": ("20", _migrate_19_to_20),
    "20": ("21", _migrate_20_to_21),
    "21": ("22", _migrate_21_to_22),
    "22": ("23", _migrate_22_to_23),
    "23": ("24", _migrate_23_to_24),
}  # found version -> (next version, step)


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
        conn.executescript(schema)
        conn.commit()
    found = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    if found != SCHEMA_VERSION and found in _MIGRATIONS:
        # keep everything here: pruning is left to the batch backups, which know the configured count
        backup_db(conn, path.parent / "backups", f"before-migrate-{found}", keep=10**6)
        while found in _MIGRATIONS:
            fk_off = found in _FK_OFF
            if fk_off:
                conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                # read again under the write lock: another process may have migrated meanwhile
                found = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
                if found not in _MIGRATIONS:
                    conn.rollback()
                    break
                nxt, step = _MIGRATIONS[found]
                step(conn)
                conn.execute("UPDATE meta SET value=? WHERE key='schema_version'", (nxt,))
                conn.commit()
            except BaseException:
                conn.rollback()
                conn.close()
                raise
            finally:
                if fk_off:
                    try:
                        conn.execute("PRAGMA foreign_keys=ON")
                    except sqlite3.ProgrammingError:  # closed after a failure
                        pass
            found = nxt
    if found != SCHEMA_VERSION:
        conn.close()
        raise SchemaMismatch(
            f"データベース {path} の版が {found} で、このツールの版 {SCHEMA_VERSION} と合いません。"
            " 古いデータベースは別の場所へ移し、新しく作り直してください（scan から）。"
        )
    return conn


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
