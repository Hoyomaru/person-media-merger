"""The owner's answers about Pre files (spec 2026-11-21-lumps-design 5.1): "file F is (or is not) the same person
as anchor file A". Kept by file id and fingerprint, never by a candidate's or a lump's number, so rebuilding the
candidates or the lumps never loses them."""
from __future__ import annotations

import sqlite3

from pmm.db import rows_in

COLS = ("file_id", "anchor_file_id", "file_fp", "verdict", "decided_at")


def link_heads(conn: sqlite3.Connection, present: set[int], connectors: bool = False,
               pairs: list[tuple[int, int]] | None = None) -> dict[int, int]:
    """Members of a Pre person -> its head. A file is a member only through a "same" answer of its own (an
    anchor the owner unchecked is not one, even though answers about other files point at it); anchors only
    connect. The head is the smallest present member that is also an anchor, else the smallest present member.
    `connectors`: also map every other file of the answers' graph (an anchor that is no member) to the head of
    its person, to read "different" answers against it. A "different" never splits anything. Connected
    components of the answers' graph (scipy), so it stays fast with tens of thousands of answers. `pairs`: the
    (file, anchor) of the "same" answers when the caller has them already (whole components only)."""
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    if pairs is None:
        pairs = conn.execute("SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='same'").fetchall()
    pairs = np.array(pairs, np.int64).reshape(-1, 2)
    if not len(pairs) or not present:
        return {}
    ids, inv = np.unique(pairs, return_inverse=True)
    inv = inv.reshape(-1, 2)
    n = len(ids)
    graph = coo_matrix((np.ones(len(inv), np.int8), (inv[:, 0], inv[:, 1])), shape=(n, n))
    _, comp = connected_components(graph, directed=False)
    member = np.isin(ids, pairs[:, 0]) & np.isin(ids, np.fromiter(present, np.int64, len(present)))
    is_anchor = np.isin(ids, pairs[:, 1])
    big = np.iinfo(np.int64).max
    best_anchor = np.full(comp.max() + 1, big, np.int64)
    np.minimum.at(best_anchor, comp[member & is_anchor], ids[member & is_anchor])
    best_file = np.full(comp.max() + 1, big, np.int64)
    np.minimum.at(best_file, comp[member], ids[member])
    head = np.where(best_anchor < big, best_anchor, best_file)
    keep = (head[comp] < big) & (member | connectors)
    return {int(f): int(head[c]) for f, c in zip(ids[keep].tolist(), comp[keep].tolist(), strict=True)}


def _row(r) -> dict:
    return {k: r[i] for i, k in enumerate(COLS)}


def _get(conn: sqlite3.Connection, file_id: int, anchor: int) -> dict | None:
    r = conn.execute(f"SELECT {', '.join(COLS)} FROM pre_links WHERE file_id=? AND anchor_file_id=?",
                     (file_id, anchor)).fetchone()
    return _row(r) if r else None


def _fps(conn: sqlite3.Connection, file_ids: list[int]) -> dict[int, str | None]:
    return {r[0]: r[1] for r in rows_in(conn, "SELECT id, fp FROM files WHERE id IN ({marks})", file_ids)}


def record_pre(conn: sqlite3.Connection, file_ids_same: list[int], file_ids_different: list[int], anchor: int,
               now: str, folder: tuple[str, str] | None = None) -> dict:
    """Write the answers about `anchor` (an answer for the same file and anchor is replaced), in one transaction.
    `folder`: (root, rel_dir) whose faceless check for `anchor` this answers (written with them). Returns
    {"rows": written, "replaced": the rows they replaced, "check": the folder check or None}, for undo."""
    if set(file_ids_same) & set(file_ids_different):
        raise ValueError("a file is both the same and different")
    fps = _fps(conn, [*file_ids_same, *file_ids_different])
    rows, replaced = [], []
    try:
        for verdict, ids in (("same", file_ids_same), ("different", file_ids_different)):
            for fid in ids:
                old = _get(conn, fid, anchor)
                if old is not None:
                    replaced.append(old)
                row = {"file_id": fid, "anchor_file_id": anchor, "file_fp": fps.get(fid), "verdict": verdict,
                       "decided_at": now}
                conn.execute(f"INSERT OR REPLACE INTO pre_links({', '.join(COLS)}) VALUES (?,?,?,?,?)",
                             tuple(row[k] for k in COLS))
                rows.append(row)
        check = None
        if folder is not None:
            check = {"root": folder[0], "rel_dir": folder[1], "anchor_file_id": anchor, "decided_at": now}
            conn.execute("INSERT OR REPLACE INTO pre_folder_checks(root, rel_dir, anchor_file_id, decided_at)"
                         " VALUES (?,?,?,?)", (folder[0], folder[1], anchor, now))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"rows": rows, "replaced": replaced, "check": check}


def undo_pre(conn: sqlite3.Connection, rows: list[dict], replaced: list[dict], check: dict | None = None) -> list[int]:
    """Take back answers written by record_pre and put back the ones they replaced. A row changed since (another
    answer for the same file and anchor) is left as it is: its file id is returned, and its earlier row is not
    put back. `check`: a folder check (pre_folder_checks row) written with them, taken back too unless it was
    answered again since."""
    skipped: list[int] = []
    kept: set[tuple[int, int]] = set()
    try:
        if check:
            conn.execute("DELETE FROM pre_folder_checks WHERE root=? AND rel_dir=? AND anchor_file_id=? AND decided_at=?",
                         (str(check["root"]), str(check["rel_dir"]), int(check["anchor_file_id"]),
                          str(check["decided_at"])))
        for row in rows:
            key = (int(row["file_id"]), int(row["anchor_file_id"]))
            now = _get(conn, *key)
            if now is not None and (now["verdict"], now["decided_at"]) != (row["verdict"], row["decided_at"]):
                skipped.append(key[0])
                kept.add(key)
                continue
            conn.execute("DELETE FROM pre_links WHERE file_id=? AND anchor_file_id=?", key)
        for row in replaced:
            key = (int(row["file_id"]), int(row["anchor_file_id"]))
            if key in kept or row["verdict"] not in ("same", "different"):
                continue
            conn.execute(f"INSERT OR REPLACE INTO pre_links({', '.join(COLS)}) VALUES (?,?,?,?,?)",
                         (key[0], key[1], row.get("file_fp"), row["verdict"], str(row["decided_at"])))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return skipped
