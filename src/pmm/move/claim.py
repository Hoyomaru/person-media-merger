"""Exclusive per-batch claim for execute and undo, across threads and processes.

Two guards, both needed:
- a lock file (data_dir/locks/batch-<id>.lock, msvcrt byte lock, non-blocking) that the OS drops when
  the holder dies, so a crash never leaves the batch locked;
- batches.runner / runner_since, claimed atomically under BEGIN IMMEDIATE, so the web page can show
  "running" and a second claimant is refused even before it looks at the lock file.
A runner value left behind by a crashed process is stale: whoever gets the lock file may take it over.
"""
from __future__ import annotations

import contextlib
import msvcrt
import os
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path

from pmm.config import Settings
from pmm.move.journal import now_iso


class BatchBusy(Exception):
    """Another execute/undo holds this batch."""

    def __init__(self, batch_id: int):
        super().__init__(f"batch {batch_id} is running")
        self.batch_id = batch_id


def lock_path(settings: Settings, batch_id: int) -> Path:
    return Path(settings.data_dir) / "locks" / f"batch-{batch_id}.lock"


def _try_lock(path: Path) -> int | None:
    """fd holding the byte lock, or None when someone else holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        return None
    return fd


def _unlock(fd: int) -> None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    os.close(fd)


def batch_is_busy(conn: sqlite3.Connection, settings: Settings, batch_id: int) -> bool:
    """For display: a runner is recorded AND somebody really holds the lock (a crashed runner is not busy)."""
    row = conn.execute("SELECT runner FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None or not row["runner"]:
        return False
    fd = _try_lock(lock_path(settings, batch_id))
    if fd is None:
        return True
    _unlock(fd)
    return False


@contextlib.contextmanager
def claim_batch(conn: sqlite3.Connection, settings: Settings, batch_id: int, action: str) -> Iterator[None]:
    """Hold the batch exclusively for the duration; raises BatchBusy when somebody else has it."""
    fd = _try_lock(lock_path(settings, batch_id))
    if fd is None:
        raise BatchBusy(batch_id)
    me = f"{action}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    try:
        if conn.in_transaction:
            conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE batches SET runner=?, runner_since=? WHERE id=? AND runner IS NULL",
                (me, now_iso(), batch_id),
            )
            if cur.rowcount == 0:
                # we hold the lock file, so whoever is recorded here died without releasing: take over
                cur = conn.execute(
                    "UPDATE batches SET runner=?, runner_since=? WHERE id=?", (me, now_iso(), batch_id)
                )
            if cur.rowcount == 0:
                raise ValueError(f"unknown batch {batch_id}")
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
        try:
            yield
        finally:
            with contextlib.suppress(sqlite3.Error):
                if conn.in_transaction:
                    conn.rollback()
            conn.execute("UPDATE batches SET runner=NULL, runner_since=NULL WHERE id=? AND runner=?", (batch_id, me))
            conn.commit()
    finally:
        _unlock(fd)
