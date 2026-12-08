"""Run a planned batch. Files are moved ONLY through the injected mover (move_no_replace):
never overwritten, copied or deleted. Every step is recorded before and after."""
from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass, field
from pathlib import Path

from pmm.config import Settings
from pmm.db import backup_db
from pmm.fs.winmove import move_no_replace
from pmm.move.claim import claim_batch
from pmm.move.journal import Journal
from pmm.move.names import FolderNames
from pmm.move.place import Mover, place
from pmm.move.verify import Stop, anchors_of, confirm_missing, fp_of, judge_running, sidecar_name
from pmm.move.snapshot import SnapshotCheckerProtocol, SnapshotRequired



@dataclass
class BatchReport:
    done: int = 0
    skipped: list[tuple[int, str]] = field(default_factory=list)
    ambiguous: list[int] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)  # batch stopped at this op, op left planned
    dir_skipped: list[tuple[int, str]] = field(default_factory=list)  # folder renames (dir_ops ids), apart


_Stop = Stop  # shared with undo (move/verify.py)


class OneBackup:
    """One copy of the database for one action of the owner (a click that runs a duplicates' batch and a move, a
    plan run of many people): taken when the first batch of it starts and shared by the rest, so the copy from before
    the action is not pruned away by the action's own batches (db_backups_keep)."""

    def __init__(self) -> None:
        self.path: Path | None = None

    def take(self, conn: sqlite3.Connection, settings: Settings, batch_id: int) -> Path:
        if self.path is None:
            self.path = backup_db(
                conn, Path(settings.data_dir) / "backups", f"batch-{batch_id}", settings.move.db_backups_keep
            )
        return self.path


def journal_path(settings: Settings, batch_id: int) -> Path:
    return Path(settings.data_dir) / "journal" / f"batch-{batch_id}.jsonl"


def _recover(conn: sqlite3.Connection, batch_id: int, settings: Settings) -> tuple[int, list[int], tuple[int, str] | None]:
    """Re-judge every 'running' op and every 'ambiguous' one (a transient state may have cleared).
    Returns (recovered done count, ids still ambiguous, (op id, reason) of the op the disk could not
    answer for -- that op and the rest are left as they were)."""
    journal = Journal(conn, journal_path(settings, batch_id), settings)
    recovered_done = 0
    ambiguous: list[int] = []
    for op in conn.execute(
        "SELECT * FROM move_ops WHERE batch_id=? AND state IN ('running','ambiguous') ORDER BY seq", (batch_id,)
    ).fetchall():
        try:
            verdict = judge_running(op, settings, anchors_of(conn, settings, op))
        except _Stop as stop:
            return recovered_done, ambiguous, (op["id"], stop.reason)
        if verdict == "ambiguous":
            if op["state"] != "ambiguous":
                journal.set_state(op["id"], "ambiguous", "recovered", expect=("running",))
            ambiguous.append(op["id"])
            continue
        journal.set_state(
            op["id"], verdict, None if verdict == "planned" else "recovered", expect=("running", "ambiguous")
        )
        recovered_done += verdict == "done"
    return recovered_done, ambiguous, None


def _share_gone(folder: str) -> bool:
    """After an OSError on a destination folder: True when nothing on the way up answers (the share or the NAS is
    gone, e.g. a separate retreat_dir share was cut off), so every later op would fail too and the batch stops,
    as an undo does. False when an existing folder above answers: a problem of this one op, which is skipped."""
    p = folder
    while True:
        try:
            os.stat(p)
            return False
        except (FileNotFoundError, NotADirectoryError):
            parent = os.path.dirname(p)
            if parent == p:
                return True
            p = parent
        except OSError:
            return True


def _ensure_dirs(conn: sqlite3.Connection, batch_id: int, folder: str) -> None:
    """Create missing levels one at a time; record each level we create, committed BEFORE it is made, so a run that
    dies right after os.mkdir still has it for undo (2026-12-03). A level that is there after all, or could not
    be made, is unrecorded again. A record left for a level never made is harmless: undo only removes empty
    folders, and one that is not there is passed over."""
    missing = []
    p = folder
    while p and not os.path.isdir(p):
        missing.append(p)
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    for level in reversed(missing):
        row = conn.execute(
            "INSERT INTO created_dirs(batch_id, path, depth) VALUES (?,?,?)",
            (batch_id, level, len(Path(level).parts)),
        ).lastrowid
        conn.commit()
        try:
            os.mkdir(level)
        except OSError as e:
            conn.execute("DELETE FROM created_dirs WHERE rowid=?", (row,))
            conn.commit()
            if isinstance(e, FileExistsError):
                continue  # someone else made it: not ours
            raise


