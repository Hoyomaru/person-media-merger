"""Plan a person_move batch: files of the people in the chosen categories go to
<target_dir>\\<category path>\\<P00153_memo>\\<file name>; one-file people go to <genre root>\\<genre_unsorted>.
A person folder already on the NAS whose wanted name or place changed is renamed as a whole (dir_ops), before the
file moves. Reads the database (and hashes sidecars like the 1a planner); writes only when plan_person_move stores
the batch."""
from __future__ import annotations

import ntpath
import os
import sqlite3

from pmm.config import Settings
from pmm.fs.fingerprint import full_hash
from pmm.fs.naming import name_key
from pmm.move.journal import now_iso
from pmm.move.planner import PlannedOp, begin_write, held_files
from pmm.structure.members import single_people
from pmm.structure.names import combo_folder_name
from pmm.structure.persons import fix, resolve
from pmm.structure.tree import path_of, subtree
from pmm.tags.naming import folder_name, freeze


class PlanBlocked(ValueError):
    """str() is shown to the owner; nothing was written."""


def held_for_person(conn: sqlite3.Connection) -> dict[int, str]:
    """planner.held_files for person moves: an earlier person move does not hold a file."""
    return held_files(conn, person_moves_hold=False)


def _persons_in(conn: sqlite3.Connection, cat_ids: list[int]) -> list[sqlite3.Row]:
    cats = {c for cid in cat_ids for c in subtree(conn, cid)}
    if not cats:
        return []
    marks = ",".join("?" * len(cats))
    return conn.execute(f"SELECT * FROM persons WHERE merged_into IS NULL AND category_id IN ({marks}) ORDER BY number",
                        sorted(cats)).fetchall()


def movable(conn: sqlite3.Connection, settings: Settings, cat_id: int) -> str | None:
    """Why this category cannot be moved now, or None."""
    if not settings.people.target_dir:
        return "設定に [people] target_dir（新しい構成の置き場所）がありません"
    people = _persons_in(conn, [cat_id])
    if not people:
        return "この分類（下の分類を含む）に人物がいません"
    ids = {str(p["id"]) for p in people}
    waiting = sum(1 for (persons,) in conn.execute("SELECT persons FROM main_pending") if ids & set(persons.split(",")))
    if waiting:
        return f"この分類の人物について、主な人物の確認が {waiting} 件残っています"
    return None


def _person_dir(conn: sqlite3.Connection, settings: Settings, p) -> str:
    return os.path.join(settings.people.target_dir, *path_of(conn, p["category_id"]),
                        folder_name(conn, p, settings.tags.name_tags))


def _abs(settings: Settings, root_name: str, rel: str) -> str | None:
    root = next((r for r in settings.roots if r.name == root_name), None)
    return os.path.normpath(os.path.join(root.path, rel)) if root else None


def _file_ops(conn, settings, held, file_id: int, folder: str, carried: dict[str, str]) -> list[PlannedOp]:
    """carried: name_key of each folder renamed by this plan -> name_key of its new path."""
    f = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    src = _abs(settings, f["root"], f["rel_path"]) if f else None
    if f is None or src is None:
        return [PlannedOp(file_id, src or "", "", None, "skipped", "unknown_root")]
    here = ntpath.dirname(src)
    if name_key(here) == name_key(folder) or carried.get(name_key(here)) == name_key(folder):
        return []  # already there, or carried along by its own person's folder rename
    dst = os.path.join(folder, os.path.basename(src))
    if name_key(here) in carried:
        # In another person's folder that this plan renames: the rename runs first and would take it along to that
        # person. Planned from its new place instead, a rename skipped on the NAS would stop the whole batch, so it
        # is shown as left out; "the additions of placed people" moves it to its own person after this move.
        return [PlannedOp(file_id, src, dst, f["fp"], "skipped", "in_renamed_folder")]

    def skip(reason):
        return [PlannedOp(file_id, src, dst, f["fp"], "skipped", reason)]

    if not f["present"]:
        return skip("not_present")
    if file_id in held:
        return skip(held[file_id])
    if f["kind"] not in ("image", "video"):
        return skip("unsupported_kind")
    if not f["fp"]:
        return skip("no_fingerprint")
    out = [PlannedOp(file_id, src, dst, f["fp"], "planned", None)]
    for s in conn.execute("SELECT * FROM files WHERE parent_id=? AND present=1 AND kind='sidecar' ORDER BY id", (file_id,)):
        s_src = _abs(settings, s["root"], s["rel_path"])
        s_dst = os.path.join(folder, os.path.basename(s["rel_path"]))
        if s["id"] in held:
            out.append(PlannedOp(s["id"], s_src, s_dst, s["fp"], "skipped", held[s["id"]], file_id))
            continue
        try:
            fp = s["fp"] or full_hash(s_src)
        except OSError as e:
            out.append(PlannedOp(s["id"], s_src, s_dst, None, "skipped", f"error:{e.errno}", file_id))
            continue
        out.append(PlannedOp(s["id"], s_src, s_dst, fp, "planned", None, file_id))
    return out


