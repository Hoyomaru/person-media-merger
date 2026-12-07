"""The unknown-person place (spec 2026-11-21-lumps-design 5.5): <[people] target_dir>\\<[people] unknown_dir>.

It is inside the new structure's root, yet nobody's person folder: 1b does not read it, it is no person candidate,
a move into it records no placed / person_folders row, and its files are worked out like Pre files (the owner's
answers follow them; with none they stay in the unknown-person place).
"""
from __future__ import annotations

import ntpath
import sqlite3

from pmm.config import Settings


def unknown_place(settings: Settings) -> tuple[str, str] | None:
    """(root name, path relative to that root) of the unknown-person place, or None when [people] target_dir is
    not inside a configured root or unknown_dir is empty."""
    from pmm.move.relocate import split

    ps = settings.people
    if not ps.target_dir or not ps.unknown_dir:
        return None
    hit = split(settings, ntpath.join(ps.target_dir.replace("/", "\\").rstrip("\\"),
                                      ps.unknown_dir.replace("/", "\\").strip("\\"), "x"))
    if hit is None:
        return None
    return hit[0], ntpath.dirname(hit[1])


def _norm(rel: str) -> str:
    return ntpath.normcase(rel.replace("/", "\\").strip("\\"))


def in_unknown_place(settings: Settings, root: str, rel_path: str, place: tuple[str, str] | None = None) -> bool:
    """Whether root\\rel_path (a file or a folder, either separator) is the unknown-person place or inside it.
    `place`: unknown_place(settings), when the caller has it already."""
    place = place if place is not None else unknown_place(settings)
    if place is None or root != place[0]:
        return False
    rel, base = _norm(rel_path), _norm(place[1])
    return rel == base or rel.startswith(base + "\\")


def unknown_place_ids(conn: sqlite3.Connection, settings: Settings) -> set[int]:
    """Ids of every file row (present or not) recorded inside the unknown-person place."""
    place = unknown_place(settings)
    if place is None:
        return set()
    out = set()
    for head in {place[1], place[1].replace("\\", "/")}:
        for sep in ("\\", "/"):
            out |= {r[0] for r in conn.execute(
                "SELECT id FROM files WHERE root=? AND rel_path >= ? AND rel_path < ?",
                (place[0], head + sep, head + chr(ord(sep) + 1)))}
    if any(c.isascii() and c.isalpha() for c in place[1]):
        # a Latin name may stand on the NAS in another case (Windows names ignore case), as in_unknown_place
        # reads it; the default Japanese name needs no extra read
        like = place[1].replace("!", "!!").replace("%", "!%").replace("_", "!_").replace("\\", "_").replace("/", "_")
        out |= {fid for fid, rel in conn.execute(
            "SELECT id, rel_path FROM files WHERE root=? AND rel_path LIKE ? ESCAPE '!'", (place[0], like + "_%"))
            if in_unknown_place(settings, place[0], rel, place)}
    return out
