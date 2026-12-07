"""Let a human settle an 'ambiguous' op after checking the disk. Moves nothing and deletes nothing:
it only records what the disk shows, via the journal (reason 'resolved_by_user').
'missing' (2026-12-03): the file is in neither place (removed by hand after a crash). The op is skipped, so the
batch's other ops can run; it used to stay ambiguous for good, as 'done' needs dst and 'planned' needs src."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Literal

from pmm.config import Settings
from pmm.move.claim import claim_batch
from pmm.move.executor import journal_path
from pmm.move.journal import Journal
from pmm.move.verify import Stop, anchors_of, fp_of, present


@dataclass
class ResolveResult:
    ok: bool
    lines: list[str] = field(default_factory=list)


AS_STATES = ("done", "planned", "missing")


def resolve_op(
    conn: sqlite3.Connection, settings: Settings, op_id: int, as_state: Literal["done", "planned", "missing"]
) -> ResolveResult:
    if as_state not in AS_STATES:
        raise ValueError(f"as_state must be one of {AS_STATES}")
    op = conn.execute("SELECT * FROM move_ops WHERE id=?", (op_id,)).fetchone()
    if op is None:
        return ResolveResult(False, [f"op {op_id} not found"])
    if op["state"] != "ambiguous":
        return ResolveResult(False, [f"op {op_id} is {op['state']}, not ambiguous: nothing to resolve"])
    with claim_batch(conn, settings, op["batch_id"], "resolve"):  # BatchBusy while a run holds the batch
        return _resolve_claimed(conn, settings, op_id, as_state)


def _resolve_claimed(conn: sqlite3.Connection, settings: Settings, op_id: int, as_state: str) -> ResolveResult:
    op = conn.execute("SELECT * FROM move_ops WHERE id=?", (op_id,)).fetchone()
    if op["state"] != "ambiguous":
        return ResolveResult(False, [f"op {op_id} is {op['state']}, not ambiguous: nothing to resolve"])
    lines: list[str] = []
    src, dst = op["src"], op["dst"]
    try:
        retreat_anchor, src_anchor = anchors_of(conn, settings, op)
        src_there = present(src, src_anchor)
        dst_there = bool(dst) and present(dst, retreat_anchor)
        lines.append(f"src {'exists' if src_there else 'missing'}: {src}")
        lines.append(f"dst {'exists' if dst_there else 'missing'}: {dst}")
        src_ok = dst_ok = False
        if src_there:
            src_ok = fp_of(src, op["fp"], settings) == op["fp"]
            lines.append(f"src fingerprint {'matches' if src_ok else 'DIFFERS'}")
        if dst_there:
            dst_ok = fp_of(dst, op["fp"], settings) == op["fp"]
            lines.append(f"dst fingerprint {'matches' if dst_ok else 'DIFFERS'}")
    except (Stop, OSError) as e:
        reason = e.reason if isinstance(e, Stop) else f"error:{e.errno}"
        lines.append(f"cannot check the disk ({reason}): nothing changed")
        return ResolveResult(False, lines)

    if as_state == "missing":
        if src_there or dst_there:
            lines.append("refused: --as missing needs the file at neither src nor dst; use done or planned")
            return ResolveResult(False, lines)
        Journal(conn, journal_path(settings, op["batch_id"]), settings).set_state(
            op_id, "skipped", "missing_resolved_by_user", expect="ambiguous"
        )
        lines.append(f"op {op_id} recorded as skipped (missing_resolved_by_user): the batch's other ops can run")
        return ResolveResult(True, lines)
    if as_state == "done":
        if not (dst_there and dst_ok):
            lines.append("refused: --as done needs the file at dst with a matching fingerprint")
            return ResolveResult(False, lines)
        if src_there:
            lines.append(f"note: a file also exists at src ({src}); it is left untouched, decide by hand which copy to keep")
    else:
        if dst_there:
            lines.append(
                f"refused: both paths exist; decide by hand which copy is surplus (nothing is deleted by this tool):\n"
                f"  src: {src}\n  dst: {dst}"
            )
            return ResolveResult(False, lines)
        if not (src_there and src_ok):
            lines.append("refused: --as planned needs the file at src with a matching fingerprint and nothing at dst")
            return ResolveResult(False, lines)

    Journal(conn, journal_path(settings, op["batch_id"]), settings).set_state(
        op_id, as_state, "resolved_by_user", expect="ambiguous"
    )
    lines.append(f"op {op_id} recorded as {as_state} (resolved_by_user)")
    return ResolveResult(True, lines)