def execute_batch(
    conn: sqlite3.Connection,
    settings: Settings,
    batch_id: int,
    snapshot: SnapshotCheckerProtocol,
    mover: Mover = move_no_replace,
    backup: OneBackup | None = None,
) -> BatchReport:
    """Run a batch. `backup`: the action's one copy of the database (taken here if it was not yet); none given, the
    batch takes its own."""
    if conn.execute("SELECT 1 FROM batches WHERE id=?", (batch_id,)).fetchone() is None:
        raise ValueError(f"unknown batch {batch_id}")
    from pmm.fpsettings import check_fp_settings

    check_fp_settings(conn, settings)  # FingerprintSettingsChanged: every video would read as changed
    status = snapshot.check()
    if not status.ok:
        raise SnapshotRequired(status.message)  # nothing touched: no backup, no state change
    with claim_batch(conn, settings, batch_id, "execute"):  # BatchBusy: nothing touched
        return _execute_claimed(conn, settings, batch_id, status, mover, backup or OneBackup())


def _execute_claimed(
    conn: sqlite3.Connection, settings: Settings, batch_id: int, status, mover: Mover, backup: OneBackup
) -> BatchReport:
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()  # state as of the claim
    if batch["state"] not in ("planned", "running"):
        raise ValueError(f"batch {batch_id} is {batch['state']}, not executable")

    report = BatchReport()
    report.done, report.ambiguous, stopped = _recover(conn, batch_id, settings)
    if stopped:
        report.errors.append(stopped)
        return report  # the disk does not answer: nothing was changed, try again later
    if report.ambiguous:
        return report
    if batch["kind"] == "person_move":  # folder renames whose outcome is not known yet: ask the disk again
        from pmm.move.dirmove import recover_dir_ops
        try:
            unsure = recover_dir_ops(conn, settings, journal_path(settings, batch_id), batch_id)
        except _Stop as stop:
            report.errors.append((0, stop.reason))
            return report
        if unsure:
            report.errors += [(i, "dir_ambiguous") for i in unsure]  # kept apart from move op ids
            return report

    conn.execute(
        "UPDATE batches SET db_backup=?, snapshot_name=?, state='running' WHERE id=?",
        (str(backup.take(conn, settings, batch_id)), status.newest_name, batch_id),
    )
    conn.commit()

    journal = Journal(conn, journal_path(settings, batch_id), settings)
    if batch["kind"] == "person_move":  # folder renames first: later file moves go into the renamed folders
        from pmm.move.dirmove import run_dir_ops
        try:
            renamed = run_dir_ops(conn, settings, journal_path(settings, batch_id), batch_id, mover)
        except _Stop as stop:
            report.errors.append((0, stop.reason))
            return report  # batch stays 'running'
        if any(reason == "ambiguous" for _, reason in renamed):
            report.errors += [(i, "dir_ambiguous") for i, reason in renamed if reason == "ambiguous"]
            return report
        report.dir_skipped += renamed
    ops = conn.execute(
        "SELECT * FROM move_ops WHERE batch_id=? AND state='planned' ORDER BY seq", (batch_id,)
    ).fetchall()
    keep_cache: dict[int, str | None] = {}
    names = FolderNames()  # each destination folder is listed once per run, not once per file
    for op in ops:
        try:
            outcome = _run_op(conn, settings, journal, batch_id, op, mover, keep_cache, names)
        except _Stop as stop:
            report.errors.append((op["id"], stop.reason))
            conn.execute(  # keep it as it is but make the cause visible in the history
                "UPDATE move_ops SET reason=? WHERE id=? AND state IN ('planned','running')", (stop.reason, op["id"])
            )
            conn.commit()
            return report  # batch stays 'running'; this and later ops stay 'planned'
        if outcome == "done":
            report.done += 1
        elif outcome == "ambiguous":
            report.ambiguous.append(op["id"])
            return report  # stop at once; batch stays 'running' until a human resolves it
        else:
            report.skipped.append((op["id"], outcome))

    conn.execute("UPDATE batches SET state='done' WHERE id=? AND state='running'", (batch_id,))
    conn.commit()
    return report


def _skip(journal: Journal, op_id: int, reason: str) -> str:
    journal.set_state(op_id, "skipped", reason, expect=("planned", "running"))
    return reason


