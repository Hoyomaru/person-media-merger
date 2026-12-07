"""Duplicate review: lanes, one group at a time or in bulk, decisions (roles only; nothing is moved here), thumbnails."""
from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from pmm.analysis.thumbs import thumb_path
from pmm.db import rows_in
from pmm.move.planner import begin_write, held_files
from pmm.web.deps import Conn
from pmm.web.common import err as _err
from pmm.web.paging import LIST_PAGE, PAGE_SIZES, next_in_lap, page_size
from pmm.web.fmt import human_size
from pmm.web.group_view import load_group
from pmm.web.lanes import LANE_LABELS, LANES, PLACES, group_places, open_groups
from pmm.web.nav import nav_counts

router = APIRouter()


class DecideBody(BaseModel):
    keep: int | list[int] | None = None  # a list when the group mixes different photos: one copy of each stays
    retreat: list[int] = Field(default_factory=list)
    dismiss: bool = False


NEXT_LANE = {"sure": "normal", "normal": "attention", "attention": "sure"}
FRAME_MAX = 380  # px: the copy with the most pixels; the others are drawn smaller by their pixel ratio
FRAME_MIN = 160


def _frame_widths(members: list[dict]) -> dict[int, int]:
    px = {m["file_id"]: max(1, (m.get("width") or 0) * (m.get("height") or 0)) for m in members}
    top = max(px.values(), default=1)
    return {fid: max(FRAME_MIN, round(FRAME_MAX * math.sqrt(p / top))) for fid, p in px.items()}


def _shape(m: dict) -> dict:
    """Width / height of a copy, for sizing its picture to the frame's height (4:3 when unknown)."""
    w, h = m.get("width") or 0, m.get("height") or 0
    return {"w": w, "h": h, "ratio": round(w / h, 4) if w and h else 1.3333}


def _res(m: dict) -> str:
    return f"{m['width']} × {m['height']}" if m.get("width") and m.get("height") else "-"


def _placed(conn, lane: str, place: str) -> tuple[list[int], dict]:
    """The lane's open groups, only those of the chosen place ("" all), and the filter's counts for the page."""
    ids = open_groups(conn)[lane]
    places = group_places(conn, ids)
    counts = {k: sum(1 for v in places.values() if v == k) for k in PLACES}
    if place:
        ids = [i for i in ids if places[i] == place]
    return ids, {"place": place, "places": [(k, PLACES[k], counts[k]) for k in PLACES], "place_all": len(places)}


def _review_page(request: Request, conn: sqlite3.Connection, lane: str, group: int | None, after: int | None, lap: int | None = None,
                 place: str = ""):
    ids, pctx = _placed(conn, lane, place)
    lap_done = False
    if group is not None:
        gid = group
    elif not ids:
        gid = None
    elif after is not None:
        gid = next_in_lap(ids, after, lap)
        lap_done = gid is None
    else:
        gid = ids[0]
    g = load_group(conn, request.app.state.settings, gid) if gid is not None else None
    if gid is not None and g is None:
        return _err(404, f"グループ {gid} がない")
    ctx = {
        "token": request.app.state.token, "section": "review", "lane": lane, "lane_label": LANE_LABELS[lane],
        "next_lane": NEXT_LANE[lane], "next_label": LANE_LABELS[NEXT_LANE[lane]], "g": g,
        "total": len(ids), "nav": nav_counts(conn), "lap_done": lap_done, "lap": lap, **view_ctx(lane, "single"),
        **pctx,
    }
    if g is not None:
        pos = ids.index(gid) + 1 if gid in ids else None
        start = max(0, (pos or 1) - 6)
        strip_ids = ids[start:start + 16]
        firsts = dict(conn.execute(
            f"SELECT group_id, MIN(file_id) FROM dup_members WHERE group_id IN ({','.join('?' * len(strip_ids))}) "
            "GROUP BY group_id", strip_ids)) if strip_ids else {}
        ctx["strip"] = [{"id": i, "pos": start + n + 1, "thumb": firsts.get(i)} for n, i in enumerate(strip_ids)]
        video = g["kind"] in ("video", "partial")
        ctx.update({
            "pos": pos, "unit": "本" if video else "枚", "video": video, "n": len(g["members"]),
            "keep_idx": next((i + 1 for i, m in enumerate(g["members"]) if m["role"] == "keep"), 0),
            "widths": _frame_widths(g["members"]), "res": {m["file_id"]: _res(m) for m in g["members"]},
            "shapes": {m["file_id"]: _shape(m) for m in g["members"]},
            "sizes": {m["file_id"]: human_size(m["size"]) for m in g["members"]},
            # attention with two copies (by the group's own lane): a large side-by-side view, seen at 100% before Enter
            "pair_view": g["lane"] == "attention" and len(g["members"]) == 2,
        })
    resp = request.app.state.templates.TemplateResponse(request, "review.html", ctx)
    resp.set_cookie("pmm_lane", lane, samesite="strict", path="/")
    return resp


