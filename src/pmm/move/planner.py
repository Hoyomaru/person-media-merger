"""Build a retreat batch (move_ops rows) from decided duplicate groups. Touches no files except
reading sidecars to hash them."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Literal

from pmm.config import Settings
from pmm.fs.fingerprint import full_hash
from pmm.move.journal import now_iso

Kind = Literal["dup_retreat", "framegrab_retreat"]


GROUP_KINDS: dict[str, tuple[str, ...]] = {
    "dup_retreat": ("exact", "visual", "video", "partial"),
    "framegrab_retreat": ("framegrab",),
}
# A retreat member that is the keep of a decided group (never of its own group: one role per group) stays put
# and is left out entirely, not listed as refused: the conflicting decisions would otherwise show forever.
NOT_KEPT = ("NOT EXISTS (SELECT 1 FROM dup_members k JOIN dup_groups kg ON kg.id=k.group_id "
            "WHERE k.file_id=m.file_id AND k.role='keep' AND kg.status='decided')")


# THE rows that hold a file: a live op (running/ambiguous, or planned in an unfinished batch), or a done op that
# has not been undone (a done op's state turns 'undone' on undo). HELD_SQL is the same set as a subquery.
_HELD_FROM = ("FROM move_ops o JOIN batches b ON b.id=o.batch_id "
              "WHERE o.state IN ('running','ambiguous','done') OR (b.state IN ('planned','running') AND o.state='planned')")
HELD_SQL = "SELECT o.file_id " + _HELD_FROM


def held_files(conn: sqlite3.Connection, *, person_moves_hold: bool = True) -> dict[int, str]:
    """THE definition of "this file is already taken by a batch": file_id -> reason.
    'already_planned': a live op. 'already_retreated': a done op that has not been undone.
    person_moves_hold=False (person moves): a done earlier person move does not hold its file, which may move
    again when its person changes; a done 1a retreat still does."""
    held: dict[int, str] = {}
    for fid, state, kind in conn.execute("SELECT o.file_id, o.state, b.kind " + _HELD_FROM):
        if state == "done":
            if person_moves_hold or kind != "person_move":
                held.setdefault(fid, "already_retreated")
        else:
            held[fid] = "already_planned"
    return held


def unmoved_retreats(conn: sqlite3.Connection) -> dict[str, int]:
    """Decided duplicate groups whose files to set aside are not taken by any batch yet (home screen, menu,
    sidebar). Only members that can move count (present, not a keep elsewhere: NOT_KEPT). One query: the
    sidebar asks on every page."""
    r = conn.execute(
        f"""SELECT COUNT(*), COALESCE(SUM(n), 0), COALESCE(SUM(bytes), 0) FROM (
              SELECT m.group_id, COUNT(*) AS n, SUM(COALESCE(f.size, 0)) AS bytes,
                     MAX(m.file_id IN ({HELD_SQL})) AS taken
              FROM dup_groups g JOIN dup_members m ON m.group_id=g.id JOIN files f ON f.id=m.file_id
              WHERE g.status='decided' AND m.role='retreat' AND f.present=1 AND {NOT_KEPT}
              GROUP BY m.group_id) WHERE taken=0""").fetchone()
    return {"groups": r[0], "files": r[1], "bytes": r[2]}


@dataclass(frozen=True)
class PlannedOp:
    file_id: int
    src: str
    dst: str
    fp: str | None
    state: str  # 'planned' | 'skipped'
    reason: str | None
    sidecar_of: int | None = None  # file id of the media file this sidecar travels with
    keep_file_id: int | None = None  # the copy that must still be there when this file moves


def select_groups(conn: sqlite3.Connection, kind: Kind) -> list[int]:
    """Decided groups of the kinds mapped to `kind` that still have a retreat member that is there and not
    held by a batch. A member gone since the scan (deleted, or already moved away) has nothing left to move."""
    kinds = GROUP_KINDS[kind]
    marks = ",".join("?" * len(kinds))
    held = held_files(conn)
    out: list[int] = []
    for r in conn.execute(
        f"""SELECT g.id, m.file_id FROM dup_groups g JOIN dup_members m ON m.group_id=g.id
            JOIN files f ON f.id=m.file_id
            WHERE g.status='decided' AND g.kind IN ({marks}) AND m.role='retreat' AND f.present=1
            AND {NOT_KEPT} ORDER BY g.id""",
        kinds,
    ):
        if r["file_id"] not in held and (not out or out[-1] != r["id"]):
            out.append(r["id"])
    return out


def _usable_keeps(conn: sqlite3.Connection, gid: int, held: dict[int, str], retreating: set[int]) -> list[int]:
    """Ids of the group's keep members that are certain to stay: present, fingerprinted, not held by a
    batch and not themselves a retreat member of anything in this plan. Empty when there is no such copy.

    A group with several keeps mixes different photos (the owner kept one copy of each), so every keep must
    be usable: otherwise the copies of the missing one would retreat with nothing of theirs left."""
    keeps = conn.execute(
        "SELECT f.id, f.present, f.fp FROM dup_members m JOIN files f ON f.id=m.file_id "
        "WHERE m.group_id=? AND m.role='keep' ORDER BY f.id",
        (gid,),
    ).fetchall()
    usable = [k["id"] for k in keeps
              if k["present"] == 1 and k["fp"] and k["id"] not in held and k["id"] not in retreating]
    if len(keeps) > 1 and len(usable) != len(keeps):
        return []
    return usable[:1] if len(keeps) <= 1 else usable


def _phash(conn: sqlite3.Connection, file_id: int) -> int | None:
    r = conn.execute("SELECT phash FROM frames WHERE file_id=? AND idx=0", (file_id,)).fetchone()
    return r["phash"] if r and r["phash"] is not None else None


def _closest_keep(conn: sqlite3.Connection, file_id: int, keeps: list[int]) -> int:
    """The keep that looks most like `file_id` (its own original when a group keeps several different photos):
    the copy that must still be there when it moves. The first keep when there is nothing to compare."""
    if len(keeps) == 1:
        return keeps[0]
    mine = _phash(conn, file_id)
    if mine is None:
        return keeps[0]
    dist = {k: bin((mine ^ h) & (2**64 - 1)).count("1") for k in keeps if (h := _phash(conn, k)) is not None}
    return min(dist, key=lambda k: (dist[k], k)) if dist else keeps[0]


def retreat_folder(settings: Settings, root, dirname: str) -> str:
    """Where a root's files retreat to: the shared [move] retreat_dir (one subfolder per root), or the root's
    own retreat_base."""
    if settings.move.retreat_dir:
        return os.path.join(settings.move.retreat_dir, dirname, root.name)
    return os.path.join(root.retreat_base, dirname)


def compute_plan(conn: sqlite3.Connection, settings: Settings, group_ids: list[int], kind: Kind) -> list[PlannedOp]:
    """The plan itself (which files, destinations, sidecars, plan-time skips). Reads the DB and hashes
    sidecars; writes nothing. Shared by plan_retreat (which stores it) and preview_retreat.

    Always leaves one copy: a group is planned only when it has a usable keep file (keep_unavailable
    otherwise), and a file that is the keep file of another decided group is never retreated (left out,
    see NOT_KEPT).

    Members that are gone since the scan are left out: there is nothing to move, and one already moved by an
    earlier batch is done, not refused."""
    dirname = settings.move.retreat_dup_dirname if kind == "dup_retreat" else settings.move.retreat_framegrab_dirname
    roots = {r.name: r for r in settings.roots}
    held = held_files(conn)
    groups: list[tuple[int, list[sqlite3.Row]]] = []
    retreating: set[int] = set()  # retreat members of this plan that can actually move
    for gid in group_ids:
        members = conn.execute(
            "SELECT f.* FROM dup_groups g JOIN dup_members m ON m.group_id=g.id "
            "JOIN files f ON f.id=m.file_id "
            f"WHERE g.id=? AND g.status='decided' AND m.role='retreat' AND f.present=1 AND {NOT_KEPT} ORDER BY f.id",
            (gid,),
        ).fetchall()
        groups.append((gid, members))
        retreating.update(f["id"] for f in members if f["id"] not in held)
    verdicts = [(gid, members, _usable_keeps(conn, gid, held, retreating)) for gid, members in groups]
    verdicts.sort(key=lambda v: not v[2])  # usable groups first: a file planned there is not also listed as skipped

    out: list[PlannedOp] = []
    seen: set[int] = set()
    for _gid, members, keeps in verdicts:
        for f in members:
            if f["id"] in seen or held.get(f["id"]) == "already_retreated":
                continue
            seen.add(f["id"])
            root = roots.get(f["root"])
            src = os.path.normpath(os.path.join(root.path, f["rel_path"])) if root else f["rel_path"]
            dst = os.path.normpath(os.path.join(retreat_folder(settings, root, dirname), f["rel_path"])) if root else ""

            def skip(reason: str, fp=f["fp"]) -> None:
                out.append(PlannedOp(f["id"], src, dst, fp, "skipped", reason))  # noqa: B023 -- called in this same iteration

            if root is None:
                skip("unknown_root")
            elif f["id"] in held:
                skip(held[f["id"]])
            elif not keeps:
                skip("keep_unavailable")
            elif f["kind"] not in ("image", "video"):
                skip("unsupported_kind")
            elif not f["fp"]:
                skip("no_fingerprint", None)
            else:
                out.append(PlannedOp(f["id"], src, dst, f["fp"], "planned", None, None, _closest_keep(conn, f["id"], keeps)))
                for s in conn.execute(
                    "SELECT * FROM files WHERE parent_id=? AND present=1 AND kind='sidecar' ORDER BY id",
                    (f["id"],),
                ).fetchall():
                    if s["id"] in seen:
                        continue
                    seen.add(s["id"])
                    s_src = os.path.normpath(os.path.join(root.path, s["rel_path"]))
                    s_dst = os.path.join(os.path.dirname(dst), os.path.basename(s["rel_path"]))
                    if s["id"] in held:
                        out.append(PlannedOp(s["id"], s_src, s_dst, s["fp"], "skipped", held[s["id"]], f["id"]))
                        continue
                    try:
                        fp = s["fp"] or full_hash(s_src)
                    except OSError as e:
                        out.append(PlannedOp(s["id"], s_src, s_dst, None, "skipped", f"error:{e.errno}", f["id"]))
                        continue
                    out.append(PlannedOp(s["id"], s_src, s_dst, fp, "planned", None, f["id"]))
    return out


def preview_retreat(conn: sqlite3.Connection, settings: Settings, kind: Kind) -> list[PlannedOp]:
    """What plan_retreat would record for every eligible group of `kind` right now. Writes nothing."""
    return compute_plan(conn, settings, select_groups(conn, kind), kind)


def begin_write(conn: sqlite3.Connection) -> bool:
    """Take the write lock before reading, so two plans/decisions cannot both pass the held check.
    Returns True if this call opened the transaction (the caller then owns commit/rollback)."""
    if conn.in_transaction:
        return False
    conn.execute("BEGIN IMMEDIATE")
    return True


def plan_retreat(conn: sqlite3.Connection, settings: Settings, group_ids: list[int], kind: Kind) -> int:
    owns = begin_write(conn)
    try:
        ops = compute_plan(conn, settings, group_ids, kind)
        cur = conn.execute(
            "INSERT INTO batches(kind, created_at, state) VALUES (?, ?, 'planned')", (kind, now_iso())
        )
        batch_id = cur.lastrowid
        for seq, op in enumerate(ops, start=1):
            conn.execute(
                "INSERT INTO move_ops(batch_id, seq, file_id, src, dst, fp, state, reason, updated_at, keep_file_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (batch_id, seq, op.file_id, op.src, op.dst, op.fp, op.state, op.reason, now_iso(), op.keep_file_id),
            )
    except BaseException:
        if owns:
            conn.rollback()
        raise
    conn.commit()
    return batch_id
