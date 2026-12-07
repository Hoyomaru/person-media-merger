"""Move preview / plan / execute / history / undo. Nothing moves without an explicit POST."""
from __future__ import annotations

import sqlite3
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from pmm.db import rows_in
from pmm.move.claim import BatchBusy, batch_is_busy
from pmm.move.executor import execute_batch
from pmm.move.planner import GROUP_KINDS, begin_write, plan_retreat, preview_retreat, select_groups
from pmm.move.snapshot import SnapshotRequired
from pmm.move.undo import UndoBlocked, undo_batch, undo_blockers
from pmm.web.deps import Conn
from pmm.web.common import BUSY, Timings, err as _err, now as _now
from pmm.web.refresh import after_person_batch, refresh_now
from pmm.web.nav import make_place, nav_counts

router = APIRouter()

SKIP_STATES = ("skipped", "undo_skipped")
BUSY_MESSAGE = "このバッチは実行中です"


class PlanBody(BaseModel):
    kind: Literal["dup_retreat", "framegrab_retreat", "person_move"]
    cats: list[int] = []  # person_move: the categories to move (with what is below them)
    single: bool = False  # person_move: the one-file people, to the genre "undecided" folder
    additions: bool = False  # person_move: files added for people already placed (any category)
    unknown: bool = False  # person_move: the lumps the owner sent to the unknown-person place (stage 4)


def _snapshot(request: Request) -> dict:
    try:
        st = request.app.state.snapshot_factory().check()
        return {"ok": bool(st.ok), "message": st.message, "name": st.newest_name}
    except Exception as e:  # noqa: BLE001 - fail closed: any trouble means "not verified"
        return {"ok": False, "message": f"確認できない: {type(e).__name__}: {e}", "name": None}


def snapshot_state(st: dict) -> str:
    """ok: a fresh verified snapshot. old: snapshots exist but none is fresh enough. missing: none found or unknown."""
    if st.get("ok"):
        return "ok"
    return "old" if st.get("name") else "missing"


def by_source(conn: sqlite3.Connection, ops: list[dict], place) -> list[dict]:
    """Ops grouped by where the files are now (root / folder), most files first. `ops` are dicts with
    file_id, src, dst, state and reason; sizes come from the files table."""
    sizes = {}
    ids = [o["file_id"] for o in ops]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        sizes.update(dict(conn.execute(f"SELECT id, size FROM files WHERE id IN ({','.join('?' * len(chunk))})", chunk)))
    out: dict[str, dict] = {}
    for o in ops:
        p = place(o["src"])
        key = f"{p['root']} / {p['folder']}" if p["folder"] else p["root"] or p["folder"]
        g = out.setdefault(key, {"place": key, "files": 0, "bytes": 0, "ops": []})
        if o["state"] in ("planned", "done", "running"):
            g["files"] += 1
            g["bytes"] += sizes.get(o["file_id"]) or 0
        g["ops"].append(o)
    return sorted(out.values(), key=lambda g: (-g["files"], g["place"]))


def _rule(settings, kind: str) -> dict:
    """How a path changes when its file retreats, in the words the page shows."""
    dirname = settings.move.retreat_dup_dirname if kind == "dup_retreat" else settings.move.retreat_framegrab_dirname
    return {"dirname": dirname, "shared": settings.move.retreat_dir or ""}


def _render(request: Request, conn: sqlite3.Connection, ctx: dict):
    ctx["token"] = request.app.state.token
    ctx["section"] = "moves"
    ctx["nav"] = nav_counts(conn)
    return request.app.state.templates.TemplateResponse(request, "moves.html", ctx)


def _batch_row(conn: sqlite3.Connection, batch_id: int):
    return conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()