def page_ids(ids: list[int], after: int | None, lap: int | None, start: int | None, size: int | None = None) -> list[int]:
    """One page of the list view: up to `size` open groups, oldest first, by the same lap rule as one at a time.
    start: begin at this group (or the next newer one; past the end, from the top). after: begin after it.
    Stops when the lap comes round to where this pass began. Empty when the lap is over."""
    size = size or LIST_PAGE
    if not ids:
        return []
    if start is not None:
        first = next((i for i in ids if i >= start), ids[0])
    elif after is not None:
        first = next_in_lap(ids, after, lap)
    else:
        first = ids[0]
    if first is None:
        return []
    lap = first if lap is None else lap
    page = [first]
    while len(page) < size:
        n = next_in_lap(ids, page[-1], lap)
        if n is None or n in page:
            break
        page.append(n)
    return page


def _row_title(kind: str, n: int) -> str:
    if kind == "partial":
        return f"一部が同じ動画が{n}本"
    if kind == "framegrab":
        return "動画から切り抜いた画像のようです"
    if kind == "video":
        return f"同じ動画が{n}本"
    return f"{n}枚のうち1枚を残す"


LIST_SHOWN = 8  # copies shown at first in a long group; the rest open with one click


def _list_row(g: dict, pos: int) -> dict:
    """One group of the list view: a header line and one line per copy, with the values that differ marked."""
    video = g["kind"] in ("video", "partial")
    unit = "本" if video else ("つ" if g["kind"] == "framegrab" else "枚")
    state = "missing" if g["missing"] else ("suggested" if g["suggested_keep"] else "none")
    members = []
    for i, m in enumerate(g["members"]):
        fg = bool(g["fg"]) and m["file_id"] == g["fg"]["video_id"]
        members.append({
            "file_id": m["file_id"], "role": m["role"], "num": i + 1, "present": m["present"],
            "thumb": f"/thumbs/framegrab/{g['fg']['match_id']}" if fg else f"/thumbs/{m['file_id']}",
            "cells": video and not fg, "res": _res(m), "size": human_size(m["size"]), "root": m["root"],
            "folder": m["folder"], "name": m["name"], "width": m.get("width"), "height": m.get("height"),
            "duration": m["duration"] if (video or fg) else None, "codec": m.get("codec") or "", "detail": m["detail"],
        })
    differs = {k: len({x[k] for x in members}) > 1 for k in ("res", "size", "duration", "codec")}
    return {
        "id": g["id"], "pos": pos, "kind": g["kind"], "title": _row_title(g["kind"], len(members)), "unit": unit,
        "summary": g["cmp"]["summary"], "where": g["cmp"]["where"], "reason": (g["reason"] or "").split("。")[0], "state": state,
        "missing": g["missing"], "video": video, "members": members, "differs": differs, "shown": LIST_SHOWN,
    }


