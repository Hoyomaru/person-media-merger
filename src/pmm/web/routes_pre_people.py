"""Pre by person (spec 2026-11-27-pre-by-person 4.2, 4.3): the people with Pre folders to take, and per person the
folders in tiers 確実 / 高 / 中, ticked or not; the ticked ones go into the plan (予定制, 2026-11-29), which is moved
in the background; undo is in the move history. Reads the lookup index (remembered, web.lookup_cache); the NAS
only when moving. The click-to-move and its undo of before the plan were removed (2026-12-03): nothing used them."""
from __future__ import annotations

import contextlib
import ntpath
from pathlib import Path

from fastapi import APIRouter, Request
from pydantic import BaseModel

from pmm.lookup.by_person import (TIERS, Pick, add_to_plan, direct_files, file_words, group_by_person, hidden,
                                  planned, remove_from_plan, row_of, run_plan, skip_folders, skipped,
                                  mix_kind, pre_breakdown, stay_reasons,
                                  unskip_folders)
from pmm.lookup.window import DUE_WORDS
from pmm.move.claim import BatchBusy
from pmm.move.snapshot import SnapshotRequired
from pmm.web.deps import Conn
from pmm.web.common import err as _err
from pmm.web.folders import folder_to_open, inside as _inside
from pmm.web.refresh import after_person_batch
from pmm.web.lookup_cache import get_index
from pmm.web.nav import nav_counts

router = APIRouter()

BUSY_WORDS = "ほかの移動が動いています。終わってからもう一度押してください"
REF_FACES = 6


def _index(request: Request, conn):
    return get_index(conn, request.app.state.settings)


def _page(request: Request, conn, ctx: dict):
    plan = planned(conn)
    ctx = {"token": request.app.state.token, "section": "pre-by-person", "nav": nav_counts(conn), "tiers": TIERS,
           "plan": plan, "plan_total": (len(plan), sum(r.n for r in plan.values())), "running": _running(request),
           "n_skipped": conn.execute("SELECT COUNT(*) FROM bp_skips").fetchone()[0],
           **ctx}
    return request.app.state.templates.TemplateResponse(request, "pre_people.html", ctx)


@router.get("/pre/by-person")
def people_page(request: Request, conn: Conn):
    index = _index(request, conn)
    hide = hidden(conn)
    groups = group_by_person(index, hide)
    total = (sum(len(g.rows) for g in groups), sum(len(r.take) for g in groups for r in g.rows))
    kinds = {g.person: _kind_counts(index, g.rows) for g in groups}
    plan = planned(conn)
    sure_left = {x: sum(1 for g in groups if g.dest for r in g.rows if r.tier == x and r.key not in plan)
                 for x in SURE_TIERS}
    return _page(request, conn, {"view": "list", "groups": groups, "total": total, "pre_files": len(index.files),
                                 "sure_left": sure_left,
                                 "breakdown": pre_breakdown(index, groups, hide, plan, _leftover_keys(request, conn, index)),
                                 "kinds": kinds, "all_kinds": {k: sum(c[k] for c in kinds.values()) for k in KINDS},
                                 "due": DUE_WORDS.get(index.due or "", "")})


def _leftover_keys(request: Request, conn, index) -> set[tuple[str, str]]:
    """The folders a move to a person left files in (spec 2026-12-06-pre-leftovers), skipped ones too."""
    from pmm.lookup.leftovers import leftovers

    return {r.key for r in leftovers(conn, request.app.state.settings, index)}


KINDS = ("混在", "顔なし入り")  # the row marks (owner's words, 2026-11-30); a row without one moves every file


def _kind_counts(index, rows) -> dict[str, int]:
    out = dict.fromkeys(KINDS, 0)
    for r in rows:
        k = mix_kind(file_words(index, r))
        if k:
            out[k] += 1
    return out


def _shown(conn, settings, faces: set[int]) -> dict[int, int | None]:
    """Each face -> the face the thumbnails can show for it (face_crop.shown_face): a video's best face is often on a
    frame left out of the contact sheet, which drew a grey square (2026-11-29)."""
    from pmm.analysis.store import FeatureStore
    from pmm.people.face_crop import shown_face
    from pmm.people.source import FACE_DIM

    feats = Path(settings.data_dir) / "features" / "face"
    with (FeatureStore(conn, feats, "face", FACE_DIM, read_only=True) if feats.exists()
          else contextlib.nullcontext(None)) as store:
        return {f: shown_face(conn, store, f) for f in sorted(faces)}


