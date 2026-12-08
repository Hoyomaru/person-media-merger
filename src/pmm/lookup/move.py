"""The one-click move of the lookup window (spec 2026-11-23-lookup-move 5.2, 5.3): the photos and videos of the
opened Pre folder (or of the selection) go flat into the person's folder, through the journaled, undoable moves
(batches, move_ops, execute_batch, undo_batch). A file whose name is taken there gets the next free 「名前 (2)」 name;
one with the same content as the file of that name is a decided exact duplicate and is set aside like any other
(a dup_retreat batch). The folders the move emptied are removed by the cleanup (cleaned_dirs), and come back on undo.
"""
from __future__ import annotations

import ntpath
import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from pmm.cleanup import CleanupBusy, clean
from pmm.config import Settings
from pmm.fs.fingerprint import full_hash
from pmm.fs.naming import name_key, pick_free_name
from pmm.fs.winmove import move_no_replace
from pmm.move.claim import BatchBusy, batch_is_busy
from pmm.move.executor import OneBackup, execute_batch
from pmm.move.journal import now_iso
from pmm.move.person_plan import PlanBlocked, held_for_person
from pmm.move.planner import PlannedOp, plan_retreat
from pmm.move.relocate import split
from pmm.move.snapshot import SnapshotRequired
from pmm.move.undo import UndoBlocked, undo_batch, undo_blockers, undoable
from pmm.move.verify import sidecar_name


@dataclass
class MovePlan:
    ops: list[PlannedOp] = field(default_factory=list)  # planned: into the person folder (sidecars: sidecar_of)
    dups: list[tuple[int, int]] = field(default_factory=list)  # (file kept, Pre file set aside)
    skipped: dict[str, int] = field(default_factory=dict)  # reason -> how many


def _abs(settings: Settings, root: str, rel: str) -> str | None:
    r = next((x for x in settings.roots if x.name == root), None)
    return ntpath.normpath(ntpath.join(r.path, rel)) if r else None