def _person_preview(request: Request, conn: sqlite3.Connection, cats: str, single: bool, additions: bool = False,
                    unknown: bool = False):
    from pmm.move.person_plan import (PlanBlocked, compute_additions_plan, compute_person_plan, compute_single_plan,
                                      compute_unknown_plan, movable)
    from pmm.structure.tree import tree
    from pmm.tags.naming import has_tag_run

    settings = request.app.state.settings
    chosen = [int(c) for c in cats.split(",") if c.strip().isdecimal()]  # not isdigit(): int("²") fails

    t = Timings()  # shown in the browser's developer tools (Network > Timing)
    with t("refresh"):
        refresh_now(conn, settings, t)  # the plan is made from the people's files as they are now
    with t("check"):
        rows = [{**c, "why": movable(conn, settings, c["id"])} for c in tree(conn)]
    ops, renames, blocked, notes = [], [], None, []
    with t("plan"):
        try:
            if unknown:
                ops = compute_unknown_plan(conn, settings)
            elif additions:
                ops, notes = compute_additions_plan(conn, settings)
            elif single:
                ops = compute_single_plan(conn, settings)
            elif chosen:
                ops, renames = compute_person_plan(conn, settings, chosen)
        except PlanBlocked as e:
            blocked = str(e)
    place = make_place(settings.roots)
    planned = [o for o in ops if o.state == "planned"]
    dests: dict[str, int] = {}
    for o in planned:
        d = place(o.dst)
        dests[f"{d['root']} / {d['folder']}"] = dests.get(f"{d['root']} / {d['folder']}", 0) + 1
    examples = [(o.src, o.dst) for o in planned[:5]]
    rest = None
    if unknown:
        from pmm.lumps.rest import unknown_rest

        rest = _rest_view(unknown_rest(conn, settings))
    ctx = {"token": request.app.state.token, "section": "moves-person", "cats": rows, "chosen": chosen, "single": single,
           "additions": additions, "unknown": unknown, "examples": examples, "rest": rest, "notes": notes,
           "planned": len(planned), "skipped": [o for o in ops if o.state != "planned"], "renames": renames,
           "dests": sorted(dests.items()), "blocked": blocked, "snapshot": _snapshot(request),
           "target": settings.people.target_dir, "tags_pending": not has_tag_run(conn)}
    with t("nav"):
        ctx["nav"] = nav_counts(conn)
    with t("page"):
        resp = request.app.state.templates.TemplateResponse(request, "moves_person.html", ctx)
    resp.headers["Server-Timing"] = t.header()
    return resp


@router.get("/moves/preview")
def preview(request: Request, conn: Conn, kind: str = "dup_retreat", cats: str = "", single: bool = False,
            additions: bool = False, unknown: bool = False):
    if kind == "person_move":
        return _person_preview(request, conn, cats, single, additions, unknown)
    if kind not in GROUP_KINDS:
        return _err(400, f"unknown kind {kind!r}")
    ops = preview_retreat(conn, request.app.state.settings, kind)  # reads only
    planned = sum(o.state == "planned" for o in ops)
    snap = _snapshot(request)
    rows = [{"file_id": o.file_id, "src": o.src, "dst": o.dst, "state": o.state, "reason": o.reason,
             "sidecar": o.sidecar_of is not None} for o in ops]
    sources = by_source(conn, [r for r in rows if r["state"] == "planned"], make_place(request.app.state.settings.roots))
    ctx = {
        "skipped_ops": [r for r in rows if r["state"] != "planned"],
        "view": "preview", "kind": kind, "ops": ops, "planned": planned, "skipped": len(ops) - planned,
        "snapshot": snap, "snap_state": snapshot_state(snap), "sources": sources, "step": 1,
        "rule": _rule(request.app.state.settings, kind),
    }
    return _render(request, conn, ctx)


@router.post("/moves/plan")
def plan(request: Request, conn: Conn, body: PlanBody):
    if body.kind == "person_move":
        from pmm.move.person_plan import PlanBlocked, plan_person_move
        t = Timings()
        try:
            with t("refresh"):  # never plan from files counted before the last decisions
                refresh_now(conn, request.app.state.settings, t)
            with t("plan"):
                bid = plan_person_move(conn, request.app.state.settings, body.cats, single=body.single,
                                       additions=body.additions, unknown=body.unknown)
            return JSONResponse({"batch_id": bid}, headers={"Server-Timing": t.header()})
        except PlanBlocked as e:
            return _err(400, str(e))
    begin_write(conn)  # select + plan under one write lock: no double planning
    groups = select_groups(conn, body.kind)
    if not groups:
        conn.rollback()
        return _err(409, "退避の予定にできる決定済みグループがない")
    return {"batch_id": plan_retreat(conn, request.app.state.settings, groups, body.kind)}


