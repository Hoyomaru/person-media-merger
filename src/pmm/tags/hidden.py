"""Tags the owner took away from a person. Remembered by folder, so a fix or a merge (which only moves
person_folders) keeps them."""
from __future__ import annotations

import sqlite3

from pmm.people.source import FolderKey
from pmm.structure.persons import candidates, person_of_folder, resolve


def numbered_folders(conn: sqlite3.Connection) -> dict[int, list[FolderKey]]:
    """Folders of each numbered person that is still there (those of merged persons are under the one kept)."""
    out: dict[int, list[FolderKey]] = {}
    for r in conn.execute("SELECT person_id, root, rel_dir FROM person_folders ORDER BY root, rel_dir"):
        out.setdefault(resolve(conn, r[0]), []).append((r[1], r[2]))
    return out


def unit_folders(conn: sqlite3.Connection, person_id: int | None, key: FolderKey) -> list[FolderKey]:
    """The folders that hold a unit's hidden tags: a numbered person's person_folders, or the folders of the
    candidate whose key is `key`."""
    if person_id is not None:
        return numbered_folders(conn).get(resolve(conn, person_id), [key])
    for c in candidates(conn):
        if c["key"] == key:
            return list(c["folders"])
    return [key]


def hidden_of(conn: sqlite3.Connection, folders: list[FolderKey]) -> set[str]:
    """Tag ids hidden in any of the folders (ids that have left the vocabulary are returned too: callers ignore them)."""
    out: set[str] = set()
    for root, rel in folders:
        out.update(r[0] for r in conn.execute("SELECT tag_id FROM tag_hidden WHERE root=? AND rel_dir=?", (root, rel)))
    return out


def hide(conn: sqlite3.Connection, folders: list[FolderKey], tag_id: str, now: str) -> None:
    """Record it on every folder of the unit (a rename, a move or an undo may drop or change one of them, but
    never all) and take it out of unit_tags of that unit now."""
    conn.executemany("INSERT OR IGNORE INTO tag_hidden(root, rel_dir, tag_id, hidden_at) VALUES (?,?,?,?)",
                     [(r, d, tag_id, now) for r, d in folders])
    pid = next((p for p in (person_of_folder(conn, f) for f in folders) if p is not None), None)
    if pid is not None:
        conn.execute("DELETE FROM unit_tags WHERE person_id=? AND tag_id=?", (pid, tag_id))
    conn.executemany("DELETE FROM unit_tags WHERE person_id IS NULL AND root=? AND rel_dir=? AND tag_id=?",
                     [(r, d, tag_id) for r, d in folders])
    conn.commit()


def unhide(conn: sqlite3.Connection, folders: list[FolderKey], tag_id: str) -> None:
    """The record goes from every folder of the unit; unit_tags gets the tag back at the next pmm tags."""
    conn.executemany("DELETE FROM tag_hidden WHERE root=? AND rel_dir=? AND tag_id=?",
                     [(r, d, tag_id) for r, d in folders])
    conn.commit()
