"""Put a batch's files back, newest op first. Files are moved ONLY through the injected mover
(move_no_replace): never overwritten, copied or deleted. The one deletion allowed here is os.rmdir
of an empty folder this very batch created (recorded in created_dirs)."""
from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import dataclass, field

from pmm.config import Settings
from pmm.db import rows_in
from pmm.fs.winmove import move_no_replace
from pmm.move.executor import journal_path
from pmm.move.claim import claim_batch
from pmm.move.journal import Journal
from pmm.move.names import FolderNames
from pmm.move.place import Mover, place
from pmm.move.verify import Stop, anchors_of, confirm_missing, exists, fp_of, sidecar_name

class UndoBlocked(Exception):
    def __init__(self, blockers: list[int]):
        super().__init__(f"newer batches touch the same files: {blockers}")
        self.blockers = blockers


@dataclass
class UndoReport:
    undone: int = 0
    skipped: list[tuple[int, str]] = field(default_factory=list)
    removed_dirs: list[str] = field(default_factory=list)
    ambiguous: list[int] = field(default_factory=list)  # undo stopped at this op, op left 'done'
    errors: list[tuple[int, str]] = field(default_factory=list)  # environment trouble, undo stopped
    dir_skipped: list[tuple[int, str]] = field(default_factory=list)  # folder renames (dir_ops ids), apart


_Stop = Stop  # shared with the executor (move/verify.py)

# Ops an undo tries: those still done, and those an earlier undo could not put back (the owner may have cleared the
# cause since: a folder made again, a name freed). Each check is made again, so one that still fails is skipped again.
_TRIED = ("done", "undo_skipped")


