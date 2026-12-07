"""After a person move (stage 1c), the file's row follows the file: its root and relative path become the new
place, so its analysis and stage 1b decisions stay with it. Called from Journal.set_state, inside the same
transaction that marks the op done or undone, so a resumed run, an undo or `pmm resolve-op` all keep it right.
A person folder inside the new structure is recorded too (placed: the folder on the NAS; person_folders: 1b
treats it as theirs). The genre "undecided" folder and the unknown-person place (stage 4) are never a person's
folder.
"""
from __future__ import annotations

import ntpath
import sqlite3

from pmm.config import Settings

GONE = "\x00gone:"  # appended to the path of a stale row that stood where a moved file now is


def split(settings: Settings, path: str) -> tuple[str, str] | None:
    """Absolute path -> (root name, path relative to it), using the configured roots (longest match)."""
    norm = ntpath.normcase(ntpath.normpath(path))
    best = None
    for r in settings.roots:
        base = ntpath.normcase(ntpath.normpath(r.path)).rstrip("\\") + "\\"
        if norm.startswith(base) and (best is None or len(base) > len(best[1])):
            best = (r.name, base)
    if best is None:
        return None
    return best[0], ntpath.normpath(path)[len(best[1]):]


def under(rel_dir: str) -> tuple[str, str]:
    """A range (low, high) of rel_path values inside the folder rel_dir: rel_path >= low AND rel_path < high
    ("]" sorts right after "\\"), so the (root, rel_path) index answers it."""
    return rel_dir + "\\", rel_dir + "]"


def set_place(conn: sqlite3.Connection, file_id: int, root: str, rel: str) -> None:
    """Point the row at its new place. A different row still recorded there (a file that is no longer on the
    disk: the mover only uses free names) is renamed out of the way and marked gone, never deleted."""
    for (other,) in conn.execute("SELECT id FROM files WHERE root=? AND rel_path=? AND id<>?", (root, rel, file_id)).fetchall():
        conn.execute("UPDATE files SET rel_path=rel_path || ?, present=0 WHERE id=?", (f"{GONE}{other}", other))
    conn.execute("UPDATE files SET root=?, rel_path=? WHERE id=?", (root, rel, file_id))


def _owner(conn: sqlite3.Connection, file_id: int) -> tuple[int | None, int | None]:
    row = conn.execute("SELECT person_id, combo_id FROM person_files WHERE file_id=?", (file_id,)).fetchone()
    if row is None:  # a sidecar travels with its media file
        row = conn.execute("SELECT p.person_id, p.combo_id FROM files f JOIN person_files p ON p.file_id=f.parent_id"
                           " WHERE f.id=?", (file_id,)).fetchone()
    return (row[0], row[1]) if row else (None, None)


def _target_root(settings: Settings) -> str | None:
    if not settings.people.target_dir:
        return None
    hit = split(settings, settings.people.target_dir.rstrip("\\/") + "\\x")
    return hit[0] if hit else None


def on_state(conn: sqlite3.Connection, settings: Settings, op_id: int, state: str) -> None:
    if state not in ("done", "undone"):
        return
    op = conn.execute("SELECT o.*, b.kind FROM move_ops o JOIN batches b ON b.id=o.batch_id WHERE o.id=?",
                      (op_id,)).fetchone()
    if op is None or op["kind"] != "person_move":
        return
    where = op["dst"] if state == "done" else (op["undo_dst"] or op["src"])
    place = split(settings, where)
    if place is None:
        return
    from pmm.lumps.places import in_unknown_place

    old = conn.execute("SELECT root, rel_path FROM files WHERE id=?", (op["file_id"],)).fetchone()
    set_place(conn, op["file_id"], place[0], place[1])
    target = _target_root(settings)
    if state == "done":
        if place[0] != target or in_unknown_place(settings, place[0], place[1]):
            return  # e.g. the genre "undecided" folder, the unknown-person place: nobody's person folder
        person, combo = _owner(conn, op["file_id"])
        folder = ntpath.normpath(ntpath.dirname(op["dst"]))
        if not conn.execute("SELECT 1 FROM placed WHERE path=?", (folder,)).fetchone():
            conn.execute("INSERT INTO placed(person_id, combo_id, path, batch_id) VALUES (?,?,?,?)",
                         (person, combo, folder, op["batch_id"]))
        if person is not None:
            conn.execute("INSERT OR IGNORE INTO person_folders(person_id, root, rel_dir) VALUES (?,?,?)",
                         (person, place[0], ntpath.dirname(place[1])))
    elif old is not None and old[0] == target and not in_unknown_place(settings, old[0], old[1]):
        left_dir = ntpath.dirname(old[1])
        low, high = under(left_dir)
        still = conn.execute("SELECT 1 FROM files WHERE root=? AND rel_path >= ? AND rel_path < ? AND present=1 LIMIT 1",
                             (old[0], low, high)).fetchone()
        if not still:
            src_root = next((r for r in settings.roots if r.name == old[0]), None)
            if src_root is not None:
                conn.execute("DELETE FROM placed WHERE path=?", (ntpath.normpath(ntpath.join(src_root.path, left_dir)),))
            conn.execute("DELETE FROM person_folders WHERE root=? AND rel_dir=?", (old[0], left_dir))
