"""Move-op state changes: SQLite first, then one fsynced JSON line per change.

Order is deliberate: the DB commit comes first, then the journal line is appended
and fsynced. If we crash between the two, the DB (the source of truth) is ahead of
the journal file, never behind it.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path


def now_iso() -> str:
    return datetime.now().isoformat(timespec="microseconds")


class StateConflict(RuntimeError):
    """An op was not in the state the caller expected (another run changed it): nothing was written."""

    def __init__(self, op_id: int, expected: tuple[str, ...], actual: str | None, wanted: str):
        super().__init__(f"op {op_id} is {actual}, expected {'/'.join(expected)} (wanted {wanted})")
        self.op_id = op_id


class Journal:
    def __init__(self, conn: sqlite3.Connection, path: Path, settings=None):
        self.conn = conn
        self.path = Path(path)
        self.settings = settings  # given: a person move's file rows follow the files (pmm.move.relocate)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def set_state(
        self, op_id: int, state: str, reason: str | None = None, dst: str | None = None, *,
        expect: str | tuple[str, ...],
    ) -> None:
        """Change an op's state only if it is still in one of the `expect` states; otherwise raise
        StateConflict (a stale run can never downgrade a done/undone op)."""
        allowed = (expect,) if isinstance(expect, str) else tuple(expect)
        marks = ",".join("?" * len(allowed))
        ts = now_iso()
        if dst is None:
            cur = self.conn.execute(
                f"UPDATE move_ops SET state=?, reason=?, updated_at=? WHERE id=? AND state IN ({marks})",
                (state, reason, ts, op_id, *allowed),
            )
        else:
            cur = self.conn.execute(
                f"UPDATE move_ops SET state=?, reason=?, dst=?, updated_at=? WHERE id=? AND state IN ({marks})",
                (state, reason, dst, ts, op_id, *allowed),
            )
        if cur.rowcount == 0:
            self.conn.rollback()
            now = self.conn.execute("SELECT state FROM move_ops WHERE id=?", (op_id,)).fetchone()
            raise StateConflict(op_id, allowed, now["state"] if now else None, state)
        if self.settings is not None:
            from pmm.move.relocate import on_state
            on_state(self.conn, self.settings, op_id, state)
        self.conn.commit()
        self._append(op_id, state, reason, ts)

    def set_undo_dst(self, op_id: int, undo_dst: str | None) -> None:
        """Record (or clear) where undo is about to move the file; the op state is unchanged."""
        ts = now_iso()
        self.conn.execute("UPDATE move_ops SET undo_dst=?, updated_at=? WHERE id=?", (undo_dst, ts, op_id))
        self.conn.commit()
        self._append(op_id, None, None, ts, force_undo_dst=True)

    def _append(
        self, op_id: int, state: str | None, reason: str | None, ts: str, force_undo_dst: bool = False
    ) -> None:
        row = self.conn.execute(
            "SELECT batch_id, dst, src, undo_dst, state FROM move_ops WHERE id=?", (op_id,)
        ).fetchone()
        entry = {
            "op_id": op_id,
            "batch_id": row["batch_id"],
            "state": state or row["state"],
            "reason": reason,
            "dst": row["dst"],
            "src": row["src"],
            "ts": ts,
        }
        if row["undo_dst"] or force_undo_dst:  # only undo-phase lines carry it (null = cleared)
            entry["undo_dst"] = row["undo_dst"]
        line = json.dumps(entry, ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