def _list_page(request: Request, conn: sqlite3.Connection, lane: str, after: int | None, lap: int | None, start: int | None, size: int,
               place: str = ""):
    ids, pctx = _placed(conn, lane, place)
    page = page_ids(ids, after, lap, start, size)
    base = {
        "token": request.app.state.token, "section": "review", "lane": lane, "lane_label": LANE_LABELS[lane],
        "next_lane": NEXT_LANE[lane], "next_label": LANE_LABELS[NEXT_LANE[lane]], "total": len(ids),
        "nav": nav_counts(conn), **view_ctx(lane, "list"), **pctx,
    }
    if not page:  # nothing open, or the lap is over: the same end screens as one at a time
        resp = request.app.state.templates.TemplateResponse(
            request, "review.html", {**base, "g": None, "lap_done": bool(ids), "lap": lap})
    else:
        index = {gid: n + 1 for n, gid in enumerate(ids)}
        rows = [_list_row(load_group(conn, request.app.state.settings, gid), index[gid]) for gid in page]
        first, last = rows[0]["pos"], rows[-1]["pos"]
        contiguous = last - first + 1 == len(rows)
        resp = request.app.state.templates.TemplateResponse(request, "list.html", {
            **base, "rows": rows, "lap": lap or page[0], "first_pos": first, "last_pos": last,
            "contiguous": contiguous, "after_page": len(ids) - last if contiguous else None,
            "size": size, "sizes": PAGE_SIZES,
        })
    resp.set_cookie("pmm_lane", lane, samesite="strict", path="/")
    return resp


BULK_ROWS_PER_SECTION = 200


def _bulk_page(request: Request, conn: sqlite3.Connection):
    """The certain lane: identical copies grouped by where the kept copy lives, confirmed together."""
    ids = open_groups(conn)["sure"]
    sections: dict[str, list] = {}
    members: dict[int, list] = {}  # one read for every group of the page, not one per group
    for r in rows_in(conn, "SELECT m.group_id, m.file_id, m.role, f.root, f.rel_path FROM dup_members m"
                           " JOIN files f ON f.id=m.file_id WHERE m.group_id IN ({marks}) ORDER BY m.group_id, m.file_id",
                     ids):
        members.setdefault(r["group_id"], []).append(r)
    for gid in ids:
        rows = members.get(gid, [])
        keep = next(r for r in rows if r["role"] == "keep")
        kfolder, _, kname = keep["rel_path"].replace("\\", "/").rpartition("/")
        retreats = []
        for r in rows:
            if r["role"] != "retreat":
                continue
            folder, _, name = r["rel_path"].replace("\\", "/").rpartition("/")
            same_place = r["root"] == keep["root"] and folder == kfolder
            # bold only the part that differs from the kept copy: the place, or else the name
            retreats.append({"root": r["root"], "folder": folder, "name": name, "name_differs": same_place})
        sections.setdefault(keep["root"], []).append({
            "id": gid, "thumb": keep["file_id"], "n": len(rows),
            "keep": {"root": keep["root"], "folder": kfolder, "name": kname}, "retreats": retreats,
        })
    ctx = {
        "token": request.app.state.token, "section": "review", "lane": "sure", "total": len(ids),
        "sections": sorted(sections.items(), key=lambda kv: -len(kv[1])), "rows_per_section": BULK_ROWS_PER_SECTION,
        "nav": nav_counts(conn), **view_ctx("sure", "bulk"),
    }
    resp = request.app.state.templates.TemplateResponse(request, "bulk.html", ctx)
    resp.set_cookie("pmm_lane", "sure", samesite="strict", path="/")
    return resp


KIND_LANE = {"exact": "sure", "visual": "normal", "video": "normal", "partial": "attention", "framegrab": "attention"}


VIEWS = {"sure": ("single", "list", "bulk"), "normal": ("single", "list"), "attention": ("single", "list")}
DEFAULT_VIEW = {"sure": "bulk", "normal": "single", "attention": "single"}
VIEW_LABELS = {"single": "1件ずつ", "list": "一覧", "bulk": "まとめて"}