def compute_person_plan(conn: sqlite3.Connection, settings: Settings,
                        cat_ids: list[int]) -> tuple[list[PlannedOp], list[tuple[str, str]]]:
    """(file ops, folder renames) for the people of the categories (and below)."""
    for cid in cat_ids:
        why = movable(conn, settings, cid)
        if why:
            raise PlanBlocked(why)
    held = held_for_person(conn)
    people = _persons_in(conn, cat_ids)
    wanted = {p["id"]: _person_dir(conn, settings, p) for p in people}
    renames: list[tuple[str, str]] = []
    carried: dict[str, str] = {}
    for pid, path in conn.execute("SELECT person_id, path FROM placed WHERE person_id IS NOT NULL"):
        if pid in wanted and name_key(path) != name_key(wanted[pid]):
            renames.append((path, wanted[pid]))
            carried[name_key(path)] = name_key(wanted[pid])
    ops: list[PlannedOp] = []
    for p in people:
        for (fid,) in conn.execute("SELECT file_id FROM person_files WHERE person_id=? ORDER BY file_id", (p["id"],)):
            ops += _file_ops(conn, settings, held, fid, wanted[p["id"]], carried)
    numbers = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, number, category_id FROM persons")}
    chosen = {p["id"] for p in people}
    for cid, persons, g in conn.execute("SELECT id, persons, number FROM combos ORDER BY id"):
        ids = sorted({resolve(conn, int(x)) for x in persons.split(",")})  # members merged since count as who they joined
        first = min(ids, key=lambda i: numbers[i][0])
        if first not in chosen:
            continue
        folder = os.path.join(settings.people.target_dir, *path_of(conn, numbers[first][1]),
                              combo_folder_name([numbers[i][0] for i in ids], g))
        for (fid,) in conn.execute("SELECT file_id FROM person_files WHERE combo_id=? ORDER BY file_id", (cid,)):
            ops += _file_ops(conn, settings, held, fid, folder, carried)
    return ops, renames


def _waiting(conn: sqlite3.Connection, pid: int) -> int:
    return sum(1 for (persons,) in conn.execute("SELECT persons FROM main_pending") if str(pid) in persons.split(","))


def _placed_dir(conn: sqlite3.Connection, settings: Settings, p) -> str:
    """The person's folder on the NAS: the placed folder with the wanted name if there is one, else the newest."""
    wanted = _person_dir(conn, settings, p)
    paths = [r[0] for r in conn.execute(
        "SELECT path FROM placed WHERE person_id IN (SELECT id FROM persons WHERE id=? OR merged_into=?)"
        " ORDER BY batch_id DESC", (p["id"], p["id"]))]
    return next((x for x in paths if name_key(x) == name_key(wanted)), paths[0] if paths else wanted)


