"""Stage 1c screens: the category tree and assigning people to it, a person's details (memo, merge), and the
files whose main people the tool could not decide. Nothing here touches the NAS; moves go through /moves."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Request
from pydantic import BaseModel

from pmm.people.pre_people import is_new_key
from pmm.structure import tree as T
from pmm.structure.members import choose_main
from pmm.structure.names import person_folder_name, suffix_candidates
from pmm.structure.persons import (assign, assign_keys, candidates, merge, new_person_files, new_person_label, resolve,
                                    set_memo)
from pmm.tags import naming
from pmm.tags.hidden import hidden_of, hide, unhide, unit_folders
from pmm.tags.judge import share_label
from pmm.tags.naming import folder_name, folder_names
from pmm.tags.vocab import load_vocab
from pmm.web.deps import Conn
from pmm.web.common import err as _err, now as _now
from pmm.web.refresh import refresh_now
from pmm.web.nav import nav_counts

router = APIRouter()
PAGE = 60
MAX_LOOK, MAX_SCENE = 6, 4  # tags on a row of the assign screen


def _show(rel_dir: str) -> str:
    return rel_dir.replace("\\", " / ") if rel_dir else "（最上位）"


def _unit_where(person_id: int | None, key: tuple[str, str]) -> tuple[str, tuple]:
    """unit_tags of a numbered person (by person_id) or of a candidate (by its folder)."""
    if person_id is not None:
        return "person_id=?", (person_id,)
    return "person_id IS NULL AND root=? AND rel_dir=?", key


def _look_scene(conn: sqlite3.Connection, person_id: int | None, key: tuple[str, str],
                n_look: int | None = MAX_LOOK, n_scene: int | None = MAX_SCENE) -> tuple[list[dict], list[dict]]:
    where, args = _unit_where(person_id, key)
    look, scene = [], []
    for r in conn.execute(f"SELECT tag_id, name, kind, value FROM unit_tags WHERE {where} ORDER BY value DESC, tag_id", args):
        if r["kind"] == "look":
            look.append({"id": r["tag_id"], "name": r["name"], "value": r["value"], "pct": int(r["value"] * 100 + 0.5)})
        else:
            scene.append({"id": r["tag_id"], "name": r["name"], "value": r["value"], "label": share_label(r["value"])})
    return look[:n_look], scene[:n_scene]


def _key_of(row: dict) -> tuple[str, str]:
    root, _, rel = (row["key"] or "").partition("|")
    return root, rel


def _add_tags(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """The look and scene tags of each row (the second line is drawn only when there are some)."""
    for r in rows:
        r["look"], r["scene"] = _look_scene(conn, r["id"], _key_of(r))


def _tag_sets(conn: sqlite3.Connection) -> dict[tuple, set[str]]:
    """Tag ids of every unit: ("p", person id) or ("c", root, rel_dir)."""
    out: dict[tuple, set[str]] = {}
    for r in conn.execute("SELECT person_id, root, rel_dir, tag_id FROM unit_tags"):
        k = ("p", r[0]) if r[0] is not None else ("c", r[1], r[2])
        out.setdefault(k, set()).add(r[3])
    return out


def _row_unit(row: dict) -> tuple:
    return ("p", row["id"]) if row["id"] is not None else ("c", *_key_of(row))


def _person_rows(conn: sqlite3.Connection, n: int, where: str, args: tuple, singles: bool = False,
                 detail: bool = True) -> list[dict]:
    """The people as list rows. Their folders and file counts come from one read for all of them; with
    detail=False the label, faces and places are left for _detail (only the shown page needs them)."""
    only = "" if singles else "single=0 AND "
    people = conn.execute(f"SELECT * FROM persons WHERE merged_into IS NULL AND {only}{where} ORDER BY number",
                          args).fetchall()
    folders_of: dict[int, list] = {}
    wanted = {p["id"] for p in people}
    for f in conn.execute(
            "SELECT COALESCE(p.merged_into, p.id) AS owner, pf.root, pf.rel_dir, f.id AS fid, f.n_files"
            " FROM person_folders pf JOIN persons p ON p.id=pf.person_id LEFT JOIN people_folders f"
            " ON f.root=pf.root AND f.rel_dir=pf.rel_dir ORDER BY pf.rowid"):
        if f["owner"] in wanted:
            folders_of.setdefault(f["owner"], []).append(f)
    out = []
    for p in people:
        folders = folders_of.get(p["id"], [])
        row = {"id": p["id"], "key": "", "memo": p["memo"], "_p": p, "_folders": folders,
               "files": sum(new_person_files(conn, (f["root"], f["rel_dir"]))
                            if is_new_key((f["root"], f["rel_dir"])) else f["n_files"] or 0 for f in folders)}
        out.append(_detail(conn, n, row) if detail else row)
    return out


def _detail(conn: sqlite3.Connection, n: int, row: dict) -> dict:
    """Fill a person row's label, faces and places (a candidate row has them already)."""
    if "_p" not in row:
        return row
    p, folders = row.pop("_p"), row.pop("_folders")
    ids = [f["fid"] for f in folders if f["fid"] is not None]
    faces = [r[0] for r in conn.execute(
        f"SELECT face_id FROM people_reps WHERE folder_id IN ({','.join('?' * len(ids))}) ORDER BY face_id LIMIT 3",
        ids)] if ids else []
    row.update(label=row.get("label") or folder_name(conn, p, n), faces=faces or _new_faces(conn, folders),
               where=[_where(f["root"], f["rel_dir"]) for f in folders])
    return row