class _Content:
    """Size and full hash of files, from the database when known, else read once from the disk."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.cache: dict[str, tuple[int, str] | None] = {}

    def of(self, path: str, row: sqlite3.Row | None) -> tuple[int, str] | None:
        key = name_key(path)
        if key not in self.cache:
            try:
                size = row["size"] if row is not None and row["size"] is not None else os.stat(path).st_size
                digest = row["full_hash"] if row is not None and row["full_hash"] else full_hash(path)
                self.cache[key] = (size, digest)
            except OSError:
                self.cache[key] = None  # unreadable: never called the same
        return self.cache[key]

    def size(self, path: str, row: sqlite3.Row | None) -> int | None:
        if row is not None and row["size"] is not None:
            return row["size"]
        try:
            return os.stat(path).st_size
        except OSError:
            return None

    def same(self, a: str, a_row, b: str, b_row) -> bool:
        sa, sb = self.size(a, a_row), self.size(b, b_row)
        if sa is None or sa != sb:
            return False
        ca, cb = self.of(a, a_row), self.of(b, b_row)
        return ca is not None and ca == cb


def _rows(conn: sqlite3.Connection, sql: str, args=()) -> list[sqlite3.Row]:
    """Rows by column name on any connection (the caller's row factory is left as it is)."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur.execute(sql, args).fetchall()


def plan_lookup_move(conn: sqlite3.Connection, settings: Settings, file_ids: list[int], dest_dir: str) -> MovePlan:
    """What one click moves: each photo or video of `file_ids` (with its sidecars) to dest_dir\\<its name>. Writes
    nothing; reads the names in dest_dir, and the content of files whose name is taken."""
    plan = MovePlan()
    held = held_for_person(conn)
    content = _Content(conn)
    try:
        on_disk = os.listdir(dest_dir)
    except FileNotFoundError:
        on_disk = []
    dest_place = split(settings, ntpath.join(dest_dir, "x"))
    # name -> (path, row or None, file id that stays there or None): what holds that name in the folder
    taken: dict[str, tuple[str, sqlite3.Row | None, int | None]] = {}
    for name in on_disk:
        path = ntpath.join(dest_dir, name)
        row = None
        if dest_place is not None:
            rel = ntpath.normpath(ntpath.join(ntpath.dirname(dest_place[1]), name))
            row = next(iter(_rows(conn, "SELECT * FROM files WHERE root=? AND rel_path=? AND present=1",
                                  (dest_place[0], rel))), None)
        taken[name_key(name)] = (path, row, row["id"] if row is not None and row["fp"] else None)
    used = list(on_disk)
    pre = {r.name for r in settings.roots if r.kind == "unsorted"}

    def skip(reason: str) -> None:
        plan.skipped[reason] = plan.skipped.get(reason, 0) + 1

    rows = [r for f in dict.fromkeys(file_ids) for r in _rows(conn, "SELECT * FROM files WHERE id=?", (f,))]
    for f in sorted(rows, key=lambda r: (r["root"], name_key(r["rel_path"]))):
        src = _abs(settings, f["root"], f["rel_path"])
        if src is None:
            skip("unknown_root")
            continue
        if not f["present"]:
            skip("not_present")
            continue
        if f["root"] not in pre:  # moved out of Pre since the window read its index (e.g. by the review app)
            skip("not_in_pre")
            continue
        if f["id"] in held:
            skip(held[f["id"]])
            continue
        if f["kind"] not in ("image", "video"):
            skip("unsupported_kind")
            continue
        if not f["fp"]:
            skip("no_fingerprint")
            continue
        name = ntpath.basename(src)
        there = taken.get(name_key(name))
        if there is not None and there[2] is not None and content.same(src, f, there[0], there[1]):
            plan.dups.append((there[2], f["id"]))
            continue
        picked = pick_free_name(name, used)
        if picked is None:
            skip("name_too_long")
            continue
        used.append(picked)
        if there is None:
            taken[name_key(name)] = (src, f, f["id"])  # a later file of this name in the click is compared to it
        dst = ntpath.join(dest_dir, picked)
        plan.ops.append(PlannedOp(f["id"], src, dst, f["fp"], "planned", None))
        for s in _rows(conn, "SELECT * FROM files WHERE parent_id=? AND present=1 AND kind='sidecar' ORDER BY id",
                       (f["id"],)):
            s_src = _abs(settings, s["root"], s["rel_path"]) or ""
            s_dst = ntpath.join(dest_dir, sidecar_name(s_src, src, picked))
            if s["id"] in held:
                plan.ops.append(PlannedOp(s["id"], s_src, s_dst, s["fp"], "skipped", held[s["id"]], f["id"]))
                continue
            try:
                fp = s["fp"] or full_hash(s_src)
            except OSError as e:
                plan.ops.append(PlannedOp(s["id"], s_src, s_dst, None, "skipped", f"error:{e.errno}", f["id"]))
                continue
            plan.ops.append(PlannedOp(s["id"], s_src, s_dst, fp, "planned", None, f["id"]))
    return plan


@dataclass
class MoveResult:
    batch_ids: list[int]  # in the order run: the duplicates set aside first, then the move into the person folder
    moved: int  # photos and videos now in the person folder (sidecars not counted)
    dups: int  # duplicates set aside
    skipped: dict[str, int]
    removed: list[str]  # folders removed
    folders_left: list[str]  # opened folders still there (something is left in them)
    stopped: bool  # a batch did not finish (the review app's move history continues or undoes it)


NOTHING = "動かすものがありません（すべて対象から外れています）"


def _busy(conn: sqlite3.Connection, settings: Settings) -> int | None:
    for (bid,) in _rows(conn, "SELECT id FROM batches WHERE runner IS NOT NULL"):
        if batch_is_busy(conn, settings, bid):
            return bid
    return None


def _store_dups(conn: sqlite3.Connection, dups: list[tuple[int, int]]) -> list[int]:
    gids = []
    for keep, out in dups:
        gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'decided')").lastrowid
        conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?, ?, 'keep', 'lookup_move')",
                     (gid, keep))
        conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?, ?, 'retreat', 'lookup_move')",
                     (gid, out))
        gids.append(gid)
    return gids