def _run_op(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    batch_id: int,
    op: sqlite3.Row,
    mover: Mover,
    keep_cache: dict[int, str | None] | None = None,
    names: FolderNames | None = None,
) -> str:
    """Returns 'done', 'ambiguous', or the skip reason."""
    if names is None:
        names = FolderNames()
    op_id, src = op["id"], op["src"]
    file = conn.execute("SELECT kind, parent_id FROM files WHERE id=?", (op["file_id"],)).fetchone()
    if file is None:
        return _skip(journal, op_id, "file_row_missing")
    is_sidecar = file["kind"] == "sidecar" and file["parent_id"] is not None

    parent = None
    if is_sidecar:
        parent = conn.execute(
            "SELECT * FROM move_ops WHERE batch_id=? AND file_id=?", (batch_id, file["parent_id"])
        ).fetchone()
        if parent is None:
            return _skip(journal, op_id, "parent_not_planned")
        if parent["state"] != "done":
            if parent["state"] == "skipped" and parent["reason"]:
                return _skip(journal, op_id, parent["reason"])
            return _skip(journal, op_id, f"parent_{parent['state']}")

    if not is_sidecar and op["keep_file_id"] is not None:  # never move the last copy
        if keep_cache is None:
            keep_cache = {}
        if op["keep_file_id"] not in keep_cache:
            keep_cache[op["keep_file_id"]] = _check_keep(conn, settings, op["keep_file_id"])
        if keep_cache[op["keep_file_id"]]:
            return _skip(journal, op_id, keep_cache[op["keep_file_id"]])

    try:
        st = os.stat(src)
    except FileNotFoundError:
        try:
            os.stat(os.path.dirname(src))  # folder must still be reachable to call the file missing
        except OSError as e:
            # the folder alone gone (moved away in Explorer) while the share answers: this file is missing, the
            # rest goes on (2026-11-29: one folder stopped a whole move); nothing answering: stop, as before
            if isinstance(e, (FileNotFoundError, NotADirectoryError)) and not _share_gone(os.path.dirname(src)):
                return _skip(journal, op_id, "src_missing")
            raise _Stop(f"error:{e.errno}") from e
        return _skip(journal, op_id, "src_missing")
    except OSError as e:
        raise _Stop(f"error:{e.errno}") from e
    if not stat.S_ISREG(st.st_mode):
        return _skip(journal, op_id, "src_missing")
    try:
        if fp_of(src, op["fp"], settings) != op["fp"]:
            return _skip(journal, op_id, "changed")
    except FileNotFoundError:
        return _skip(journal, op_id, "src_missing")
    except OSError as e:
        raise _Stop(f"error:{e.errno}") from e

    if is_sidecar:
        folder = os.path.dirname(parent["dst"])
        wanted = sidecar_name(src, parent["src"], os.path.basename(parent["dst"]))
    else:
        folder = os.path.dirname(op["dst"])
        wanted = os.path.basename(src)

    try:
        _ensure_dirs(conn, batch_id, folder)
    except OSError as e:
        if _share_gone(folder):
            raise _Stop(f"error:{e.errno}") from e  # the rest would fail the same way: stop, keep them planned
        return _skip(journal, op_id, f"error:{e.errno}")

    def list_failed(e: OSError) -> str:
        if _share_gone(folder):
            raise _Stop(f"error:{e.errno}") from e
        return _skip(journal, op_id, f"error:{e.errno}")

    def not_moved(why: str) -> None:
        if why == "exists" and not is_sidecar:  # nothing moved: back to 'planned' so a crash is not read as ambiguous
            journal.set_state(op_id, "planned", None, os.path.join(folder, os.path.basename(src)), expect=("running",))

    def ok() -> str:
        journal.set_state(op_id, "done", expect=("running",))
        return "done"

    return place(
        src, folder, wanted, sidecar=is_sidecar, names=names, mover=mover,
        skip=lambda reason: _skip(journal, op_id, reason),
        record=lambda dst: journal.set_state(op_id, "running", None, dst, expect=("planned", "running")),
        ok=ok, not_moved=not_moved,
        failed=lambda dst, code: _after_failure(conn, settings, journal, op_id, code),
        list_failed=list_failed,
    )


def _check_keep(conn: sqlite3.Connection, settings: Settings, keep_id: int) -> str | None:
    """None when the group's keep file is still at its place with its recorded fingerprint,
    otherwise 'keep_missing'. _Stop when the disk does not answer."""
    row = conn.execute("SELECT root, rel_path, fp FROM files WHERE id=?", (keep_id,)).fetchone()
    root = next((r for r in settings.roots if row and r.name == row["root"]), None)
    if row is None or root is None or not row["fp"]:
        return "keep_missing"
    path = os.path.normpath(os.path.join(root.path, row["rel_path"]))
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            return "keep_missing"
        return None if fp_of(path, row["fp"], settings) == row["fp"] else "keep_missing"
    except (FileNotFoundError, NotADirectoryError):
        confirm_missing(path, root.path)  # only 'missing' if something above it answers
        return "keep_missing"
    except OSError as e:
        raise _Stop(f"error:{e.errno}") from e


def _after_failure(conn: sqlite3.Connection, settings: Settings, journal: Journal, op_id: int, code) -> str:
    """The mover failed or raised: whether the rename happened is decided by the disk, not by the code."""
    row = conn.execute("SELECT * FROM move_ops WHERE id=?", (op_id,)).fetchone()
    verdict = judge_running(row, settings, anchors_of(conn, settings, row))  # _Stop: leave it running
    if verdict == "planned":
        return _skip(journal, op_id, f"error:{code}")
    journal.set_state(op_id, verdict, "recovered", expect=("running",))
    return verdict