class _NotNow(Exception):
    """This op cannot go back right now (the file is held open, access is refused, its media is waiting): it stays
    'done', so the next undo tries it again, and the undo goes on with the others."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Ambiguous(Exception):
    """Disk state does not say whether the file was moved back: stop, a human must look."""


def undoable(conn: sqlite3.Connection, batch_id: int, state: str) -> bool:
    """Whether the batch can be undone (again): done or partially undone, or undone while some of its files or folders
    could not be put back (an undo before 2026-12-08 marked such a batch undone)."""
    if state in ("done", "partially_undone"):
        return True
    return state == "undone" and conn.execute(
        "SELECT 1 FROM move_ops WHERE batch_id=? AND state='undo_skipped' UNION ALL"
        " SELECT 1 FROM dir_ops WHERE batch_id=? AND state='undo_skipped'", (batch_id, batch_id)).fetchone() is not None


def undo_blockers(conn: sqlite3.Connection, batch_id: int) -> list[int]:
    """Newer, still-live batches that touch any file this batch moved. Ops that did nothing
    ('skipped', 'undone') do not count: they no longer hold the file anywhere. Nor do ops an undo could not put back
    ('undo_skipped'): the file is not where this batch left it, so this batch only skips it (dst_missing) and nothing
    moves; were they counted, one file the owner edited would hold every older batch for good."""
    rows = conn.execute(
        """SELECT DISTINCT b.id FROM batches b JOIN move_ops n ON n.batch_id = b.id
           WHERE b.id > ? AND b.state IN ('done','running','partially_undone')
             AND n.state NOT IN ('skipped','undone','undo_skipped')
             AND n.file_id IN (SELECT file_id FROM move_ops WHERE batch_id = ?)
           ORDER BY b.id""",
        (batch_id, batch_id),
    ).fetchall()
    out = {r[0] for r in rows}
    # stage 1c: a newer folder rename that moved a folder this batch filled (or renamed) must go back first; what an
    # earlier undo could not put back counts too, as this undo tries it again
    folders = {os.path.normcase(os.path.dirname(r[0])) for r in conn.execute(
        "SELECT dst FROM move_ops WHERE batch_id=? AND state IN ('done','undo_skipped')", (batch_id,)) if r[0]}
    dir_dsts = [r[0] for r in conn.execute(
        "SELECT dst FROM dir_ops WHERE batch_id=? AND state IN ('done','undo_skipped')", (batch_id,))]
    folders |= {os.path.normcase(d) for d in dir_dsts}
    renamed = [os.path.normcase(d) + os.sep for d in dir_dsts]
    if renamed:  # a newer move that put files into, or took files out of, a folder this batch renamed (undo_skipped
        # counts here: renaming the folder back would carry that file along, away from its recorded place)
        for bid, src, dst in conn.execute(
                "SELECT o.batch_id, o.src, o.dst FROM move_ops o JOIN batches b ON b.id=o.batch_id WHERE o.batch_id > ?"
                " AND b.state IN ('done','running','partially_undone') AND o.state NOT IN ('skipped','undone','planned')",
                (batch_id,)):
            if any(os.path.normcase(p or "").startswith(r) for p in (src, dst) for r in renamed):
                out.add(bid)
    if folders:
        for bid, src in conn.execute(
                "SELECT d.batch_id, d.src FROM dir_ops d JOIN batches b ON b.id=d.batch_id WHERE d.batch_id > ?"
                " AND b.state IN ('done','running','partially_undone') AND d.state IN ('done','running','ambiguous')",
                (batch_id,)):
            if os.path.normcase(src) in folders:
                out.add(bid)
    return sorted(out)


def undo_batch(
    conn: sqlite3.Connection, settings: Settings, batch_id: int, mover: Mover = move_no_replace
) -> UndoReport:
    if conn.execute("SELECT 1 FROM batches WHERE id=?", (batch_id,)).fetchone() is None:
        raise ValueError(f"unknown batch {batch_id}")
    from pmm.fpsettings import check_fp_settings

    check_fp_settings(conn, settings)  # FingerprintSettingsChanged: every video would read as changed
    with claim_batch(conn, settings, batch_id, "undo"):  # BatchBusy: nothing touched
        return _undo_claimed(conn, settings, batch_id, mover)


def _undo_claimed(conn: sqlite3.Connection, settings: Settings, batch_id: int, mover: Mover) -> UndoReport:
    batch = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()  # state as of the claim
    if not undoable(conn, batch_id, batch["state"]):
        raise ValueError(f"batch {batch_id} is {batch['state']}, not undoable")
    blockers = undo_blockers(conn, batch_id)
    if blockers:
        raise UndoBlocked(blockers)

    report = UndoReport()
    journal = Journal(conn, journal_path(settings, batch_id), settings)
    ops = conn.execute(
        "SELECT * FROM move_ops WHERE batch_id=? AND state IN ('done','undo_skipped') ORDER BY seq DESC", (batch_id,)
    ).fetchall()
    stopped = False
    parent_of = _sidecar_parents(conn, ops)
    names = FolderNames()  # each folder files go back to is listed once per run, not once per file
    for op in _media_first(ops, parent_of):
        try:
            anchors = anchors_of(conn, settings, op)
            outcome = _undo_op(
                settings, journal, op, mover, _parent_op(conn, batch_id, op, parent_of), anchors, names
            )
        except _Stop as stop:
            report.errors.append((op["id"], stop.reason))
            stopped = True
            break
        except _Ambiguous:
            report.ambiguous.append(op["id"])
            stopped = True
            break
        except _NotNow as later:
            report.errors.append((op["id"], later.reason))
            continue
        if outcome == "undone":
            report.undone += 1
        else:
            report.skipped.append((op["id"], outcome))

    # after the files, renamed folders go back last; not while a file waits for the next undo (its dst is inside
    # the renamed folder, and the next undo looks for it there)
    if not stopped and not report.errors and batch["kind"] == "person_move":
        from pmm.move.dirmove import undo_dir_ops
        try:
            report.dir_skipped += undo_dir_ops(conn, settings, journal_path(settings, batch_id), batch_id, mover,
                                               later=report.errors)
        except _Stop as stop:
            report.errors.append((0, stop.reason))
            stopped = True
    if not stopped:
        _remove_created_dirs(conn, batch_id, report)
    # undone only when everything went back; what could not go back keeps it partially undone (or done, when
    # nothing went back at all), so the batch still offers an undo once the owner has cleared the cause
    remaining = conn.execute(
        "SELECT (SELECT COUNT(*) FROM move_ops WHERE batch_id=? AND state IN ('done','undo_skipped'))"
        " + (SELECT COUNT(*) FROM dir_ops WHERE batch_id=? AND state IN ('done','undo_skipped'))", (batch_id, batch_id)
    ).fetchone()[0]
    if remaining == 0:
        new_state = "undone"
    elif conn.execute("SELECT 1 FROM move_ops WHERE batch_id=? AND state='undone' UNION ALL"
                      " SELECT 1 FROM dir_ops WHERE batch_id=? AND state='undone'", (batch_id, batch_id)).fetchone():
        new_state = "partially_undone"
    else:
        new_state = "done"
    conn.execute("UPDATE batches SET state=? WHERE id=? AND state IN ('done','partially_undone','undone')",
                 (new_state, batch_id))
    conn.commit()
    return report


def _sidecar_parents(conn: sqlite3.Connection, ops: list[sqlite3.Row]) -> dict[int, int]:
    """op id -> file id of the media file, for ops that move a sidecar."""
    parent = {fid: pid for fid, pid in rows_in(
        conn, "SELECT id, parent_id FROM files WHERE kind='sidecar' AND parent_id IS NOT NULL AND id IN ({marks})",
        sorted({op["file_id"] for op in ops}))}
    return {op["id"]: parent[op["file_id"]] for op in ops if op["file_id"] in parent}


def _media_first(ops: list[sqlite3.Row], parent_of: dict[int, int]) -> list[sqlite3.Row]:
    """Keep each sidecar right behind its media op (still in this undo), so it can take the media's name."""
    file_ids = {o["file_id"] for o in ops}
    sidecars: dict[int, list[sqlite3.Row]] = {}  # media file id -> its sidecars' ops, in the given order
    for c in ops:
        if c["id"] in parent_of:
            sidecars.setdefault(parent_of[c["id"]], []).append(c)
    out = []
    for op in ops:
        if parent_of.get(op["id"]) in file_ids:
            continue
        out.append(op)
        out += sidecars.get(op["file_id"], [])
    return out


