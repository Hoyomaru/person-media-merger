"""The category tree of the new structure. Lives in the database only; folders appear on the NAS when people
are moved into them."""
from __future__ import annotations

import sqlite3

from pmm.fs.naming import name_key
from pmm.structure.names import name_problem


class TreeError(ValueError):
    """str() is shown to the owner."""


def _check_name(conn: sqlite3.Connection, name: str, parent_id: int | None, self_id: int | None = None) -> None:
    why = name_problem(name)
    if why:
        raise TreeError(why)
    for cid, other in conn.execute("SELECT id, name FROM categories WHERE parent_id IS ?", (parent_id,)):
        if cid != self_id and name_key(other) == name_key(name):
            raise TreeError(f"同じ場所に「{other}」があります（大文字・小文字や字形の違いは同じ名前とみなします）")


def create(conn: sqlite3.Connection, name: str, parent_id: int | None) -> int:
    _check_name(conn, name, parent_id)
    cid = conn.execute("INSERT INTO categories(parent_id, name) VALUES (?, ?)", (parent_id, name)).lastrowid
    conn.commit()
    return cid


def rename(conn: sqlite3.Connection, cat_id: int, name: str) -> None:
    parent = conn.execute("SELECT parent_id FROM categories WHERE id=?", (cat_id,)).fetchone()
    if parent is None:
        raise TreeError("その分類はもうありません")
    _check_name(conn, name, parent[0], cat_id)
    conn.execute("UPDATE categories SET name=? WHERE id=?", (name, cat_id))
    conn.commit()


def subtree(conn: sqlite3.Connection, cat_id: int) -> list[int]:
    out, todo = [], [cat_id]
    while todo:
        c = todo.pop()
        out.append(c)
        todo += [r[0] for r in conn.execute("SELECT id FROM categories WHERE parent_id=?", (c,))]
    return out


def move(conn: sqlite3.Connection, cat_id: int, parent_id: int | None) -> None:
    row = conn.execute("SELECT name FROM categories WHERE id=?", (cat_id,)).fetchone()
    if row is None:
        raise TreeError("その分類はもうありません")
    if parent_id is not None and parent_id in subtree(conn, cat_id):
        raise TreeError("分類を、自分やその下の分類の中へは移せません")
    _check_name(conn, row[0], parent_id, cat_id)
    conn.execute("UPDATE categories SET parent_id=? WHERE id=?", (parent_id, cat_id))
    conn.commit()


def delete(conn: sqlite3.Connection, cat_id: int) -> None:
    if conn.execute("SELECT 1 FROM categories WHERE parent_id=?", (cat_id,)).fetchone():
        raise TreeError("下に分類があるので消せません")
    if conn.execute("SELECT 1 FROM persons WHERE category_id=? AND merged_into IS NULL", (cat_id,)).fetchone():
        raise TreeError("人物が入っているので消せません")
    if conn.execute("SELECT 1 FROM combos WHERE category_id=?", (cat_id,)).fetchone():
        raise TreeError("組み合わせが入っているので消せません")
    conn.execute("DELETE FROM categories WHERE id=?", (cat_id,))
    conn.commit()


def path_of(conn: sqlite3.Connection, cat_id: int) -> list[str]:
    out = []
    c = cat_id
    while c is not None:
        row = conn.execute("SELECT name, parent_id FROM categories WHERE id=?", (c,)).fetchone()
        if row is None:
            break
        out.append(row[0])
        c = row[1]
    return out[::-1]


def tree(conn: sqlite3.Connection) -> list[dict]:
    """Every category, parents before children (siblings by sort, then name): id, name, parent_id, depth,
    persons (directly in it) and persons_total (in it and below)."""
    rows = conn.execute("SELECT id, parent_id, name, sort FROM categories").fetchall()
    direct = dict(conn.execute(
        "SELECT category_id, COUNT(*) FROM persons WHERE category_id IS NOT NULL AND merged_into IS NULL"
        " GROUP BY category_id").fetchall())
    kids: dict[int | None, list] = {}
    for r in rows:
        kids.setdefault(r[1], []).append(r)
    out: list[dict] = []

    def walk(parent, depth) -> int:
        total_here = 0
        for r in sorted(kids.get(parent, []), key=lambda r: (r[3], name_key(r[2]))):
            item = {"id": r[0], "name": r[2], "parent_id": r[1], "depth": depth, "persons": direct.get(r[0], 0)}
            out.append(item)
            item["persons_total"] = item["persons"] + walk(r[0], depth + 1)
            total_here += item["persons_total"]
        return total_here

    walk(None, 0)
    return out
