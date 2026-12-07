"""Disk-state helpers shared by the executor and undo: fingerprint check and definitive existence."""
from __future__ import annotations

import ntpath
import os
import sqlite3

from pmm.config import Settings
from pmm.fs.fingerprint import full_hash, video_fp


def fp_of(path: str, expected: str | None, settings: Settings) -> str:
    """Fingerprint of `path` in the same format as `expected` (b2: full hash, else video fp)."""
    if expected and expected.startswith("b2:"):
        return full_hash(path)
    a = settings.analysis
    return video_fp(path, os.stat(path).st_size, a.video_fp_points, a.video_fp_chunk_bytes)


def exists(path: str) -> bool:
    """True/False only when the OS answers definitively; anything else raises OSError."""
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def sidecar_name(sidecar_src: str, parent_src: str, parent_final: str) -> str:
    """Parent's final stem + whatever followed the parent's original stem (usually the extension). The stems are
    compared without case, as Windows names are: "img_1.JPG.xmp" keeps ".JPG.xmp" beside "IMG_1.JPG"."""
    sname = os.path.basename(sidecar_src)
    pstem = os.path.splitext(os.path.basename(parent_src))[0]
    same = sname[:len(pstem)].casefold() == pstem.casefold()  # the slice first: casefold may change a length
    suffix = sname[len(pstem):] if same else ""
    if not suffix.startswith(".") or len(suffix) < 2:
        suffix = os.path.splitext(sname)[1]
    return os.path.splitext(parent_final)[0] + suffix


class Stop(Exception):
    """Environment trouble (e.g. share unreachable): stop the run, leave the op as it was."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def require_reachable(path: str) -> None:
    try:
        os.stat(path)
    except OSError as e:
        raise Stop(f"error:{e.errno}") from e


def confirm_missing(path: str, anchor: str) -> None:
    """`path` raised FileNotFoundError. That only means 'missing' if something above it answers:
    walk up to the nearest existing ancestor; if we reach the fixed anchor (the root's folder),
    the anchor itself must answer, otherwise the share is probably gone and we stop."""
    anchor_n = _norm(anchor)
    p = path
    while True:
        parent = os.path.dirname(p)
        if parent == p or _norm(parent) == anchor_n:
            break
        p = parent
        try:
            os.stat(p)
            return  # an ancestor below the anchor answers: the thing really is gone
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            raise Stop(f"error:{e.errno}") from e
    require_reachable(anchor)


def anchors_of(conn: sqlite3.Connection, settings: Settings, op: sqlite3.Row) -> tuple[str, str]:
    """(retreat anchor, original anchor) of the file's root; stop if the root is no longer configured."""
    f = conn.execute("SELECT root FROM files WHERE id=?", (op["file_id"],)).fetchone()
    name = f["root"] if f else None
    root = next((r for r in settings.roots if r.name == name), None)
    if root is None:
        raise Stop(f"root_not_configured:{name}")
    shared = settings.move.retreat_dir
    # the folder the op was planned into: a batch planned before retreat_dir was set keeps its own anchor
    inside_shared = shared and ntpath.normcase(ntpath.normpath(op["dst"] or "")).startswith(
        ntpath.normcase(ntpath.normpath(shared)).rstrip("\\") + "\\")
    return (shared if inside_shared else root.retreat_base), root.path


def present(path: str, anchor: str) -> bool:
    """True/False only when the disk answers definitively. 'Missing' is confirmed against `anchor`;
    any other trouble (or an anchor that does not answer) raises Stop."""
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        confirm_missing(path, anchor)
        return False
    except OSError as e:
        raise Stop(f"error:{e.errno}") from e


def judge_running(op: sqlite3.Row, settings: Settings, anchors: tuple[str, str]) -> str:
    """What an interrupted op really is: 'planned' (nothing moved) | 'done' | 'ambiguous'
    (the disk answers but contradicts itself). Raises Stop when the disk does not answer."""
    retreat_anchor, src_anchor = anchors
    src_there = present(op["src"], src_anchor)
    dst = op["dst"]
    dst_there = bool(dst) and present(dst, retreat_anchor)
    if src_there and not dst_there:
        return "planned"
    if not src_there and dst_there:
        try:
            return "done" if fp_of(dst, op["fp"], settings) == op["fp"] else "ambiguous"
        except FileNotFoundError:
            confirm_missing(dst, retreat_anchor)
            return "ambiguous"
        except OSError as e:
            raise Stop(f"error:{e.errno}") from e
    return "ambiguous"