def compute_additions_plan(conn: sqlite3.Connection, settings: Settings) -> tuple[list[PlannedOp], list[str]]:
    """Spec 1c-3 2.3: for each person already placed in the new structure, its files outside its folder, and the
    files of the combos it is the smallest number of, whatever the category. No folder renames (those are made by
    the category entry). People with main-person checks still waiting are left out; the second value says why."""
    if not settings.people.target_dir:
        raise PlanBlocked("設定に [people] target_dir（新しい構成の置き場所）がありません")

    ids = sorted({resolve(conn, r[0]) for r in conn.execute("SELECT person_id FROM placed WHERE person_id IS NOT NULL")})
    people = [conn.execute("SELECT * FROM persons WHERE id=? AND merged_into IS NULL", (i,)).fetchone() for i in ids]
    people = sorted((p for p in people if p is not None and p["category_id"] is not None), key=lambda p: p["number"])
    if not people:
        raise PlanBlocked("新しい構成に置いてある人物がいません。先に分類ごとに「人物の移動」をしてください")
    held = held_for_person(conn)
    notes: list[str] = []
    chosen: set[int] = set()
    ops: list[PlannedOp] = []
    for p in people:
        waiting = _waiting(conn, p["id"])
        if waiting:
            notes.append(f"{folder_name(conn, p, settings.tags.name_tags)}: 主な人物の確認が {waiting} 件残っています")
            continue
        chosen.add(p["id"])
        folder = _placed_dir(conn, settings, p)
        for (fid,) in conn.execute("SELECT file_id FROM person_files WHERE person_id=? ORDER BY file_id", (p["id"],)):
            ops += _file_ops(conn, settings, held, fid, folder, {})
    numbers = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, number, category_id FROM persons")}
    for cid, persons, g in conn.execute("SELECT id, persons, number FROM combos ORDER BY id").fetchall():
        members = sorted({resolve(conn, int(x)) for x in persons.split(",")})  # merged members count as who they joined
        first = min(members, key=lambda i: numbers[i][0])
        if first not in chosen:
            continue
        placed = conn.execute("SELECT path FROM placed WHERE combo_id=? ORDER BY batch_id DESC", (cid,)).fetchone()
        folder = placed[0] if placed else os.path.join(
            settings.people.target_dir, *path_of(conn, numbers[first][1]),
            combo_folder_name([numbers[i][0] for i in members], g))
        for (fid,) in conn.execute("SELECT file_id FROM person_files WHERE combo_id=? ORDER BY file_id", (cid,)):
            ops += _file_ops(conn, settings, held, fid, folder, {})
    return ops, notes


def _genre_root(settings: Settings):
    return next((r for r in settings.roots if r.kind == "genre"), None)


def compute_single_plan(conn: sqlite3.Connection, settings: Settings) -> list[PlannedOp]:
    """One-file people: their file goes to <genre root>\\<genre_unsorted>, unless it is in a genre folder already."""
    root = _genre_root(settings)
    if root is None:
        raise PlanBlocked("ジャンル別の最上位フォルダが設定にありません")
    genre_names = {r.name for r in settings.roots if r.kind == "genre"}
    held = held_for_person(conn)
    folder = os.path.join(root.path, settings.people.genre_unsorted)
    ops = []
    for c in single_people(conn):
        if c["key"][0] in genre_names:
            continue
        for (fid,) in conn.execute(
                "SELECT m.file_id FROM people_members m JOIN people_folders f ON f.id=m.folder_id"
                " WHERE f.root=? AND f.rel_dir=?", c["key"]):
            ops += _file_ops(conn, settings, held, fid, folder, {})
    return ops


NO_UNKNOWN_PLACE = "設定に [people] target_dir と unknown_dir がありません"


def unknown_dst(settings: Settings, place: tuple[str, str], root: str, rel_path: str) -> str | None:
    """Where a file goes in the unknown-person place (stage 4): a Pre file keeps its Pre path
    (<place>\\<rel_path>, spec 5.5), any other file its root's name in front (<place>\\<root>\\<rel_path>)."""
    base = _abs(settings, place[0], place[1])
    if base is None:
        return None
    pre = {r.name for r in settings.roots if r.kind == "unsorted"}
    rel = rel_path.replace("/", "\\")
    return ntpath.normpath(ntpath.join(base, rel) if root in pre else ntpath.join(base, root, rel))