def resolve_view(lane: str, view: str | None, cookie: str | None, group: int | None) -> str:
    """Which form a lane is shown in: a named group always opens on its own; else the asked view, else the
    one this browser chose last for the lane (a cookie), else the default."""
    if group is not None:
        return "single"
    for v in (view, cookie):
        if v in VIEWS[lane]:
            return v
    return DEFAULT_VIEW[lane]


def view_ctx(lane: str, current: str) -> dict:
    return {"view": current, "views": [(v, VIEW_LABELS[v]) for v in VIEWS[lane]]}


@router.get("/dups")
def dups_page(request: Request, conn: Conn, lane: str | None = None, group: int | None = None, after: int | None = None,
              kind: str | None = None, lap: int | None = None, view: str | None = None,
              from_: int | None = Query(None, alias="from"), size: int | None = None, place: str | None = None):
    if lane is None:  # the old per-kind listing: send old links and bookmarks to the matching lane
        if kind is not None and kind not in KIND_LANE:
            return _err(400, f"unknown kind {kind!r}")
        return RedirectResponse(f"/dups?lane={KIND_LANE.get(kind, 'normal')}", status_code=303)
    if lane not in LANES:
        return _err(400, f"unknown lane {lane!r}")
    if view is not None and view not in VIEWS[lane]:
        return _err(400, f"「{LANE_LABELS[lane]}」では {view!r} の表示は選べません")
    shown = resolve_view(lane, view, request.cookies.get(f"pmm_view_{lane}"), group)
    # 同じフォルダ / 別のフォルダ (2026-12-01): asked, else this browser's last choice for the lane; "all" clears it
    if place is not None and place not in (*PLACES, "all"):
        return _err(400, f"place は {'・'.join(PLACES)}・all のどれかです")
    chosen = (place if place is not None else request.cookies.get(f"pmm_place_{lane}", "")) or ""
    chosen = "" if chosen == "all" or chosen not in PLACES else chosen
    if shown == "bulk":
        resp = _bulk_page(request, conn)
    elif shown == "list":
        if size is not None and size not in PAGE_SIZES:
            return _err(400, f"1ページの件数は {"・".join(map(str, PAGE_SIZES))} から選んでください")
        resp = _list_page(request, conn, lane, after, lap, from_, page_size(size, request.cookies.get(f"pmm_page_{lane}")),
                          chosen)
        if size is not None and resp.status_code == 200:
            resp.set_cookie(f"pmm_page_{lane}", str(size), samesite="strict", path="/", max_age=365 * 24 * 3600)
    else:
        resp = _review_page(request, conn, lane, group, after, lap, chosen)
    if place is not None and resp.status_code == 200:
        resp.set_cookie(f"pmm_place_{lane}", chosen, samesite="strict", path="/", max_age=365 * 24 * 3600)
    if view is not None and resp.status_code == 200:
        resp.set_cookie(f"pmm_view_{lane}", view, samesite="strict", path="/", max_age=365 * 24 * 3600)
    return resp


class BulkBody(BaseModel):
    kind: str
    limit: int = Field(gt=0)
    exclude: list[int] = Field(default_factory=list)  # groups the owner unticked
    exclude_roots: list[str] = Field(default_factory=list)  # whole sections (by the keep's root) unticked


BULK_KINDS = ("exact",)  # identical bytes: any copy is the same file, so the tool's keep can be taken as is