def _store_move(conn: sqlite3.Connection, ops: list[PlannedOp]) -> int:
    bid = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, 'planned')",
                       (now_iso(),)).lastrowid
    conn.executemany(
        "INSERT INTO move_ops(batch_id, seq, file_id, src, dst, fp, state, reason, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        [(bid, seq, o.file_id, o.src, o.dst, o.fp, o.state, o.reason, now_iso()) for seq, o in enumerate(ops, 1)])
    conn.commit()
    return bid


def _tally(conn: sqlite3.Connection, bid: int, skipped: dict[str, int]) -> tuple[int, bool]:
    """(photos and videos done, whether the batch stopped) of a batch run; its skips (not sidecars) added up."""
    done = 0
    stopped = _rows(conn, "SELECT state FROM batches WHERE id=?", (bid,))[0]["state"] != "done"
    for r in _rows(conn, "SELECT o.state, o.reason, f.kind FROM move_ops o JOIN files f ON f.id=o.file_id"
                         " WHERE o.batch_id=?", (bid,)):
        if r["kind"] == "sidecar":
            continue
        if r["state"] == "done":
            done += 1
        elif r["state"] == "skipped":
            skipped[r["reason"]] = skipped.get(r["reason"], 0) + 1
    return done, stopped


def _execute(conn, settings, bid: int, snapshot, mover, backup: OneBackup) -> bool:
    """Run one batch of the click; False when its own snapshot check or claim refused it (nothing of it ran)."""
    try:
        execute_batch(conn, settings, bid, snapshot, mover, backup)
    except (SnapshotRequired, BatchBusy):
        return False
    return True


def run_lookup_move(conn: sqlite3.Connection, settings: Settings, file_ids: list[int], dest_dir: str,
                    folders: list[str], snapshot, mover=move_no_replace,
                    now: Callable[[], str] = now_iso, backup: OneBackup | None = None) -> MoveResult:
    """One click: check the snapshot and that no move is running (else SnapshotRequired / BatchBusy, nothing
    written), plan, set the duplicates aside (their own dup_retreat batch), move the rest into dest_dir (a
    person_move batch), then remove what the move emptied in `folders` (and below). PlanBlocked when nothing
    would move. FingerprintSettingsChanged (nothing written) when the fingerprint settings are not the database's.
    The click's batches share one copy of the database (`backup`: a longer action's own, shared further)."""
    from pmm.fpsettings import check_fp_settings

    check_fp_settings(conn, settings)  # before the duplicates' batch: the click is all or nothing
    status = snapshot.check()
    if not status.ok:
        raise SnapshotRequired(status.message)
    busy = _busy(conn, settings)
    if busy is not None:
        raise BatchBusy(busy)
    plan = plan_lookup_move(conn, settings, file_ids, dest_dir)
    if not plan.dups and not any(o.state == "planned" for o in plan.ops):
        raise PlanBlocked(NOTHING)
    skipped = dict(plan.skipped)
    result = MoveResult([], 0, 0, skipped, [], [], False)
    backup = backup or OneBackup()
    if plan.dups:
        gids = _store_dups(conn, plan.dups)
        conn.commit()
        bid = plan_retreat(conn, settings, gids, "dup_retreat")
        result.batch_ids.append(bid)
        ran = _execute(conn, settings, bid, snapshot, mover, backup)
        result.dups, result.stopped = _tally(conn, bid, skipped)
        if result.stopped or not ran:
            result.stopped = True
            return result
    if any(o.state == "planned" for o in plan.ops):
        bid = _store_move(conn, plan.ops)
        result.batch_ids.append(bid)
        ran = _execute(conn, settings, bid, snapshot, mover, backup)
        result.moved, result.stopped = _tally(conn, bid, skipped)
        if result.stopped or not ran:
            result.stopped = True
            return result
    try:
        out = clean(conn, settings, [(f, True) for f in folders], now(), under=folders)
        result.removed = out["removed"]
    except CleanupBusy:
        pass
    result.folders_left = [f for f in folders if os.path.isdir(f)]
    return result


def undo_lookup_move(conn: sqlite3.Connection, settings: Settings, batch_ids: list[int],
                     mover=move_no_replace) -> int:
    """Undo one click: its batches, the last one first. The folders the cleanup removed come back as the files
    return (undo makes them again from cleaned_dirs); the junk files removed with them do not. Returns how many
    files could not be brought back (skipped, unsure, or the undo stopped).
    All or nothing: every batch is checked first (ValueError, UndoBlocked), so a click is never taken back only
    half way (it used to undo the move, then stop at its duplicates' batch, and say nothing was undone)."""
    for bid in batch_ids:
        row = conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()
        if row is None:
            raise ValueError(f"unknown batch {bid}")
        if not undoable(conn, bid, row["state"]):
            raise ValueError(f"batch {bid} is {row['state']}, not undoable")
        blockers = [b for b in undo_blockers(conn, bid) if b not in batch_ids]  # its own click's go first
        if blockers:
            raise UndoBlocked(blockers)
    left = 0
    for bid in reversed(batch_ids):
        rep = undo_batch(conn, settings, bid, mover)
        left += len(rep.skipped) + len(rep.dir_skipped) + len(rep.ambiguous) + len(rep.errors)
        _drop_click_groups(conn, bid)
    return left


def _drop_click_groups(conn: sqlite3.Connection, bid: int) -> None:
    """The duplicate groups a click made (_store_dups) only to set its copies aside. Once a copy is back, its
    group goes: left 'decided', the next duplicate retreat would set the file aside again although the click was
    taken back. A real duplicate is found again by pmm dups and asked about as usual."""
    gids = [r[0] for r in conn.execute(
        "SELECT DISTINCT m.group_id FROM dup_members m JOIN move_ops o ON o.file_id=m.file_id AND o.batch_id=?"
        " WHERE m.role='retreat' AND m.detail='lookup_move' AND o.state='undone'", (bid,))]
    for gid in gids:
        conn.execute("DELETE FROM dup_members WHERE group_id=?", (gid,))
        conn.execute("DELETE FROM dup_groups WHERE id=?", (gid,))
    conn.commit()
