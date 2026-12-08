"""What the retreats set aside, for the owner who deletes it by hand (spec 2026-11-27-retreated): the retreat batches
with a file still in a retreat folder (done, or an undo could not bring it back), a check with os.stat only (is the retreated copy still there, is the kept copy there with its size), and
the retreat folder opened in Explorer. Nothing here moves or deletes a file."""
from __future__ import annotations

import ntpath
import os
import sqlite3

from pmm.config import Settings
from pmm.fs.naming import name_key

KINDS = ("dup_retreat", "framegrab_retreat")
LIST_MAX = 200


def _folder(settings: Settings, dst: str) -> str | None:
    """The retreat folder a retreated path is in: the path up to its 「_重複退避」 (or the frame grab one). Only the
    folders above the file count: a file that happens to have that name is not the folder."""
    names = {name_key(settings.move.retreat_dup_dirname), name_key(settings.move.retreat_framegrab_dirname)}
    parts = ntpath.normpath(dst).split("\\")
    for i in range(len(parts) - 2, -1, -1):
        if name_key(parts[i]) in names:
            return "\\".join(parts[:i + 1])
    return None


def _left_ops(conn: sqlite3.Connection, batch_id: int) -> list[sqlite3.Row]:
    """The batch's files still in a retreat folder by its record: done, or an undo tried and could not bring them back
    (undo_skipped). One the undo found missing (dst_missing) is no longer there, so it is not one of them."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return cur.execute(
        "SELECT o.file_id, o.dst, o.keep_file_id, o.state, f.kind, f.size"
        " FROM move_ops o JOIN files f ON f.id=o.file_id WHERE o.batch_id=?"
        " AND (o.state='done' OR (o.state='undo_skipped' AND COALESCE(o.reason, '')<>'dst_missing'))"
        " ORDER BY o.seq", (batch_id,)).fetchall()


def retreated_batches(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    """The retreat batches that still have a retreated file (not undone, or not brought back by an undo), newest
    first. not_back: the photos and videos an undo could not bring back (the owner wanted them back)."""
    out = []
    for bid, kind, created in conn.execute(
            f"SELECT id, kind, created_at FROM batches WHERE kind IN ({','.join('?' * len(KINDS))})"
            " ORDER BY created_at DESC, id DESC", KINDS).fetchall():
        ops = _left_ops(conn, bid)
        if not ops:
            continue
        media = [o for o in ops if o["kind"] != "sidecar"]
        folders = list(dict.fromkeys(f for f in (_folder(settings, o["dst"]) for o in ops) if f))
        out.append({"id": bid, "kind": kind, "created_at": created, "files": len(media),
                    "not_back": sum(o["state"] == "undo_skipped" for o in media),
                    "bytes": sum(o["size"] or 0 for o in ops), "folders": folders})
    return out


UNREACHABLE = object()  # the place could not be asked (the NAS not answering, no access): neither there nor gone


def _size(path: str) -> int | None | object:
    """The file's size; None when it is not there; UNREACHABLE when that cannot be told."""
    try:
        return os.stat(path).st_size
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return UNREACHABLE


def _answers(retreat_folder: str, seen: dict[str, bool]) -> bool:
    """Whether the folder holding the retreat folder (its retreat base, which the owner does not delete) can be
    listed. A file not found while it can be is gone; when even that folder cannot be seen, the share is not
    answering (on Windows an unreachable share is reported as "not found" too, so the error alone cannot tell)."""
    base = ntpath.dirname(ntpath.normpath(retreat_folder))
    if base not in seen:
        seen[base] = os.path.isdir(base)
    return seen[base]


def check_batch(conn: sqlite3.Connection, settings: Settings, batch_id: int) -> dict | None:
    """Each retreated photo or video of the batch: ok (still there, the kept copy there with its recorded size),
    no_keep (look before deleting), not_back (an undo could not bring it back: the owner wanted it back, and it may
    no longer be the copy that was retreated, so never "ok"), gone (deleted already) or unreachable (could not be
    asked: check again once the NAS answers). None when it is not a retreat batch."""
    row = conn.execute("SELECT kind FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None or row[0] not in KINDS:
        return None
    roots = {r.name: r.path for r in settings.roots}
    out = {"ok": 0, "no_keep": 0, "not_back": 0, "gone": 0, "unreachable": 0, "no_keep_paths": [],
           "not_back_paths": []}
    seen: dict[str, bool] = {}
    for o in _left_ops(conn, batch_id):
        if o["kind"] == "sidecar":
            continue
        here = _size(o["dst"])
        if here is UNREACHABLE:
            out["unreachable"] += 1
            continue
        if here is None:
            folder = _folder(settings, o["dst"]) or ntpath.dirname(o["dst"])
            out["gone" if _answers(folder, seen) else "unreachable"] += 1
            continue
        if o["state"] == "undo_skipped":
            out["not_back"] += 1
            if len(out["not_back_paths"]) < LIST_MAX:
                out["not_back_paths"].append(o["dst"])
            continue
        keep = conn.execute("SELECT root, rel_path, size, present FROM files WHERE id=?",
                            (o["keep_file_id"],)).fetchone() if o["keep_file_id"] else None
        there = None
        if keep is not None and keep[3] and keep[0] in roots:
            there = _size(ntpath.join(roots[keep[0]], keep[1]))
        if there is UNREACHABLE:
            out["unreachable"] += 1
        elif there is None or there != keep[2]:
            out["no_keep"] += 1
            if len(out["no_keep_paths"]) < LIST_MAX:
                out["no_keep_paths"].append(o["dst"])
        else:
            out["ok"] += 1
    return out


def batch_folders(conn: sqlite3.Connection, settings: Settings, batch_id: int) -> list[str] | None:
    """The retreat folders of a retreat batch (from its record, never from the page). None: not a retreat batch."""
    row = conn.execute("SELECT kind FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None or row[0] not in KINDS:
        return None
    return list(dict.fromkeys(f for f in (_folder(settings, o["dst"]) for o in _left_ops(conn, batch_id)) if f))


def open_folder(path: str) -> None:
    """Explorer on this PC (the review app only listens on 127.0.0.1). Folders only: os.startfile would launch a
    file (a .lnk, a .bat)."""
    if not os.path.isdir(path):
        raise NotADirectoryError(f"フォルダではありません: {path}")
    os.startfile(path)