def _candidate_rows(conn: sqlite3.Connection) -> list[dict]:
    return [{"id": None, "key": f"{c['key'][0]}|{c['key'][1]}", "label": "P—", "memo": c["memo"], "files": c["files"],
             "faces": c["faces"], "where": c.get("where") or [f"{k[0]} / {_show(k[1])}" for k in c["folders"]]}
            for c in candidates(conn) if c["files"] > 1 or is_new_key(c["key"])]  # the owner made it: shown


def _where(root: str, rel_dir: str) -> str:
    return new_person_label((root, rel_dir)) if is_new_key((root, rel_dir)) else f"{root} / {_show(rel_dir)}"


def _new_faces(conn: sqlite3.Connection, folders) -> list[int]:
    """A new person from Pre has no 1b representatives: up to 3 faces of the file it was made from."""
    key = next(((f["root"], f["rel_dir"]) for f in folders if is_new_key((f["root"], f["rel_dir"]))), None)
    if key is None:
        return []
    return [r[0] for r in conn.execute("SELECT id FROM faces WHERE file_id=? ORDER BY det_score DESC, id LIMIT 3",
                                       (int(key[1][len("pre:"):]),))]


def _tag_filter(conn: sqlite3.Connection, settings, rows: list[dict], wanted: str, href) -> tuple[list[dict], dict]:
    """Narrow `rows` to the people that have every chosen tag; the data of the filter bar. Unknown tag ids in the
    URL are ignored. `href(ids)` gives the address of this list with those tags chosen."""
    info: dict = {"run": naming.has_tag_run(conn), "error": "", "selected": [], "groups": [], "ids": []}
    if not info["run"]:
        return rows, info
    try:
        vocab = load_vocab(settings.tags.vocab_file)
    except ValueError as e:
        info["error"] = str(e)
        return rows, info
    by_id = {t.id: t for t in vocab.tags}
    ids: list[str] = []
    for t in wanted.split(","):
        if t in by_id and t not in ids:
            ids.append(t)
    sets = _tag_sets(conn)
    if ids:
        rows = [r for r in rows if set(ids) <= sets.get(_row_unit(r), set())]
    count: dict[str, int] = {}
    for r in rows:
        for t in sets.get(_row_unit(r), ()):
            count[t] = count.get(t, 0) + 1
    groups: dict[str, list[dict]] = {}
    for t in vocab.tags:
        if t.id not in ids:
            groups.setdefault(t.group, []).append({"id": t.id, "name": t.name, "n": count.get(t.id, 0),
                                                   "href": href([*ids, t.id])})
    info.update(ids=ids, groups=[{"name": g, "tags": ts} for g, ts in groups.items()],
                selected=[{"id": i, "name": by_id[i].name, "off": href([x for x in ids if x != i])} for i in ids])
    return rows, info


