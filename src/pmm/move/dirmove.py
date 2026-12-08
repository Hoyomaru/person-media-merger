"""Folder renames of a person move (stage 1c): a person folder already on the NAS gets its new name or place
as a whole, never by moving its files one by one (an emptied old folder could not be cleaned up: nothing is
deleted). Same rules as file moves: planned -> running -> done, recorded before the rename runs, never over an
existing folder, undone newest first. Whenever the outcome is not certain (a run that stopped, a rename that
reported an error, an earlier ambiguous one) the disk is asked again; when the NAS does not answer, the run stops
and nothing is decided.
"""
from __future__ import annotations

import json
import ntpath
import os
import sqlite3

from pmm.config import Settings
from pmm.fs.winmove import MoveResult
from pmm.move.journal import now_iso
from pmm.move.relocate import set_place, split, under
from pmm.move.verify import Stop

_isdir = os.path.isdir  # one name for "is this folder there", so a test can play an unreachable NAS


def _log(journal_file, op_id: int, batch_id: int, state: str, reason: str | None, src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(journal_file), exist_ok=True)
    line = json.dumps({"dir_op_id": op_id, "batch_id": batch_id, "state": state, "reason": reason, "src": src,
                       "dst": dst, "ts": now_iso()}, ensure_ascii=False)
    with open(journal_file, "a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


def _commit(conn, journal_file, op, state: str, reason: str | None = None) -> None:
    conn.execute("UPDATE dir_ops SET state=?, reason=?, updated_at=? WHERE id=?", (state, reason, now_iso(), op["id"]))
    conn.commit()
    _log(journal_file, op["id"], op["batch_id"], state, reason, op["src"], op["dst"])


def _follow(conn: sqlite3.Connection, settings: Settings, src: str, dst: str) -> None:
    """Rows of files inside the folder, the placed folder and the person's folder record: from src to dst."""
    a, b = split(settings, src), split(settings, dst)
    if a is None or b is None:
        return
    low, high = under(a[1])
    for fid, rel in conn.execute("SELECT id, rel_path FROM files WHERE root=? AND rel_path >= ? AND rel_path < ?",
                                 (a[0], low, high)).fetchall():
        set_place(conn, fid, b[0], b[1] + rel[len(a[1]):])
    conn.execute("UPDATE placed SET path=? WHERE path=?", (ntpath.normpath(dst), ntpath.normpath(src)))
    conn.execute("UPDATE person_folders SET root=?, rel_dir=? WHERE root=? AND rel_dir=?", (b[0], b[1], a[0], a[1]))


def _judge(old: str, new: str) -> str:
    """'done' when only the new folder is there, 'planned' when only the old one, 'ambiguous' when both or
    (with the NAS answering) neither. Raises Stop when neither parent folder answers."""
    o, n = _isdir(old), _isdir(new)
    if n and not o:
        return "done"
    if o and not n:
        return "planned"
    if not o and not n and not (_isdir(os.path.dirname(old)) or _isdir(os.path.dirname(new))):
        raise Stop("error:unreachable")
    return "ambiguous"


def recover_dir_ops(conn: sqlite3.Connection, settings: Settings, journal_file, batch_id: int) -> list[int]:
    """Judge again every running or ambiguous folder rename of the batch. Returns the ids still ambiguous.
    Raises Stop (nothing changed for that op) when the NAS does not answer."""
    out = []
    for op in conn.execute("SELECT * FROM dir_ops WHERE batch_id=? AND state IN ('running','ambiguous') ORDER BY seq",
                           (batch_id,)).fetchall():
        verdict = _judge(op["src"], op["dst"])
        if verdict == "done":
            _follow(conn, settings, op["src"], op["dst"])
            _commit(conn, journal_file, op, "done", "recovered")
        elif verdict == "planned":
            _commit(conn, journal_file, op, "planned")
        else:
            if op["state"] != "ambiguous":
                _commit(conn, journal_file, op, "ambiguous", "recovered")
            out.append(op["id"])
    return out


def run_dir_ops(conn: sqlite3.Connection, settings: Settings, journal_file, batch_id: int, mover) -> list[tuple[int, str]]:
    """Run the planned folder renames of the batch, in order. Returns (op id, reason) for those skipped or left
    ambiguous. Raises Stop when the NAS does not answer."""
    out = []
    for op in conn.execute("SELECT * FROM dir_ops WHERE batch_id=? AND state='planned' ORDER BY seq", (batch_id,)).fetchall():
        if not _isdir(op["src"]):
            if not _isdir(os.path.dirname(op["src"])):
                raise Stop("error:unreachable")
            _commit(conn, journal_file, op, "skipped", "src_missing")
            out.append((op["id"], "src_missing"))
            continue
        if os.path.exists(op["dst"]):
            _commit(conn, journal_file, op, "skipped", "dst_exists")
            out.append((op["id"], "dst_exists"))
            continue
        from pmm.move.executor import _ensure_dirs

        try:  # the levels made here are recorded, so the undo removes them again
            _ensure_dirs(conn, batch_id, os.path.dirname(op["dst"]))
        except OSError as e:
            raise Stop(f"error:{e.errno}") from e  # the rest would fail the same way: stop, keep them planned
        _commit(conn, journal_file, op, "running")  # recorded BEFORE the rename runs
        try:
            result, code = mover(op["src"], op["dst"])
        except OSError as e:
            raise Stop(f"error:{e.errno}") from e  # left 'running': the next run asks the disk
        verdict = "done" if result is MoveResult.OK else _judge(op["src"], op["dst"])
        if verdict == "done":
            _follow(conn, settings, op["src"], op["dst"])
            _commit(conn, journal_file, op, "done")
        elif verdict == "planned":  # nothing moved
            reason = {MoveResult.EXISTS: "dst_exists", MoveResult.CROSS_DEVICE: "cross_device"}.get(result, f"error:{code}")
            _commit(conn, journal_file, op, "skipped", reason)
            out.append((op["id"], reason))
        else:
            _commit(conn, journal_file, op, "ambiguous", f"error:{code}")
            out.append((op["id"], "ambiguous"))
    return out


UNDO_STARTED = "undo_started"  # dir_ops.reason of a done op whose undo rename may have run (2026-12-03)


def undo_dir_ops(conn: sqlite3.Connection, settings: Settings, journal_file, batch_id: int, mover,
                 later: list[tuple[int, str]] | None = None) -> list[tuple[int, str]]:
    """Put renamed folders back, newest first; never over a folder that is there again. Renames an earlier undo
    skipped are tried again (the owner may have cleared the cause). Returns the ones skipped this time. A rename that cannot go back right now (the folder is held open, access refused) stays done for the
    next undo and goes to `later`. Raises Stop when the NAS does not answer (the op stays done)."""
    out = []
    if later is None:
        later = []
    for op in conn.execute("SELECT * FROM dir_ops WHERE batch_id=? AND state IN ('done','undo_skipped') ORDER BY seq DESC", (batch_id,)).fetchall():
        if not _isdir(op["dst"]):
            if not _isdir(os.path.dirname(op["dst"])):
                raise Stop("error:unreachable")
            if op["reason"] == UNDO_STARTED and _isdir(op["src"]):
                # an earlier undo put it back and died before recording it: the rows follow it now
                _follow(conn, settings, op["dst"], op["src"])
                _commit(conn, journal_file, op, "undone", "recovered")
                continue
            _commit(conn, journal_file, op, "undo_skipped", "dst_missing")
            out.append((op["id"], "dst_missing"))
            continue
        if os.path.exists(op["src"]):
            _commit(conn, journal_file, op, "undo_skipped", "src_taken")
            out.append((op["id"], "src_taken"))
            continue
        if not _isdir(os.path.dirname(op["src"])):
            from pmm.cleanup import recreate_cleaned

            try:
                back = recreate_cleaned(conn, os.path.dirname(op["src"]))  # the owner had the cleanup remove it
            except OSError as e:
                raise Stop(f"error:{e.errno}") from e
            if not back:  # the owner removed it: never recreated
                _commit(conn, journal_file, op, "undo_skipped", "src_dir_missing")
                out.append((op["id"], "src_dir_missing"))
                continue
        # marked BEFORE the rename (the op stays done): a run that dies right after it is known by the next undo
        conn.execute("UPDATE dir_ops SET reason=? WHERE id=?", (UNDO_STARTED, op["id"]))
        conn.commit()
        try:
            result, code = mover(op["dst"], op["src"])
        except OSError as e:
            raise Stop(f"error:{e.errno}") from e  # the op stays done
        verdict = "undone" if result is MoveResult.OK else {"done": "undone", "planned": "keep"}.get(_judge(op["dst"], op["src"]), "ambiguous")
        if verdict == "undone":
            _follow(conn, settings, op["dst"], op["src"])
            _commit(conn, journal_file, op, "undone")
        elif verdict == "keep":  # nothing moved: stays done, tried again by the next undo
            conn.execute("UPDATE dir_ops SET reason=? WHERE id=?", (op["reason"], op["id"]))  # the mark goes
            conn.commit()
            later.append((op["id"], f"error:{code}"))
        else:
            raise Stop(f"error:{code}")  # both or neither folder: leave it done for a person to look at
    return out