@router.get("/moves")
def history(request: Request, conn: Conn):
    from pmm.move.person_plan import is_unknown_batch

    settings = request.app.state.settings
    batches = []
    rows = conn.execute("SELECT * FROM batches ORDER BY created_at DESC, id DESC LIMIT 200").fetchall()
    ids = [b["id"] for b in rows]
    counts: dict[int, dict[str, int]] = {}  # one read for all the batches, not two per batch
    for bid, state, n in rows_in(conn, "SELECT batch_id, state, COUNT(*) FROM move_ops WHERE batch_id IN ({marks})"
                                       " GROUP BY batch_id, state", ids):
        counts.setdefault(bid, {})[state] = n
    flagged: dict[int, list[dict]] = {}
    for r in rows_in(conn, "SELECT batch_id, id, file_id, src, state, reason FROM move_ops WHERE batch_id IN ({marks})"
                           " AND (state IN ('skipped','undo_skipped','ambiguous') OR (state='planned' AND reason IS NOT NULL))"
                           " ORDER BY batch_id, seq", ids):
        flagged.setdefault(r["batch_id"], []).append({k: r[k] for k in ("id", "file_id", "src", "state", "reason")})
    for b in rows:
        batches.append({**dict(b), "counts": counts.get(b["id"], {}), "flagged": flagged.get(b["id"], []),
                        "to_unknown": b["kind"] == "person_move" and is_unknown_batch(conn, settings, b["id"])})
    from pmm.lumps.rest import person_root_left, pre_left

    left = {"pre": pre_left(conn, settings), "person": person_root_left(conn, settings)}
    cleanups = [dict(r) for r in conn.execute(
        "SELECT run, COUNT(*) AS n, SUM(restored_at IS NOT NULL) AS restored FROM cleaned_dirs GROUP BY run"
        " ORDER BY run DESC LIMIT 50")]
    return _render(request, conn, {"view": "history", "batches": batches, "left": left, "left_labels": LEFT_LABELS,
                             "cleanups": cleanups})


LEFT_LABELS = (
    ("undecided_asked", "未定（B でまだ聞かれている）"),
    ("undecided_dup", "未定（重複が決まっていない）"),
    ("undecided", "未定（どこにも聞かれていない）"),
    ("unknown_waiting", "人物不明へ移す前"),
    ("person_unnumbered", "番号のない人物へ"),
    ("person_no_category", "分類のない人物へ"),
    ("person_waiting", "分類に入った人物へ移す前"),
    ("planned", "予定に入っていて、まだ動かしていない"),
    ("retreating", "重複の退避を待っている"),
)


REST_STALE = "表示のあとで変わりました。もう一度確かめてください"


class RestBody(BaseModel):
    token: str


class RestUndoBody(BaseModel):
    rows: list[dict] = []
    replaced: list[dict] = []


def _rest_view(r: dict) -> dict:
    asked = sum(r["left_out"][k] for k in ("asked_group", "asked_match", "asked_main", "asked_faceless", "asked_scene"))
    return {"counts": r["counts"], "left_out": r["left_out"], "token": r["token"], "total": r["counts"]["total"],
            "asked": asked, "dup": r["left_out"]["open_dup"], "lumps": len(r["heads"])}


class CleanPick(BaseModel):
    path: str
    junk: bool = False


class CleanBody(BaseModel):
    picks: list[CleanPick]
    all: bool = False  # the page was 「全部を調べる」: the picks are checked against every folder


CLEAN_BUSY = "移動を実行中です。終わってからもう一度押してください"


@router.get("/moves/empty-folders")
def empty_folders_view(request: Request, conn: Conn, all: int = 0):
    """The folders moves emptied in the person and Pre roots (spec 2026-11-23-empty-folders-design): only those
    folders are opened on disk. all=1 (「全部を調べる」): every folder of those roots, also the ones empty before."""
    from pmm.cleanup import emptied_folders

    settings = request.app.state.settings
    groups = emptied_folders(conn, settings, everything=bool(all))
    return _render(request, conn, {"view": "empty", "groups": groups, "all_folders": bool(all)})


@router.post("/moves/empty-folders")
def empty_folders_clean(request: Request, conn: Conn, body: CleanBody):
    """Remove the picked folders, each checked again right before (pmm.cleanup.clean)."""
    from datetime import datetime

    from pmm.cleanup import CleanupBusy, clean

    try:
        return clean(conn, request.app.state.settings, [(p.path, p.junk) for p in body.picks],
                     datetime.now().isoformat(timespec="seconds"), everything=body.all)
    except CleanupBusy:
        return _err(409, CLEAN_BUSY)


@router.get("/moves/retreated")
def retreated_view(request: Request, conn: Conn):
    """The retreated files (spec 2026-11-27-retreated): read from the database only; the disk is looked at when the
    owner presses 「確かめる」."""
    from pmm.move.retreated import retreated_batches

    batches = retreated_batches(conn, request.app.state.settings)
    return _render(request, conn, {"view": "retreated", "retreated": batches})


NOT_RETREAT = "退避のバッチではありません"