@router.get("/structure")
def structure_page(request: Request, conn: Conn, cat: str = "none", sort: str = "files", start: int = 0, tags: str = ""):
    if cat != "none" and not cat.isdecimal():  # not isdigit(): int("²") fails
        return _err(400, f"分類 {cat!r} は番号で指定してください")
    if cat != "none" and conn.execute("SELECT 1 FROM categories WHERE id=?", (int(cat),)).fetchone() is None:
        return _err(404, f"分類 {cat} はありません")
    cats = T.tree(conn)
    settings = request.app.state.settings
    n = settings.tags.name_tags
    if cat == "none":
        rows = _candidate_rows(conn) + _person_rows(conn, n, "category_id IS NULL", (), detail=False)
        current, title = None, "まだ分類のない人物"
    else:
        current = int(cat)
        rows = _person_rows(conn, n, "category_id=?", (current,), detail=False)
        title = " / ".join(T.path_of(conn, current))
    if sort != "files":  # the label is the sort key: work it out for every row (read together, not one by one)
        names = folder_names(conn, [r["_p"] for r in rows if "_p" in r], n)
        for r in rows:
            if "_p" in r:
                r["label"] = names[r["_p"]["id"]]
    rows.sort(key=(lambda r: -r["files"]) if sort == "files" else (lambda r: (r["id"] is None, r["label"])))

    def href(ids: list[str]) -> str:
        return f"/structure?cat={cat}&sort={sort}" + (f"&tags={','.join(ids)}" if ids else "")

    rows, tag_info = _tag_filter(conn, settings, rows, tags, href)
    total, start = len(rows), max(0, start)
    shown = [_detail(conn, n, r) for r in rows[start:start + PAGE]]  # only the shown page in full
    if tag_info["run"]:
        _add_tags(conn, shown)
    ctx = {"token": request.app.state.token, "section": "structure", "cats": cats, "current": current,
           "title": title, "rows": shown, "total": total, "start": start, "page": PAGE,
           "sort": sort, "cat": cat, "nav": nav_counts(conn), "tag": tag_info,
           "tag_qs": f"&tags={','.join(tag_info['ids'])}" if tag_info["ids"] else "",
           "waiting": conn.execute("SELECT COUNT(*) FROM main_pending").fetchone()[0]}
    return request.app.state.templates.TemplateResponse(request, "structure.html", ctx)


class CategoryBody(BaseModel):
    name: str
    parent_id: int | None = None


class NameBody(BaseModel):
    name: str


class ParentBody(BaseModel):
    parent_id: int | None = None


def _tree_call(conn: sqlite3.Connection, fn, *args):
    try:
        return {"id": fn(conn, *args)}
    except T.TreeError as e:
        return _err(400, str(e))


@router.post("/structure/categories")
def create_category(request: Request, conn: Conn, body: CategoryBody):
    return _tree_call(conn, T.create, body.name, body.parent_id)


@router.post("/structure/categories/{cat_id}/rename")
def rename_category(request: Request, conn: Conn, cat_id: int, body: NameBody):
    return _tree_call(conn, T.rename, cat_id, body.name)


@router.post("/structure/categories/{cat_id}/move")
def move_category(request: Request, conn: Conn, cat_id: int, body: ParentBody):
    return _tree_call(conn, T.move, cat_id, body.parent_id)


@router.post("/structure/categories/{cat_id}/delete")
def delete_category(request: Request, conn: Conn, cat_id: int):
    return _tree_call(conn, T.delete, cat_id)


class AssignBody(BaseModel):
    keys: list[list[str]] = []
    person_ids: list[int] = []
    category_id: int | None


@router.post("/structure/assign")
def assign_people(request: Request, conn: Conn, body: AssignBody):
    rows = {p: conn.execute("SELECT category_id FROM persons WHERE id=?", (resolve(conn, p),)).fetchone()
            for p in body.person_ids}
    if missing := [p for p, r in rows.items() if r is None]:
        return _err(404, f"人物 {', '.join(map(str, missing))} はありません")
    before = {p: r[0] for p, r in rows.items()}
    ids = assign_keys(conn, [(k[0], k[1]) for k in body.keys], body.category_id, _now()) if body.keys else []
    if body.person_ids:
        assign(conn, body.person_ids, body.category_id, _now())
    undo = [{"person_id": p, "category_id": None} for p in ids] + \
           [{"person_id": p, "category_id": c} for p, c in before.items()]
    return {"assigned": ids + [resolve(conn, p) for p in body.person_ids], "undo": undo}


class UnassignItem(BaseModel):
    person_id: int
    category_id: int | None


class UnassignBody(BaseModel):
    items: list[UnassignItem]