@router.get("/pre/by-person/person")
def person_page(request: Request, conn: Conn, root: str, dir: str):
    index = _index(request, conn)
    group = next((g for g in group_by_person(index, hidden(conn)) if g.person == (root, dir)), None)
    if group is None:  # all moved (the page reloads here after a click) or never there: say so, keep the result
        return _page(request, conn, {"view": "gone", "due": ""})
    shown = _shown(conn, request.app.state.settings,
                   {f for r in group.rows for f in (r.cand.pre_face, r.cand.ref_face) if f is not None})
    refs = list(dict.fromkeys(shown[r.cand.ref_face] for r in group.rows
                              if shown.get(r.cand.ref_face) is not None))[:REF_FACES]
    words = {r.key: file_words(index, r) for r in group.rows}
    return _page(request, conn, {"view": "person", "group": group, "refs": refs, "shown": shown, "words": words,
                                 "stays": {k: stay_reasons(w) for k, w in words.items()},
                                 "kinds": {k: mix_kind(w) for k, w in words.items()},
                                 "kind_n": {k: sum(1 for w in words.values() if mix_kind(w) == k)
                                            for k in (*KINDS, "")},
                                 "due": DUE_WORDS.get(index.due or "", "")})


@router.get("/pre/by-person/kind")
def kind_page(request: Request, conn: Conn, k: str = "混在"):
    """Every person's rows with one mark, in one list (2026-11-30): the 混在 folders are the ones to sort out in the
    lookup window (menu 6); the page only shows them, the person's page puts them in the plan."""
    if k not in KINDS:
        return _err(400, f"印は {'・'.join(KINDS)} のどれかです")
    index = _index(request, conn)
    items = []
    for g in group_by_person(index, hidden(conn)):
        for r in g.rows:
            w = file_words(index, r)
            if mix_kind(w) == k:
                items.append({"person": g.person, "name": g.name, "row": r, "stays": stay_reasons(w)})
    return _page(request, conn, {"view": "kind", "kind": k, "kinds": KINDS, "items": items,
                                 "due": DUE_WORDS.get(index.due or "", "")})


SURE_TIERS = ("確実", "高")  # the tiers the all-people page offers (高 since 2026-12-01); 中 stays per person


@router.get("/pre/by-person/sure")
def sure_page(request: Request, conn: Conn, t: str = "確実"):
    """Every person's folders of one tier not yet in the plan, in one list (2026-11-30, 高 2026-12-01): a person
    with one or two folders no longer needs a page of their own; one click puts the ticked ones in each person's
    plan. 確実 starts ticked unless 混在; 高 starts unticked here (seen without the person's other folders)."""
    if t not in SURE_TIERS:
        return _err(400, f"段階は {'・'.join(SURE_TIERS)} のどちらかです")
    index = _index(request, conn)
    plan = planned(conn)
    people, groups = [], group_by_person(index, hidden(conn))
    for g in groups:
        rows = [r for r in g.rows if r.tier == t and r.key not in plan]
        if not rows or not g.dest:
            continue
        items = []
        for r in rows:
            w = file_words(index, r)
            items.append({"row": r, "words": w, "stays": stay_reasons(w), "kind": mix_kind(w)})
        people.append({"group": g, "rows": items})
    n = (sum(len(p["rows"]) for p in people), sum(len(x["row"].take) for p in people for x in p["rows"]))
    left = {x: sum(1 for g in groups if g.dest for r in g.rows
                   if r.tier == x and r.key not in plan) for x in SURE_TIERS}
    return _page(request, conn, {"view": "sure", "tier": t, "sure_tiers": left, "people": people, "sure_n": n,
                                 "due": DUE_WORDS.get(index.due or "", "")})


class PickBody(BaseModel):
    root: str
    rel: str
    tier: str
    mark: str
    whole: bool = False


class OpenBody(BaseModel):
    path: str


@router.post("/pre/by-person/open")
def open_folder(request: Request, body: OpenBody):
    st = request.app.state
    path = folder_to_open(st.settings, body.path)
    if path is None:
        return _err(400, "Pre か人物別の中のフォルダだけを開けます")
    st.open_folder(path)
    return {"ok": True}


@router.post("/pre/by-person/follow")
def follow(request: Request, body: OpenBody):
    """「横のエクスプローラーで追う」: the folder under the mouse, in the one Explorer window this page drives
    (pmm.lookup.explorer.Follower). Answers at once; the window moves on its own thread."""
    st = request.app.state
    if not _inside(st.settings, body.path):
        return _err(400, "Pre か人物別の中のフォルダだけを開けます")
    st.follower.follow(ntpath.normpath(body.path))  # the path checked is the path followed
    return {"ok": True}


# -- 予定制 (2026-11-29): put folders in the plan, look at the plan, move it in the background ------------------


class PlanBody(BaseModel):
    root: str
    dir: str
    picks: list[PickBody]