def _bulk_targets(conn: sqlite3.Connection, exclude: set[int], exclude_roots: set[str]) -> dict:
    """The open exact groups bulk confirm would decide, oldest first. Shared by the summary and the confirm,
    so the numbers shown are the numbers decided. Groups without a clean suggestion, or with a file already
    taken by a move batch, are skipped; excluded ones are left open."""
    held = held_files(conn)
    shown = set(open_groups(conn)["sure"])  # the rows the bulk page lists; flagged exact copies are in attention
    members: dict[int, list] = {}
    for r in conn.execute(
        "SELECT g.id, m.file_id, m.role, f.root, f.size FROM dup_groups g JOIN dup_members m ON m.group_id=g.id "
        "JOIN files f ON f.id=m.file_id WHERE g.kind='exact' AND g.status='open' ORDER BY g.id, m.file_id"
    ):
        members.setdefault(r[0], []).append(r[1:])
    targets, skipped, excluded = [], 0, 0
    for gid, ms in members.items():
        roles = [role for _, role, _, _ in ms]
        if roles.count("keep") != 1 or roles.count("retreat") != len(roles) - 1 or any(f in held for f, *_ in ms):
            skipped += 1
            continue
        if gid not in shown:
            continue
        keep_root = next(root for _, role, root, _ in ms if role == "keep")
        if gid in exclude or keep_root in exclude_roots:
            excluded += 1
            continue
        keep_id = next(f for f, role, _, _ in ms if role == "keep")
        targets.append((gid, [(f, size) for f, role, _, size in ms if role == "retreat"], keep_id))
    return {"targets": targets, "skipped": skipped, "excluded": excluded, "open": len(members)}


