"""What a move to a person left in Pre (spec 2026-12-06-pre-leftovers 5.3): each Pre folder some files went from,
with its files left that no person has, offered to where the rest went. The ticked ones move in the background
(one batch per place, undone from the move history); skipped folders stay off the page until their files change.
Reads the lookup index (web.lookup_cache) and the move history; the NAS only when moving."""
from __future__ import annotations

from fastapi import APIRouter, Request
from pydantic import BaseModel

from pmm.lookup.leftovers import (LeftPick, leftovers, run_leftovers, skip_leftovers, skipped_leftovers,
                                  unskip_leftovers)
from pmm.lookup.window import DUE_WORDS
from pmm.web.common import err as _err
from pmm.web.deps import Conn
from pmm.web.lookup_cache import get_index
from pmm.web.nav import nav_counts
from pmm.web.refresh import start_person_moves

router = APIRouter()

def _page(request: Request, conn, ctx: dict):
    ctx = {"token": request.app.state.token, "section": "pre-leftovers", "nav": nav_counts(conn),
           "running": request.app.state.leftover_job.running, **ctx}
    return request.app.state.templates.TemplateResponse(request, "pre_leftovers.html", ctx)


@router.get("/pre/leftovers")
def leftovers_page(request: Request, conn: Conn):
    st = request.app.state
    index = get_index(conn, st.settings)
    rows = leftovers(conn, st.settings, index, skipped_leftovers(conn))
    return _page(request, conn, {"view": "list", "rows": rows,
                                 "total": (len(rows), sum(len(r.files) for r in rows)),
                                 "n_skipped": conn.execute("SELECT COUNT(*) FROM leftover_skips").fetchone()[0],
                                 "due": DUE_WORDS.get(index.due or "", "")})


@router.get("/pre/leftovers/skipped")
def skipped_page(request: Request, conn: Conn):
    """The skipped folders still as they were (one whose files changed is back on the page)."""
    st = request.app.state
    skips = skipped_leftovers(conn)
    rows = [r for r in leftovers(conn, st.settings, get_index(conn, st.settings)) if skips.get(r.key) == r.mark]
    return _page(request, conn, {"view": "skipped", "rows": rows, "due": ""})


class PickBody(BaseModel):
    root: str
    rel: str
    mark: str
    dest: str
    fids: list[int]


class RunBody(BaseModel):
    picks: list[PickBody]


@router.post("/pre/leftovers/run")
def run(request: Request, conn: Conn, body: RunBody):
    """Start moving the picks on their own thread; the page follows it by /progress."""
    st = request.app.state
    if not body.picks:
        return _err(400, "移すものが選ばれていません")
    picks = [LeftPick((p.root, p.rel), p.mark, p.dest, tuple(p.fids)) for p in body.picks]
    return start_person_moves(st, st.leftover_job, lambda conn, index, snapshot, **kw: run_leftovers(
        conn, st.settings, index, picks, snapshot, st.mover, **kw))


@router.get("/pre/leftovers/progress")
def progress(request: Request):
    return request.app.state.leftover_job.state


class SkipFolder(BaseModel):
    root: str
    rel: str
    mark: str = ""


class SkipBody(BaseModel):
    folders: list[SkipFolder]


@router.post("/pre/leftovers/skip")
def skip(request: Request, conn: Conn, body: SkipBody):
    if request.app.state.leftover_job.running:
        return _err(409, "移している間は見送りを変えられません")
    return {"skipped": skip_leftovers(conn, [((f.root, f.rel), f.mark) for f in body.folders])}


@router.post("/pre/leftovers/unskip")
def unskip(request: Request, conn: Conn, body: SkipBody):
    unskip_leftovers(conn, [(f.root, f.rel) for f in body.folders])
    return {"ok": True}