def _parent_op(
    conn: sqlite3.Connection, batch_id: int, op: sqlite3.Row, parent_of: dict[int, int]
) -> sqlite3.Row | None:
    """The media op of this sidecar (live row), if the media was part of this batch."""
    if op["id"] not in parent_of:
        return None
    return conn.execute(
        "SELECT * FROM move_ops WHERE batch_id=? AND file_id=?", (batch_id, parent_of[op["id"]])
    ).fetchone()


def _remove_created_dirs(conn: sqlite3.Connection, batch_id: int, report: UndoReport) -> None:
    rows = conn.execute("SELECT path, depth FROM created_dirs WHERE batch_id=?", (batch_id,)).fetchall()
    for row in sorted(rows, key=lambda r: (-(r["depth"] or 0), -len(r["path"] or ""))):
        if not row["path"]:
            continue
        try:
            os.rmdir(row["path"])  # only succeeds on an empty folder; anything else stays
        except OSError:
            continue
        report.removed_dirs.append(row["path"])


def _skip(journal: Journal, op_id: int, reason: str) -> str:
    journal.set_state(op_id, "undo_skipped", reason, expect=_TRIED)
    return reason


def _check_dst(op: sqlite3.Row, settings: Settings, anchor: str) -> str | None:
    """None when dst is the file we moved; otherwise the skip reason. Other OSError = stop."""
    try:
        st = os.stat(op["dst"])
    except (FileNotFoundError, NotADirectoryError):
        confirm_missing(op["dst"], anchor)
        return "dst_missing"
    except OSError as e:
        raise _Stop(f"error:{e.errno}") from e
    if not stat.S_ISREG(st.st_mode):
        return "changed"
    try:
        return None if fp_of(op["dst"], op["fp"], settings) == op["fp"] else "changed"
    except FileNotFoundError:
        confirm_missing(op["dst"], anchor)
        return "dst_missing"
    except OSError as e:
        raise _Stop(f"error:{e.errno}") from e


def _moved_back(op: sqlite3.Row, target: str, settings: Settings) -> bool | None:
    """True: file is at target and gone from dst. False: still at dst, nothing at target.
    None: anything else (cannot tell)."""
    try:
        dst_there, target_there = exists(op["dst"]), exists(target)
        if not dst_there and target_there:
            return True if fp_of(target, op["fp"], settings) == op["fp"] else None
    except OSError:
        return None
    return False if dst_there and not target_there else None