def _id_list(raw: str) -> list[int] | None:
    try:
        return [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        return None


@router.get("/dups/bulk-summary")
def bulk_summary(request: Request, conn: Conn, exclude: str = "", exclude_roots: str = ""):
    ids = _id_list(exclude)
    if ids is None:
        return _err(400, "exclude はグループ番号をカンマで区切ったものにしてください")
    t = _bulk_targets(conn, set(ids), {r for r in exclude_roots.split(",") if r})
    return {
        "groups": len(t["targets"]),
        "files": sum(len(r) for _, r, _ in t["targets"]),
        "bytes": sum(size or 0 for _, r, _ in t["targets"] for _, size in r),
        "excluded": t["excluded"],
    }


@router.post("/dups/bulk-accept")
def bulk_accept(request: Request, conn: Conn, body: BulkBody):
    """Decide up to `limit` open groups (oldest first) exactly as the tool suggested: one keep, the rest
    retreat. Groups without such a suggestion, or with a file already taken by a move batch, are skipped;
    groups and sections the owner unticked stay open."""
    if body.kind not in BULK_KINDS:
        return _err(400, "まとめて確定できるのは「完全に同じ」だけです")
    begin_write(conn)  # the held check and the writes under one lock, as in decide()
    t = _bulk_targets(conn, set(body.exclude), set(body.exclude_roots))
    chosen = t["targets"][: body.limit]
    decided = [gid for gid, _, _ in chosen]
    with conn:
        conn.executemany("UPDATE dup_groups SET status='decided' WHERE id=?", [(g,) for g in decided])
    return {
        "decided": len(decided), "skipped": t["skipped"], "left": t["open"] - len(decided),
        # the roles as they were, so the page can undo the whole confirm with reopen
        "groups": [{"id": gid, "keep": keep, "retreat": [f for f, _ in r]} for gid, r, keep in chosen],
    }


def _keeps(keep: int | list[int] | None) -> list[int]:
    """The keep files of a decision: none, one, or several (a group that mixes different photos)."""
    if keep is None:
        return []
    return [keep] if isinstance(keep, int) else list(keep)


def _check_roles(conn: sqlite3.Connection, group_id: int, keep: list[int], retreat: list[int],
                 need_present: bool = False):
    """Shared by decide and reopen, under the caller's write lock. Returns (members, None) or (None, error).
    need_present: a keep/retreat decision needs every copy still on disk (the scan saw it)."""
    if conn.execute("SELECT 1 FROM dup_groups WHERE id=?", (group_id,)).fetchone() is None:
        return None, _err(404, f"グループ {group_id} がない")
    if need_present:
        gone = [r[0] for r in conn.execute(
            "SELECT m.file_id FROM dup_members m JOIN files f ON f.id=m.file_id WHERE m.group_id=? AND f.present=0",
            (group_id,))]
        if gone:
            return None, _err(409, f"スキャンのあとでファイルが見つかりませんでした: {gone}。このグループは確定できません")
    members = [r[0] for r in conn.execute("SELECT file_id FROM dup_members WHERE group_id=?", (group_id,))]
    member_set = set(members)
    stray = [i for i in keep + retreat if i not in member_set]
    if stray:
        return None, _err(400, f"このグループのファイルではない: {stray}")
    if set(keep) & set(retreat):
        return None, _err(400, "残すファイルを退避にはできない")
    if len(set(keep)) != len(keep) or len(set(retreat)) != len(retreat):
        return None, _err(400, "同じファイルが二度指定されている")
    held = held_files(conn)
    touched = {r[0] for r in conn.execute(
        "SELECT file_id FROM dup_members WHERE group_id=? AND role='retreat'", (group_id,))}
    touched |= set(retreat) | set(keep)
    blocked = sorted(f for f in touched if f in held)
    if blocked:
        conn.rollback()
        if _keep_video_retreated(conn, group_id, [f for f in blocked if held[f] == "already_retreated"]):
            return None, _err(409, "照合相手の動画はすでに退避済みです。先に重複の退避を元に戻すか、このグループを却下してください")
        return None, _err(409, f"退避の予定または実行済みのファイルが含まれるため変更できない: {blocked}")
    return members, None


def _write_roles(conn: sqlite3.Connection, group_id: int, status: str, roles: dict[int, str]) -> dict:
    with conn:
        conn.execute("UPDATE dup_groups SET status=? WHERE id=?", (status, group_id))
        for fid, role in roles.items():
            conn.execute("UPDATE dup_members SET role=? WHERE group_id=? AND file_id=?", (role, group_id, fid))
    return {"group_id": group_id, "status": status, "roles": {str(k): v for k, v in roles.items()}}


def _decide_group(conn: sqlite3.Connection, group_id: int, keep: int | list[int] | None, retreat: list[int],
                  dismiss: bool) -> tuple[dict | None, JSONResponse | None]:
    """One decision, under the caller's write lock: the same checks and writes for decide and decide-page.
    Several keeps are allowed (a group that mixes different photos), but a decision keeps at least one copy."""
    keep = _keeps(keep)
    if not dismiss and retreat and not keep:
        return None, _err(400, "残すファイルを1つ以上選んでください")
    members, err = _check_roles(conn, group_id, keep, retreat, need_present=not dismiss)
    if err is not None:
        return None, err
    roles = {fid: "undecided" for fid in members}
    if dismiss:
        status = "dismissed"
    else:
        status = "decided"
        for fid in retreat:
            roles[fid] = "retreat"
        for fid in keep:
            roles[fid] = "keep"
    return _write_roles(conn, group_id, status, roles), None


@router.post("/dups/{group_id}/decide")
def decide(request: Request, conn: Conn, group_id: int, body: DecideBody):
    begin_write(conn)  # check-then-write under one write lock
    out, err = _decide_group(conn, group_id, body.keep, body.retreat, body.dismiss)
    return err if err is not None else out


class PageItem(BaseModel):
    id: int
    keep: int | list[int]  # a list when the group mixes different photos: one copy of each stays
    retreat: list[int]


class DecidePageBody(BaseModel):
    groups: list[PageItem]


NOT_OPEN = "このグループはもう決まっています（別の画面で操作したようです）"
NOT_WHOLE = "グループのすべてのファイルを、残すか退避にしてください"


@router.post("/dups/decide-page")
def decide_page(request: Request, conn: Conn, body: DecidePageBody):
    """Decide the groups the owner saw on one page of the list view, each exactly as decide() would. Only open
    groups are written, and only with every copy given a role; a group that fails stays as it was and the
    others are still decided. Returns each decided group's roles from before, for undo."""
    if not 1 <= len(body.groups) <= max(PAGE_SIZES):
        return _err(400, f"1〜{max(PAGE_SIZES)} グループを送ってください")
    decided, failed = [], []
    for item in body.groups:
        begin_write(conn)  # again for each group: a refused group may have rolled the lock back
        row = conn.execute("SELECT status FROM dup_groups WHERE id=?", (item.id,)).fetchone()
        before = conn.execute("SELECT file_id, role FROM dup_members WHERE group_id=? ORDER BY file_id",
                              (item.id,)).fetchall()
        if row is None or row["status"] != "open":
            conn.rollback()
            failed.append({"id": item.id, "message": NOT_OPEN if row is not None else f"グループ {item.id} がない"})
            continue
        keeps = _keeps(item.keep)
        given, members = {*keeps, *item.retreat}, {f for f, _ in before}
        # strays and keep-in-retreat get decide()'s own messages below; here: copies left without a role
        if given <= members and not set(keeps) & set(item.retreat) and given != members:
            conn.rollback()
            failed.append({"id": item.id, "message": NOT_WHOLE})
            continue
        _, err = _decide_group(conn, item.id, item.keep, item.retreat, False)
        if err is not None:
            conn.rollback()
            failed.append({"id": item.id, "message": json.loads(err.body)["message"]})
            continue
        decided.append({"id": item.id, "keep": [f for f, r in before if r == "keep"],
                        "retreat": [f for f, r in before if r == "retreat"]})
    return {"decided": decided, "failed": failed}


class ReopenBody(BaseModel):
    keep: int | list[int] | None = None
    retreat: list[int] = Field(default_factory=list)


@router.post("/dups/{group_id}/reopen")
def reopen(request: Request, conn: Conn, group_id: int, body: ReopenBody):
    """Undo a decision: the group is open again with the roles it had before (the review page sends them)."""
    begin_write(conn)
    keep = _keeps(body.keep)
    members, err = _check_roles(conn, group_id, keep, body.retreat)
    if err is not None:
        return err
    roles = {fid: "undecided" for fid in members}
    for fid in body.retreat:
        roles[fid] = "retreat"
    for fid in keep:
        roles[fid] = "keep"
    return _write_roles(conn, group_id, "open", roles)


class ReopenGroup(ReopenBody):
    id: int


class ReopenManyBody(BaseModel):
    groups: list[ReopenGroup] = Field(max_length=500)


@router.post("/dups/reopen-many")
def reopen_many(request: Request, conn: Conn, body: ReopenManyBody):
    """Undo a bulk or page confirm in one request: reopen the groups in order, each under its own write lock with
    reopen's checks; stop at the first one that cannot be reopened (the page drops it and the rest)."""
    done = 0
    for g in body.groups:
        begin_write(conn)
        keep = _keeps(g.keep)
        members, err = _check_roles(conn, g.id, keep, g.retreat)
        if err is not None:
            conn.rollback()
            return JSONResponse({"reopened": done, "failed": {"id": g.id, "message": json.loads(err.body)["message"]}},
                                status_code=err.status_code)
        roles = {fid: "undecided" for fid in members}
        for fid in g.retreat:
            roles[fid] = "retreat"
        for fid in keep:
            roles[fid] = "keep"
        _write_roles(conn, g.id, "open", roles)
        done += 1
    return {"reopened": done, "failed": None}


def _keep_video_retreated(conn: sqlite3.Connection, group_id: int, retreated: list[int]) -> bool:
    """A frame-grab group whose matched video has already been retreated cannot be decided any more."""
    row = conn.execute("SELECT video_id FROM framegrab_matches WHERE group_id=?", (group_id,)).fetchone()
    return row is not None and row["video_id"] in retreated


@router.get("/thumbs/{file_id}")
def thumb(request: Request, file_id: int):
    if file_id < 0:
        return _err(404, "not found")
    path = thumb_path(request.app.state.settings.data_dir, file_id)  # built from the int id only
    if not path.is_file():
        return _err(404, "not found")
    return FileResponse(path, media_type="image/jpeg")


@router.get("/thumbs/framegrab/{match_id}")
def framegrab_thumb(request: Request, match_id: int):
    if match_id < 0:
        return _err(404, "not found")
    path = Path(request.app.state.settings.data_dir) / "thumbs" / "framegrab" / f"{match_id}.jpg"  # int id only
    if not path.is_file():
        return _err(404, "not found")
    return FileResponse(path, media_type="image/jpeg")
