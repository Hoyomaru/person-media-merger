from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Request

from pmm.menu.items import item_for
from pmm.next_step import next_step, progress, screen_name
from pmm.web import home_steps
from pmm.web.deps import Conn
from pmm.web.nav import nav_counts_now
from pmm.web.accuracy import latest_accuracy

router = APIRouter()

LEDGER_ROWS = 10


def _day(created_at: str | None) -> str:
    try:
        d = datetime.fromisoformat(created_at or "")
    except ValueError:
        return created_at or ""
    return f"{d.month}月{d.day}日"


def _acc_line(acc: dict | None) -> dict | None:
    """Spec 2026-12-03-lookup-accuracy 4.4: the change written with a real minus sign."""
    if acc is None:
        return None
    c = acc["change"]
    return {**acc, "change_text": None if c is None else f"{'−' if c < 0 else '+'}{abs(c):.1f}"}


@router.get("/nav/counts")
def nav_counts_json(request: Request, conn: Conn):
    """The sidebar's counts for a page that was sent without them (nav.js fills them in). Counting here also
    remembers them, so the next page has them inline."""
    nav = nav_counts_now(conn, request.app.state.settings)
    return {"lanes": nav["lanes"], "unmoved": nav["unmoved"], "people": nav["people"], "scene": nav["scene"]}


@router.api_route("/", methods=["GET", "HEAD"])
def home(request: Request, conn: Conn):
    # the home page shows the counts themselves: count, and remember them
    nav = nav_counts_now(conn, request.app.state.settings)
    unmoved = nav["unmoved_detail"]
    ledger = [{**dict(b), "day": _day(b["created_at"]), "files": b["files"]} for b in conn.execute(
        "SELECT b.id, b.kind, b.state, b.created_at, (SELECT COUNT(*) FROM move_ops o WHERE o.batch_id=b.id) AS files"
        " FROM batches b ORDER BY b.created_at DESC, b.id DESC LIMIT ?", (LEDGER_ROWS,))]
    # spec 2026-11-23-next-step 5.3: the one next step and the five stages of the lumps work
    counts = home_steps.full_counts(conn, request.app.state.settings, nav)
    step = next_step(counts)
    item = item_for(step.target) if step.kind == "menu" else None
    ctx = {
        "token": request.app.state.token, "section": "home", "unmoved": unmoved, "ledger": ledger, "nav": nav,
        "step": step, "rows": progress(counts, step), "item": item, "screen": screen_name(step.target),
        "acc": _acc_line(latest_accuracy(conn)),
    }
    return request.app.state.templates.TemplateResponse(request, "home.html", ctx)