@router.post("/moves/retreated/{batch_id}/check")
def retreated_check(request: Request, conn: Conn, batch_id: int):
    from pmm.move.retreated import check_batch

    out = check_batch(conn, request.app.state.settings, batch_id)
    return _err(404, NOT_RETREAT) if out is None else out


@router.post("/moves/retreated/{batch_id}/open")
def retreated_open(request: Request, conn: Conn, batch_id: int):
    """Explorer at the batch's retreat folders (paths from the batch's record, never from the page)."""
    from pmm.move import retreated as rt

    folders = rt.batch_folders(conn, request.app.state.settings, batch_id)
    if folders is None:
        return _err(404, NOT_RETREAT)
    opened = []
    for f in folders:
        try:
            rt.open_folder(f)
            opened.append(f)
        except OSError as e:
            return _err(409, f"開けませんでした（{e}）", opened=opened)
    return {"opened": opened}


@router.get("/moves/unknown-rest")
def unknown_rest_view(request: Request, conn: Conn):
    """What "send the rest to the unknown place" would answer now (reads only)."""
    from pmm.lumps.rest import unknown_rest

    return _rest_view(unknown_rest(conn, request.app.state.settings))


@router.post("/moves/unknown-rest")
def unknown_rest_send(request: Request, conn: Conn, body: RestBody):
    """The owner sends the undecided Pre lumps nobody asks about any more to the unknown-person place: an
    "unknown" answer for each (stage 3's answers), written in one transaction. 409 when they changed since shown."""
    from pmm.lumps.pre_fresh import is_busy, try_refresh_pre
    from pmm.lumps.rest import send_rest, unknown_rest
    from pmm.web.pre_common import saved

    settings = request.app.state.settings
    if not try_refresh_pre(conn, settings, set()):  # lumps an earlier answer could not refresh: first
        return _err(503, BUSY)
    r = unknown_rest(conn, settings)
    if r["token"] != body.token:
        return _err(409, REST_STALE)
    if not r["heads"]:
        return _err(409, "人物不明へ送るものはありません")
    try:
        done = send_rest(conn, settings, r["heads"], _now())
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    return saved({"written": len(done["rows"]), "files": len(r["files"]), "skipped": done["skipped"],
                  "undo": {"rows": done["rows"], "replaced": done["replaced"]}},
                 try_refresh_pre(conn, settings, set(r["files"])))


@router.post("/moves/unknown-rest/undo")
def unknown_rest_undo(request: Request, conn: Conn, body: RestUndoBody):
    """Take back the answers "send the rest" wrote. A file answered again since (for any person) keeps its
    answers: the later answer is the owner's."""
    from pmm.lumps.pre_fresh import is_busy, try_refresh_pre
    from pmm.people.pre_people import undo_match
    from pmm.web.pre_common import saved
    from pmm.web.pre_queues import answered_again as _answered_again

    from pmm.people.pre_people import REST_KEY

    if any(str(r.get("verdict")) != "unknown" or (r.get("person_root"), r.get("person_dir")) != REST_KEY
           for r in [*body.rows, *body.replaced]):  # only what "send the rest" wrote, and what that replaced
        return _err(400, "取り消す判断の形が正しくありません")
    try:
        later = {int(r["file_id"]) for r in body.rows if _answered_again(conn, r)}
        rows = [r for r in body.rows if int(r["file_id"]) not in later]
        replaced = [r for r in body.replaced if int(r["file_id"]) not in later]
        skipped = sorted(later | set(undo_match(conn, rows, replaced)))
    except (KeyError, TypeError, ValueError):
        return _err(400, "取り消す判断の形が正しくありません")
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    return saved({"skipped": skipped},
                 try_refresh_pre(conn, request.app.state.settings, {int(r["file_id"]) for r in body.rows}))


@router.get("/moves/{batch_id}/progress")
def batch_progress(request: Request, conn: Conn, batch_id: int):
    """How far a running move or undo has got: the batch's ops by state (read while the run writes them)."""
    if _batch_row(conn, batch_id) is None:
        return _err(404, f"バッチ {batch_id} がない")
    return {"states": dict(conn.execute(
        "SELECT state, COUNT(*) FROM move_ops WHERE batch_id=? GROUP BY state", (batch_id,)).fetchall())}