def _undo_op(
    settings: Settings, journal: Journal, op: sqlite3.Row, mover: Mover,
    parent: sqlite3.Row | None, anchors: tuple[str, str], names: FolderNames | None = None,
) -> str:
    """Returns 'undone' or the skip reason; raises _Stop / _Ambiguous to stop the whole undo."""
    if names is None:
        names = FolderNames()
    op_id, recorded = op["id"], op["undo_dst"]

    if recorded:  # an earlier undo got as far as choosing a target: the disk says what happened
        try:
            dst_there, rec_there = exists(op["dst"]), exists(recorded)
        except OSError as e:
            raise _Stop(f"error:{e.errno}") from e
        if rec_there:
            try:
                same = fp_of(recorded, op["fp"], settings) == op["fp"]
            except OSError:
                raise _Ambiguous from None  # cannot read it: never guess
            if dst_there:
                if same:
                    raise _Ambiguous  # the file seems to exist twice
                # someone else's file sits at the recorded target: the record is stale
            elif same:
                journal.set_state(op_id, "undone", "recovered", expect=_TRIED)
                return "undone"
            else:
                raise _Ambiguous
        journal.set_undo_dst(op_id, None)  # stale: the file never reached it

    if parent is not None:  # a sidecar never leaves its media behind (mirrors the executor)
        if parent["state"] == "done":
            raise _NotNow("parent_not_back_yet")  # its media goes back on a later undo: so does it
        if parent["state"] != "undone" or not parent["undo_dst"]:
            why = parent["reason"] if parent["state"] == "undo_skipped" and parent["reason"] else parent["state"]
            return _skip(journal, op_id, f"parent_{why}")

    reason = _check_dst(op, settings, anchors[0])
    if reason:
        return _skip(journal, op_id, reason)

    folder = os.path.dirname(op["src"])
    try:
        if not stat.S_ISDIR(os.stat(folder).st_mode):
            return _skip(journal, op_id, "src_dir_missing")
    except (FileNotFoundError, NotADirectoryError):
        confirm_missing(folder, anchors[1])
        from pmm.cleanup import recreate_cleaned

        try:
            back = recreate_cleaned(journal.conn, folder)  # the owner had the cleanup remove it: made again
        except OSError as e:
            raise _Stop(f"error:{e.errno}") from e
        if not back:
            return _skip(journal, op_id, "src_dir_missing")  # never recreated: the user removed it
    except OSError as e:
        raise _Stop(f"error:{e.errno}") from e

    if parent is not None:  # sidecar: follow the media file's restored name, or stay out
        wanted = sidecar_name(op["src"], parent["src"], os.path.basename(parent["undo_dst"]))
    else:
        wanted = os.path.basename(op["src"])
    def ok() -> str:
        journal.set_state(op_id, "undone", expect=_TRIED)
        return "undone"

    def list_failed(e: OSError) -> str:
        raise _Stop(f"error:{e.errno}") from e

    return place(
        op["dst"], folder, wanted, sidecar=parent is not None, names=names, mover=mover,
        skip=lambda reason: _skip(journal, op_id, reason),
        record=lambda target: journal.set_undo_dst(op_id, target),
        ok=ok,
        not_moved=lambda why: journal.set_undo_dst(op_id, None),  # nothing moved: pick again, or skip
        failed=lambda target, code: _after_failure(journal, settings, op, target, code),
        list_failed=list_failed,
    )


def _after_failure(journal: Journal, settings: Settings, op: sqlite3.Row, target: str, code) -> str:
    """The mover failed or raised: whether the rename happened is decided by the disk, not by the code."""
    verdict = _moved_back(op, target, settings)
    if verdict is True:
        journal.set_state(op["id"], "undone", "recovered", expect=_TRIED)
        return "undone"
    if verdict is False:  # nothing moved (held open, access refused): stays done, tried again by the next undo
        journal.set_undo_dst(op["id"], None)
        raise _NotNow(f"error:{code}")
    raise _Ambiguous