@router.post("/structure/unassign")
def unassign(request: Request, conn: Conn, body: UnassignBody):
    """Z after an assignment: put each person back in the category it was in (None: no category)."""
    for it in body.items:
        assign(conn, [it.person_id], it.category_id, _now())
    return {"restored": len(body.items)}


@router.get("/structure/person/{person_id}")
def person_page(request: Request, conn: Conn, person_id: int):
    pid = resolve(conn, person_id)
    p = conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone()
    if p is None:
        return _err(404, "その人物はいません")
    n = request.app.state.settings.tags.name_tags
    row = _person_rows(conn, n, "id=?", (pid,), singles=True)  # one-file people open from the search too
    counts = dict(conn.execute("SELECT reason, COUNT(*) FROM person_files WHERE person_id=? GROUP BY reason", (pid,)).fetchall())
    samples = [r[0] for r in conn.execute("SELECT file_id FROM person_files WHERE person_id=? ORDER BY file_id LIMIT 12", (pid,))]
    ctx = {"token": request.app.state.token, "section": "structure", "p": dict(p),
           "row": row[0] if row else None, "name": folder_name(conn, p, n), "tags": _person_tags(conn, request, p, n),
           "suffixes": suffix_candidates(p["memo"]), "counts": counts, "samples": samples,
           "category": " / ".join(T.path_of(conn, p["category_id"])) if p["category_id"] else "（分類なし）",
           "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "structure_person.html", ctx)


def _person_tags(conn: sqlite3.Connection, request: Request, p: sqlite3.Row, n: int) -> dict:
    """Everything the tag part of a person's page shows."""
    run = naming.has_tag_run(conn)
    look, scene = _look_scene(conn, p["id"], ("", ""), None, None)
    decided = naming.name_tags_of(conn, p["id"], n)
    live = naming.live_name_tags(conn, p["id"], n)
    differs = [t["id"] for t in decided] != [t["id"] for t in live]
    try:
        names = {t.id: t.name for t in load_vocab(request.app.state.settings.tags.vocab_file).tags}
    except ValueError:
        names = {}
    hidden = sorted(hidden_of(conn, unit_folders(conn, p["id"], ("", ""))))
    return {"run": run, "look": look, "scene": scene, "name_tags": decided, "differs": differs and run,
            "live_name": person_folder_name(p["number"], p["memo"], [t["name"] for t in live]),
            "hidden": [{"id": h, "name": names.get(h, h)} for h in hidden], "single": bool(p["single"])}


class MemoBody(BaseModel):
    memo: str


@router.post("/structure/person/{person_id}/memo")
def edit_memo(request: Request, conn: Conn, person_id: int, body: MemoBody):
    try:
        set_memo(conn, resolve(conn, person_id), body.memo)
        return {"ok": True}
    except T.TreeError as e:
        return _err(400, str(e))


class HideBody(BaseModel):
    person_id: int | None = None
    key: str | None = None  # "root|rel_dir" of a person without a number
    tag_id: str


def _unit_of(conn: sqlite3.Connection, body: HideBody):
    """(folders of the unit, None) or (None, the error answer)."""
    if not body.tag_id:
        return None, _err(400, "タグを指定してください")
    if (body.person_id is None) == (body.key is None):
        return None, _err(400, "人物か、番号のない人物のフォルダのどちらか1つを指定してください")
    if body.person_id is not None:
        pid = resolve(conn, body.person_id)
        if conn.execute("SELECT 1 FROM persons WHERE id=?", (pid,)).fetchone() is None:
            return None, _err(404, "その人物はいません")
        return unit_folders(conn, pid, ("", "")), None
    root, bar, rel = body.key.partition("|")
    if not bar or not root:
        return None, _err(400, "フォルダの指定が正しくありません")
    return unit_folders(conn, None, (root, rel)), None


@router.post("/structure/tags/hide")
def hide_tag(request: Request, conn: Conn, body: HideBody):
    """The owner takes a tag off a unit: it is remembered by folder and does not come back at the next pmm tags."""
    folders, err = _unit_of(conn, body)
    if err is not None:
        return err
    hide(conn, folders, body.tag_id, _now())
    return {"ok": True}


@router.post("/structure/tags/unhide")
def unhide_tag(request: Request, conn: Conn, body: HideBody):
    folders, err = _unit_of(conn, body)
    if err is not None:
        return err
    unhide(conn, folders, body.tag_id)
    return {"ok": True}


class NameTagsBody(BaseModel):
    action: str
    tag_id: str | None = None


def _need_run(conn: sqlite3.Connection):
    if not naming.has_tag_run(conn):
        return _err(400, "タグをまだ計算していません。pmm tags を実行してください")
    return None


@router.post("/structure/person/{person_id}/name-tags")
def person_name_tags(request: Request, conn: Conn, person_id: int, body: NameTagsBody):
    """"align": the name tags become the live tags; "drop": one tag leaves them. Both decide the name tags."""
    pid = resolve(conn, person_id)
    p = conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone()
    if p is None:
        return _err(404, "その人物はいません")
    if body.action not in ("align", "drop"):
        return _err(400, "action は align か drop です")
    if p["single"]:
        return _err(400, "1件だけの人物には名前のタグを付けません")
    n = request.app.state.settings.tags.name_tags
    if body.action == "align":
        if (err := _need_run(conn)) is not None:
            return err
        naming.align(conn, [pid], n)
    else:
        if not body.tag_id:
            return _err(400, "外すタグを指定してください")
        naming.drop(conn, pid, body.tag_id, n)
    conn.commit()
    return {"ok": True}


class AlignBody(BaseModel):
    person_ids: list[int]


@router.post("/structure/name-tags/align")
def align_name_tags(request: Request, conn: Conn, body: AlignBody):
    """The selected people of the assign screen: name tags become the live tags. A person without a number (or a
    one-file one) is not a target: nothing is written and the reason is returned."""
    if not body.person_ids:
        return _err(400, "人物を選んでください")
    if (err := _need_run(conn)) is not None:
        return err
    ids = []
    for i in body.person_ids:
        pid = resolve(conn, i)
        p = conn.execute("SELECT single FROM persons WHERE id=?", (pid,)).fetchone()
        if p is None:
            return _err(400, "番号のない人物には名前のタグを付けられません（先に分類へ入れて番号を付けてください）")
        if p["single"]:
            return _err(400, "1件だけの人物には名前のタグを付けません")
        if pid not in ids:
            ids.append(pid)
    naming.align(conn, ids, request.app.state.settings.tags.name_tags)
    conn.commit()
    return {"aligned": len(ids)}


class MergeBody(BaseModel):
    a: int
    b: int


@router.post("/structure/merge")
def merge_people(request: Request, conn: Conn, body: MergeBody):
    from pmm.web.lumps_fresh import fixed_people_folders, refresh_folders

    touched = fixed_people_folders(conn, [body.a, body.b])
    kept = merge(conn, body.a, body.b)
    refresh_folders(conn, request.app.state.settings, touched | fixed_people_folders(conn, [kept]))
    return {"kept": kept}


@router.get("/structure/main")
def main_page(request: Request, conn: Conn):
    row = conn.execute("SELECT * FROM main_pending ORDER BY file_id LIMIT 1").fetchone()
    total = conn.execute("SELECT COUNT(*) FROM main_pending").fetchone()[0]
    item = None
    if row is not None:
        ratios = json.loads(row["ratios"] or "{}")
        suggested = {int(x) for x in row["suggested"].split(",") if x}
        people = []
        for x in row["persons"].split(","):
            pid = int(x)
            p = conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone()
            people.append({"id": pid, "label": folder_name(conn, p, request.app.state.settings.tags.name_tags)
                           if p else str(pid),
                           "ratio": ratios.get(x), "suggested": pid in suggested})
        item = {"file_id": row["file_id"], "people": people}
    ctx = {"token": request.app.state.token, "section": "structure-main", "item": item, "total": total,
           "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "structure_main.html", ctx)


class MainBody(BaseModel):
    file_id: int
    person_ids: list[int]


@router.post("/structure/main")
def choose(request: Request, conn: Conn, body: MainBody):
    if not body.person_ids:
        return _err(400, "主な人物を1人以上選んでください")
    choose_main(conn, body.file_id, body.person_ids, _now())
    conn.execute("DELETE FROM main_pending WHERE file_id=?", (body.file_id,))
    conn.commit()
    from pmm.web.lumps_fresh import affected, refresh_folders

    refresh_folders(conn, request.app.state.settings, affected(conn, {"kind": "file", "file_id": body.file_id}))
    return {"ok": True}


@router.post("/structure/refresh")
def refresh_files(request: Request, conn: Conn):
    """Work out each person's files again (after decisions or a new pmm people)."""
    return refresh_now(conn, request.app.state.settings)