def compute_unknown_plan(conn: sqlite3.Connection, settings: Settings) -> list[PlannedOp]:
    """Stage 4: the files of the lumps whose destination is the unknown-person place (the owner sent them there)
    and that are not in it yet, each to unknown_dst. Sidecars, held and missing files as for a person move."""
    from pmm.lumps.places import in_unknown_place, unknown_place

    place = unknown_place(settings)
    if place is None:
        raise PlanBlocked(NO_UNKNOWN_PLACE)
    held = held_for_person(conn)
    ops: list[PlannedOp] = []
    taken: set[str] = set()
    for fid, root, rel in conn.execute(
            "SELECT f.file_id, x.root, x.rel_path FROM lump_files f JOIN lumps l ON l.id=f.lump_id"
            " JOIN files x ON x.id=f.file_id WHERE l.dest='unknown' ORDER BY f.file_id").fetchall():
        if in_unknown_place(settings, root, rel, place):
            continue
        dst = unknown_dst(settings, place, root, rel)
        if dst is None:
            ops.append(PlannedOp(fid, "", "", None, "skipped", "unknown_root"))
            continue
        if name_key(dst) in taken:  # e.g. the same Pre path in two Pre roots: the first one goes
            ops.append(PlannedOp(fid, _abs(settings, root, rel) or "", dst, None, "skipped", "dst_taken"))
            continue
        mine = _file_ops(conn, settings, held, fid, ntpath.dirname(dst), {})
        taken |= {name_key(o.dst) for o in mine if o.state == "planned"}
        ops += mine
    return ops


def is_unknown_batch(conn: sqlite3.Connection, settings: Settings, batch_id: int) -> bool:
    """A person_move batch whose every file op goes into the unknown-person place."""
    from pmm.lumps.places import unknown_place

    place = unknown_place(settings)
    base = _abs(settings, place[0], place[1]) if place else None
    if base is None:
        return False
    head = base.rstrip("\\") + "\\"  # the plan writes every dst from this same text
    n, outside = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(substr(dst, 1, ?) <> ?), 0) FROM move_ops WHERE batch_id=? AND dst<>''",
        (len(head), head, batch_id)).fetchone()
    return n > 0 and outside == 0


def plan_person_move(conn: sqlite3.Connection, settings: Settings, cat_ids: list[int] | None,
                     single: bool = False, additions: bool = False, unknown: bool = False) -> int:
    owns = begin_write(conn)
    try:
        if unknown:
            ops, renames = compute_unknown_plan(conn, settings), []
        elif additions:
            ops, renames = compute_additions_plan(conn, settings)[0], []
        elif single:
            singles = [c["key"] for c in single_people(conn) if c["key"][0] not in {r.name for r in settings.roots if r.kind == "genre"}]
            ops, renames = compute_single_plan(conn, settings), []
            for key in singles:
                pid = fix(conn, key, now_iso(), single=True, commit=False)
                # the file keeps its person after it has left the folder (spec 1c-3 2.4)
                conn.executemany("INSERT OR REPLACE INTO person_files(file_id, person_id, combo_id, reason)"
                                 " VALUES (?, ?, NULL, 'single')", [(r[0], pid) for r in conn.execute(
                                     "SELECT m.file_id FROM people_members m JOIN people_folders f ON f.id=m.folder_id"
                                     " WHERE f.root=? AND f.rel_dir=?", key).fetchall()])
        else:
            # the first category plan decides the name tags (spec 1c-2 6.2); a blocked plan rolls this back
            freeze(conn, [p["id"] for p in _persons_in(conn, cat_ids or [])], settings.tags.name_tags)
            ops, renames = compute_person_plan(conn, settings, cat_ids or [])
        if not any(o.state == "planned" for o in ops) and not renames:
            raise PlanBlocked("動かすものがありません（すべて移動先にあるか、対象から外れています）")
        bid = conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, 'planned')",
                           (now_iso(),)).lastrowid
        for seq, (src, dst) in enumerate(renames, start=1):
            conn.execute("INSERT INTO dir_ops(batch_id, seq, src, dst, state, updated_at) VALUES (?,?,?,?, 'planned', ?)",
                         (bid, seq, src, dst, now_iso()))
        for seq, op in enumerate(ops, start=1):
            conn.execute(
                "INSERT INTO move_ops(batch_id, seq, file_id, src, dst, fp, state, reason, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (bid, seq, op.file_id, op.src, op.dst, op.fp, op.state, op.reason, now_iso()),
            )
    except BaseException:
        if owns:
            conn.rollback()
        raise
    conn.commit()
    return bid
