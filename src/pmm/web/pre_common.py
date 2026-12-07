"""Pieces the Pre pages share (stage 2 tiles, stage 3 matches, the main people, scenes): words, the saved-answer
reply, picking the item to show, the bulk pages, and taking back one answer."""
from __future__ import annotations

import sqlite3

from fastapi.responses import JSONResponse
from pydantic import BaseModel

from pmm.lumps.pre_fresh import is_busy, try_refresh_pre
from pmm.people.pre_main import undo_main
from pmm.people.pre_people import undo_match
from pmm.web.common import BUSY, err
from pmm.web.pre_queues import answered_again

STALE = "候補が作り直されました。ページを読み直してください"
BULK_MAX = 100
NOT_BULK = "まとめて確定できる候補ではありません。1件ずつの画面で決めてください"
DECIDED = "もう決まっています"
PRE_VIEWS = (("single", "1件ずつ"), ("bulk", "まとめて"))


def saved(body: dict, fresh: bool) -> dict:
    """A saved answer's reply; `stale` when its lumps wait for the next refresh (the database was in use)."""
    return body if fresh else {**body, "stale": True}


def latest_run(conn: sqlite3.Connection) -> int | None:
    return conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]


def pick_candidate(queue: list, item: int | None, after: int | None, order: list[int], at: int | None = None):
    """The candidate to show: `item` when still open; else the first open one after `after` (in the order of all
    candidates, wrapping round); when `after` is gone (an older run), the one now at its place `at` (the last when
    the queue got shorter); else the first."""
    live = {q[0]: q for q in queue}
    if item in live:
        return live[item]
    if after is not None and after not in order and at is not None and queue:
        return queue[min(max(at, 0), len(queue) - 1)]
    if after is not None and after in order:
        i = order.index(after)
        for cid in order[i + 1:] + order[:i + 1]:
            if cid in live:
                return live[cid]
    return queue[0] if queue else None


# --- the bulk approval of stage 3 matches (routes_pre_match). The stage 2 bulk page is removed
# (spec 2026-11-23-pre-tiles 5.5) ---

def bulk_page_start(ids: list[int], from_: int | None, after: int | None) -> int:
    """Where a bulk page starts in `ids`: at `from_`, or just after `after` (the first page when neither is in it)."""
    if from_ in ids:
        return ids.index(from_)
    if after in ids:
        return ids.index(after) + 1
    return 0


class BulkBody(BaseModel):
    run_id: int
    rows: list[int]


def bulk_busy(e: sqlite3.OperationalError, conn: sqlite3.Connection, settings, touched: set[int], done: list,
              failed: list, undo: list) -> JSONResponse:
    """A busy database stops a bulk request: what was saved so far comes with the 503 (its lumps follow when the
    database is free)."""
    if not is_busy(e):
        raise e
    try_refresh_pre(conn, settings, touched)
    return JSONResponse({"message": BUSY, "done": done, "failed": failed, "undo": undo}, status_code=503)


# --- taking back one answer of stage 3 or of the main people (routes_pre_match, routes_scene) ---

class UndoBody(BaseModel):
    rows: list[dict] = []
    replaced: list[dict] = []


def main_answered_again(conn: sqlite3.Connection, row: dict) -> bool:
    """The file was answered again (for other people) after this row was written."""
    mine = conn.execute("SELECT rowid FROM pre_main_links WHERE file_id=? AND people=?",
                        (int(row["file_id"]), str(row["people"]))).fetchone()
    if mine is None:
        return False  # gone or replaced: undo_main decides
    return conn.execute("SELECT 1 FROM pre_main_links WHERE file_id=? AND rowid>?",
                        (int(row["file_id"]), mine[0])).fetchone() is not None


def undo_answers(conn: sqlite3.Connection, settings, body: UndoBody, kind: str):
    """Take back one answer of stage 3 (`kind` "match": pre_person_links) or of the main people ("main":
    pre_main_links). An answer for the same Pre file given since (for these people or others) is kept: the later
    answer is the owner's."""
    again, undo = (answered_again, undo_match) if kind == "match" else (main_answered_again, undo_main)
    try:
        later = {int(r["file_id"]) for r in body.rows if again(conn, r)}
        rows = [r for r in body.rows if int(r["file_id"]) not in later]
        replaced = [r for r in body.replaced if int(r["file_id"]) not in later]
        skipped = sorted(later | set(undo(conn, rows, replaced)))
    except (KeyError, TypeError, ValueError):
        return err(400, "取り消す判断の形が正しくありません")
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return err(503, BUSY)
    return saved({"skipped": skipped}, try_refresh_pre(conn, settings, {int(r["file_id"]) for r in body.rows}))