@router.get("/moves/{batch_id}")
def batch_detail(request: Request, conn: Conn, batch_id: int):
    batch = _batch_row(conn, batch_id)
    if batch is None:
        return _err(404, f"バッチ {batch_id} がない")
    ops = conn.execute(
        "SELECT o.*, f.kind AS file_kind, f.parent_id FROM move_ops o JOIN files f ON f.id=o.file_id "
        "WHERE o.batch_id=? ORDER BY o.seq",
        (batch_id,),
    ).fetchall()
    blockers = undo_blockers(conn, batch_id) if batch["state"] in ("done", "partially_undone") else []
    busy = batch_is_busy(conn, request.app.state.settings, batch_id)
    batch = dict(batch)
    dir_ops = [dict(r) for r in conn.execute("SELECT * FROM dir_ops WHERE batch_id=? ORDER BY seq", (batch_id,))] \
        if batch["kind"] == "person_move" else []
    from pmm.move.person_plan import is_unknown_batch

    batch["to_unknown"] = batch["kind"] == "person_move" and is_unknown_batch(conn, request.app.state.settings,
                                                                             batch_id)
    has_ambiguous = any(o["state"] == "ambiguous" for o in ops) or any(d["state"] == "ambiguous" for d in dir_ops)
    executable = batch["state"] in ("planned", "running")
    snapshot = _snapshot(request) if executable else None
    if busy:
        reason = BUSY_MESSAGE
    elif not executable:
        reason = f"このバッチは {batch['state']} のため実行できない"
    elif has_ambiguous:
        reason = "手動で確認が必要な項目があるため実行できない"
    elif not snapshot["ok"]:
        reason = snapshot["message"]  # the checker's own text, e.g. "古い" means: take a new snapshot
    else:
        reason = ""
    rows = [{**dict(o), "sidecar": o["file_kind"] == "sidecar"} for o in ops]
    sources = by_source(conn, rows, make_place(request.app.state.settings.roots))
    moved = sum(o["state"] == "done" for o in ops)
    total = sum(o["state"] in ("planned", "done") for o in ops)
    step = {"planned": 2, "running": 3}.get(batch["state"], 4)
    ctx = {
        "view": "batch", "batch": batch, "ops": rows, "snapshot": snapshot, "sources": sources, "step": step, "dir_ops": dir_ops,
        "snap_state": snapshot_state(snapshot) if snapshot else None, "moved": moved, "total": total,
        "rule": _rule(request.app.state.settings, batch["kind"]),
        "can_execute": not busy and executable and not has_ambiguous and bool(snapshot and snapshot["ok"]),
        "blocked_reason": reason, "blockers": blockers,
        "can_undo": not busy and batch["state"] in ("done", "partially_undone"), "busy": busy,
    }
    return _render(request, conn, ctx)


@router.post("/moves/{batch_id}/execute")
def execute(request: Request, conn: Conn, batch_id: int):
    if _batch_row(conn, batch_id) is None:
        return _err(404, f"バッチ {batch_id} がない")
    st = request.app.state
    try:
        report = execute_batch(conn, st.settings, batch_id, st.snapshot_factory(), st.mover)
    except BatchBusy:
        return _err(409, BUSY_MESSAGE)
    except SnapshotRequired as e:
        return _err(409, str(e))
    except ValueError as e:
        return _err(400, str(e))
    fresh = after_person_batch(conn, st.settings, batch_id)
    return {
        "lumps_stale": not fresh,
        "done": report.done,
        "skipped": [{"op_id": i, "reason": r} for i, r in report.skipped],
        "dir_skipped": [{"dir_op_id": i, "reason": r} for i, r in report.dir_skipped],
        "ambiguous": report.ambiguous,
        "errors": [{"op_id": i, "reason": r} for i, r in report.errors],
    }


@router.post("/moves/{batch_id}/undo")
def undo(request: Request, conn: Conn, batch_id: int):
    if _batch_row(conn, batch_id) is None:
        return _err(404, f"バッチ {batch_id} がない")
    st = request.app.state
    try:
        report = undo_batch(conn, st.settings, batch_id, st.mover)
    except BatchBusy:
        return _err(409, BUSY_MESSAGE)
    except UndoBlocked as e:
        names = "、".join(str(b) for b in e.blockers)
        return _err(409, f"先にバッチ {names} を元に戻してください", blockers=e.blockers)
    except ValueError as e:
        return _err(400, str(e))
    fresh = after_person_batch(conn, st.settings, batch_id)
    return {
        "lumps_stale": not fresh,
        "undone": report.undone,
        "skipped": [{"op_id": i, "reason": r} for i, r in report.skipped],
        "dir_skipped": [{"dir_op_id": i, "reason": r} for i, r in report.dir_skipped],
        "removed_dirs": report.removed_dirs,
        "ambiguous": report.ambiguous,
        "errors": [{"op_id": i, "reason": r} for i, r in report.errors],
    }