@router.post("/pre/by-person/plan")
def plan_add(request: Request, conn: Conn, body: PlanBody):
    index = _index(request, conn)
    picks = [Pick((p.root, p.rel), p.tier, p.mark, p.whole) for p in body.picks]
    added, changed = add_to_plan(conn, index, (body.root, body.dir), picks)
    return {"added": added, "changed": changed}


class FolderKeyBody(BaseModel):
    root: str
    rel: str


class RemoveBody(BaseModel):
    folders: list[FolderKeyBody]


@router.post("/pre/by-person/plan/remove")
def plan_remove(request: Request, conn: Conn, body: RemoveBody):
    if _running(request):
        return _err(409, "移している間は予定を変えられません")
    remove_from_plan(conn, [(f.root, f.rel) for f in body.folders])
    return {"ok": True}


@router.get("/pre/by-person/plan")
def plan_page(request: Request, conn: Conn):
    index = _index(request, conn)
    by: dict = {}
    for r in planned(conn).values():
        by.setdefault(r.person, []).append(r)
    people = []
    for person, rows in by.items():
        p = index.people.get(person)
        people.append({"name": p.name if p else person[1], "dest": p.dest if p else "",
                       "rows": [{"row": r, "path": _plan_path(index, r.folder)} for r in rows],
                       "n": sum(r.n for r in rows)})
    people.sort(key=lambda x: x["name"])
    return _page(request, conn, {"view": "plan", "people": people, "due": "", "last": request.app.state.bp_job.state})


def _plan_path(index, key) -> str:
    from pmm.lookup.view import _path

    return _path(index, key)


def _running(request: Request) -> bool:
    return request.app.state.bp_job.running


@router.post("/pre/by-person/plan/run")
def plan_run(request: Request, conn: Conn):
    """Start moving the plan on its own thread; the page follows it by /plan/progress."""
    from dataclasses import asdict

    st = request.app.state
    job = st.bp_job
    if not job.claim():
        return _err(409, "もう移しています")  # a second click gets this, not a second thread
    started = False
    try:
        status = st.snapshot_factory().check()
        if not status.ok:
            return _err(409, status.message)
        if not planned(conn):
            return _err(400, "予定がありません")

        def work(state: dict) -> None:
            conn = st.conn_factory()  # inside the job: a locked database is shown, never left running
            try:
                index = get_index(conn, st.settings)
                run_plan(conn, st.settings, index, st.snapshot_factory(), st.mover,
                         progress=lambda r: state.update(run=asdict(r)),
                         after=lambda bid: after_person_batch(conn, st.settings, bid))
            finally:
                conn.close()

        job.start(work, expected={SnapshotRequired: str, BatchBusy: lambda _e: BUSY_WORDS},
                  # the batches so far are in the history
                  unexpected=lambda e: f"止まりました: {e}。移動の履歴で確かめてください")
        started = True
        return {"started": True}
    finally:
        if not started:
            job.release()


@router.get("/pre/by-person/plan/progress")
def plan_progress(request: Request):
    return request.app.state.bp_job.state


# -- 見送る (2026-11-29) --------------------------------------------------------------------------------------


class SkipFolder(BaseModel):
    root: str
    rel: str
    mark: str = ""


class SkipBody(BaseModel):
    root: str
    dir: str
    folders: list[SkipFolder]


@router.post("/pre/by-person/skip")
def skip(request: Request, conn: Conn, body: SkipBody):
    if _running(request):
        return _err(409, "移している間は見送りを変えられません")
    index = _index(request, conn)
    done, changed = skip_folders(conn, index, (body.root, body.dir),
                                 [((f.root, f.rel), f.mark) for f in body.folders])
    return {"skipped": done, "changed": changed}


class UnskipBody(BaseModel):
    folders: list[SkipFolder]


@router.post("/pre/by-person/unskip")
def unskip(request: Request, conn: Conn, body: UnskipBody):
    unskip_folders(conn, [(f.root, f.rel) for f in body.folders])
    return {"ok": True}


@router.get("/pre/by-person/skipped")
def skipped_page(request: Request, conn: Conn):
    """The skipped folders still as they were (a changed one is back on the person's page)."""
    index = _index(request, conn)
    direct = direct_files(index)
    items = []
    for key, (person, mark, at) in skipped(conn).items():
        fids = direct.get(key)
        row = row_of(index, key, fids) if fids else None
        if row is None or row.mark != mark:
            continue
        p = index.people.get(person)
        items.append({"key": key, "path": row.path, "n": len(row.fids), "tier": row.tier,
                      "name": p.name if p else person[1], "at": at.replace("T", " ")[:16]})
    return _page(request, conn, {"view": "skipped", "items": items, "due": ""})
