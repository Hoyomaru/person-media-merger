"""B for stage 3 (spec 2026-11-21-lumps-design 5.5, 7.2): which person is each Pre person? The Pre person on the
left, the most alike person (pmm pre's pre_match_candidates) on the right; one key answers and moves on. Every
answer is the owner's fact about the head file (pre_person_links), and the Pre lumps follow it at once.

Also /pre/main: who is mainly in a Pre file of two or more people (or a borderline one), asked once per set of
people with every file checked (the owner unchecks the wrong ones); a borderline file on its own
(pre_main_links)."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from pmm.db import rows_in
from pmm.lumps.pre_fresh import current_heads, head_of, try_refresh_pre
from pmm.people.decisions import Persons
from pmm.people.pre_main import keys_of, record_main
from pmm.people.pre_people import is_new_key, record_match
from pmm.people.source import folder_of
from pmm.web.deps import Conn
from pmm.web.nav import nav_counts
from pmm.web.cards import SAMPLES_SHOWN, card_name as _name, person_card as _person_card
from pmm.web.common import BUSY, err as _err, is_busy, now as _now
from pmm.web.pre_queues import (main_order as _main_order,
                                main_queue as _main_queue, match_queue as _queue)
from pmm.web.pre_common import (BULK_MAX, DECIDED, NOT_BULK, PRE_VIEWS, STALE, BulkBody, UndoBody, bulk_busy,
                                 bulk_page_start, latest_run, pick_candidate, saved, undo_answers)

router = APIRouter()

LEFT_SHOWN = 12


def _options(conn: sqlite3.Connection, head: int, members: list[int], rows: list[tuple]) -> list[tuple]:
    """The head's candidates less the people a member was said not to be since pmm pre."""
    no = {(r[0], r[1]) for r in rows_in(conn, "SELECT person_root, person_dir FROM pre_person_links"
                                         " WHERE verdict='different' AND file_id IN ({marks})", members)}
    return [r for r in rows if (r[2], r[3]) not in no]


def _pick(queue: list[int], item: int | None, after: int | None, at: int | None) -> int | None:
    """`item` when still waiting; after `after`: the next one (wrapping round), or when `after` was answered, the
    one now at its place `at` (the last when the queue got shorter); else the first."""
    if not queue:
        return None
    if item in queue:
        return item
    if after is not None:
        if after in queue:
            return queue[(queue.index(after) + 1) % len(queue)]
        if at is not None:
            return queue[min(max(at, 0), len(queue) - 1)]
    return queue[0]


@router.get("/pre/match")
def match_page(request: Request, conn: Conn, item: int | None = None, after: int | None = None, at: int | None = None,
               k: int = 0):
    settings = request.app.state.settings
    try_refresh_pre(conn, settings, set())  # lumps an answer could not bring up to date (database in use)
    run = latest_run(conn)
    queue, rows, heads = _queue(conn, settings, run) if run is not None else ([], {}, {})
    head = _pick(queue, item, after, at)
    m = None
    if head is not None:
        members = sorted(f for f, h in heads.items() if h == head)
        options = _options(conn, head, members, rows.get(head, []))
        k = min(max(k, 0), len(options))
        m = {"head": head, "run": run, "n": len(members), "members": members[:LEFT_SHOWN], "k": k,
             "n_options": len(options), "via_dup": any(r[7] for r in options),
             "via_scene": any(r[8] for r in options)}
        if k < len(options):
            _, _, proot, pdir, score, n_matched, n_reps, via, via_scene = options[k]
            m["c"] = {"key": f"{proot}|{pdir}", "root": proot, "dir": pdir, "score": score,
                      "n_matched": n_matched, "n_reps": n_reps, "via_dup": bool(via), "via_scene": bool(via_scene),
                      "card": _person_card(conn, (proot, pdir), Persons.load(conn), heads)}
    ctx = {"token": request.app.state.token, "section": "pre-match", "never": run is None, "m": m,
           "pos": (queue.index(head) + 1) if head is not None else 0, "total": len(queue),
           "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "pre_match.html", ctx)


class DecideBody(BaseModel):
    run_id: int
    head: int
    verdict: str
    person_root: str = ""
    person_dir: str = ""


@router.post("/pre/match/decide")
def match_decide(request: Request, conn: Conn, body: DecideBody):
    if body.verdict not in ("same", "different", "new"):
        return _err(400, "答えの形が正しくありません")
    settings = request.app.state.settings
    if latest_run(conn) != body.run_id:
        return _err(409, STALE)
    rows = conn.execute("SELECT person_root, person_dir FROM pre_match_candidates WHERE run_id=? AND head_file_id=?",
                        (body.run_id, body.head)).fetchall()
    if not rows or head_of(conn, settings, body.head) != body.head:
        return _err(409, STALE)
    person = None
    if body.verdict != "new":
        person = (body.person_root, body.person_dir)
        if person not in {(r[0], r[1]) for r in rows}:
            return _err(409, STALE)
    try:
        done = record_match(conn, body.head, body.verdict, person, _now())
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    # the Pre lumps follow at once; a busy database leaves them for the next refresh, the answer stands
    return saved({"undo": done}, try_refresh_pre(conn, settings, {body.head}))


@router.post("/pre/match/undo")
def match_undo(request: Request, conn: Conn, body: UndoBody):
    """Take back one answer (undo_answers)."""
    return undo_answers(conn, request.app.state.settings, body, "match")


# --- who is mainly in a Pre file of two or more people (or a borderline one): asked by the people in it ---

MAIN_NOTICE = "人物の照合のあとは pmm pre で作り直すと候補が増えます"


def _main_files(conn: sqlite3.Connection, cid: int, open_files: list[int], names: dict[tuple, str]) -> list[dict]:
    """The open files of a candidate to show, each with its people's ratios."""
    ratios = {r[0]: r[1] for r in conn.execute(
        "SELECT file_id, ratios FROM pre_main_candidate_files WHERE candidate_id=?", (cid,))}
    out = []
    for i in range(0, len(open_files), 900):
        chunk = open_files[i:i + 900]
        for fid, root, rel, kind in conn.execute(
                f"SELECT id, root, rel_path, kind FROM files WHERE id IN ({','.join('?' * len(chunk))}) ORDER BY id",
                chunk):
            try:
                parts = [(names.get((r, d), d), float(q)) for r, d, q in json.loads(ratios.get(fid) or "[]")]
            except (TypeError, ValueError):
                parts = []
            out.append({"file_id": fid, "root": root, "rel_dir": folder_of(rel), "kind": kind,
                        "name": rel.replace("/", "\\").rsplit("\\", 1)[-1],
                        "note": "・".join(f"{n} {q:.2f}" for n, q in parts)})
    return out


def _question(names: list[str], n: int) -> str:
    if len(names) == 1:
        return f"この {n:,} 件は {names[0]}？"
    return f"この {n:,} 件は、{' と '.join(names)} の{len(names)}人組？"


def _main_notice(conn: sqlite3.Connection) -> bool:
    """A match answer was given after the latest pmm pre: the main-people candidates are out of date."""
    last = conn.execute("SELECT MAX(decided_at) FROM pre_person_links").fetchone()[0]
    run = conn.execute("SELECT created_at FROM pre_runs ORDER BY id DESC LIMIT 1").fetchone()
    return last is not None and run is not None and str(last) > str(run[0])


@router.get("/pre/main")
def main_page(request: Request, conn: Conn, item: int | None = None, after: int | None = None):
    settings = request.app.state.settings
    try_refresh_pre(conn, settings, set())  # lumps an answer could not bring up to date (database in use)
    run = latest_run(conn)
    order, info, open_files = _main_queue(conn, run) if run is not None else ([], {}, {})
    q = pick_candidate([(cid,) for cid in order], item, after, _main_order(info))
    c = None
    if q is not None:
        cid = q[0]
        people, borderline, _ = info[cid]
        keys = keys_of(people)
        persons = Persons.load(conn)
        heads = current_heads(conn, settings) if any(is_new_key(k) for k in keys) else {}
        cards = [_person_card(conn, k, persons, heads) for k in keys]
        names = [_name(card) for card in cards]
        files = _main_files(conn, cid, open_files[cid], dict(zip(keys, names, strict=True)))
        c = {"id": cid, "run": run, "borderline": bool(borderline), "people": cards,
             "question": _question(names, len(files)), "files": files}
    ctx = {"token": request.app.state.token, "section": "pre-main", "never": run is None, "c": c,
           "pos": (order.index(c["id"]) + 1) if c else 0, "total": len(order),
           "notice": MAIN_NOTICE if _main_notice(conn) else None, "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "pre_main.html", ctx)


class MainDecideBody(BaseModel):
    candidate_id: int
    run_id: int
    same: list[int] = []
    different: list[int] = []


@router.post("/pre/main/decide")
def main_decide(request: Request, conn: Conn, body: MainDecideBody):
    if set(body.same) & set(body.different):
        return _err(400, "同じファイルが両方に入っています")
    if not body.same and not body.different:
        return _err(400, "ファイルがありません")
    settings = request.app.state.settings
    row = conn.execute("SELECT run_id FROM pre_main_candidates WHERE id=?", (body.candidate_id,)).fetchone()
    if row is None or row[0] != body.run_id or latest_run(conn) != body.run_id:
        return _err(409, STALE)
    _, info, open_files = _main_queue(conn, body.run_id)
    if not set(body.same) | set(body.different) <= set(open_files.get(body.candidate_id, [])):
        return _err(409, STALE)
    try:
        done = record_main(conn, body.same, body.different, keys_of(info[body.candidate_id][0]), _now())
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    # the Pre lumps follow at once; a busy database leaves them for the next refresh, the answer stands
    return saved({"undo": done}, try_refresh_pre(conn, settings, {*body.same, *body.different}))


@router.post("/pre/main/undo")
def main_undo(request: Request, conn: Conn, body: UndoBody):
    """Take back one answer (undo_answers)."""
    return undo_answers(conn, request.app.state.settings, body, "main")


# --- bulk approval of near-certain matches (the shape of /people/decide-bulk) ---


def _bulk_matches(conn: sqlite3.Connection, settings, run: int) -> tuple[list[tuple], dict[int, int]]:
    """Pre people waiting for a person whose first candidate (rank 0, not ruled out since) is near-certain: score
    >= [people] bulk_min_score, n_matched >= bulk_min_matched, not through a duplicate or a scene. The highest score first.
    Also member -> head."""
    people = settings.people
    queue, rows, heads = _queue(conn, settings, run)
    members: dict[int, list[int]] = {}
    for f, h in heads.items():
        members.setdefault(h, []).append(f)
    out = []
    for head in queue:
        first = rows[head][0]
        if first[1] != 0 or first[7] or first[8] or first[4] is None or first[4] < people.bulk_min_score \
                or (first[5] or 0) < people.bulk_min_matched:
            continue
        if first not in _options(conn, head, sorted(members.get(head, [head])), [first]):
            continue  # a member was said not to be this person since pmm pre
        out.append(first)
    out.sort(key=lambda r: (-r[4], r[0]))
    return out, heads


def _bulk_person(conn: sqlite3.Connection, key: tuple[str, str], persons: Persons, heads: dict[int, int]) -> dict:
    """A bulk row's person: where it is, how many folders it has, and up to 4 representative faces."""
    if is_new_key(key):
        card = _person_card(conn, key, persons, heads)
        return {"root": card["root"], "dir": card["dir"], "folders": 1, "faces": card["faces"][:4]}
    from pmm.web.cards import bulk_side as _bulk_side

    return _bulk_side(conn, key, persons)


@router.get("/pre/match/bulk")
def match_bulk_page(request: Request, conn: Conn, after: int | None = None, from_: int | None = Query(None, alias="from")):
    settings = request.app.state.settings
    try_refresh_pre(conn, settings, set())
    run = latest_run(conn)
    rows, heads = _bulk_matches(conn, settings, run) if run is not None else ([], {})
    ids = [r[0] for r in rows]
    start = bulk_page_start(ids, from_, after)
    persons = Persons.load(conn)
    items = []
    members_of: dict[int, list[int]] = {}  # head -> its files, built once (not one pass of heads per row)
    for f, h in sorted(heads.items()):
        members_of.setdefault(h, []).append(f)
    for head, _, proot, pdir, score, n_matched, n_reps, _, _ in rows[start:start + BULK_MAX]:
        members = members_of.get(head) or [head]
        items.append({"id": head, "score": score, "n_matched": n_matched, "n_reps": n_reps, "n": len(members),
                      "samples": members[:SAMPLES_SHOWN],
                      "right": _bulk_person(conn, (proot, pdir), persons, heads)})
    ctx = {"token": request.app.state.token, "section": "pre-match", "kind": "match", "base": "/pre/match",
           "what": "Pre の照合", "never": run is None, "run": run,
           "items": items, "total": len(ids), "first_pos": start + 1,
           "after_page": len(ids) - start - len(items), "min_score": settings.people.bulk_min_score,
           "min_matched": settings.people.bulk_min_matched, "view": "bulk", "views": PRE_VIEWS,
           "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "pre_bulk.html", ctx)


@router.post("/pre/match/decide-bulk")
def match_decide_bulk(request: Request, conn: Conn, body: BulkBody):
    """Say "the same person" for many near-certain matches, each about its head file and its first candidate.
    Each row is checked again first; a row that cannot be saved is reported and the rest go on."""
    if not 1 <= len(body.rows) <= BULK_MAX:
        return _err(400, f"1回に確定できるのは 1〜{BULK_MAX} 件です")
    settings = request.app.state.settings
    if latest_run(conn) != body.run_id:
        return _err(409, STALE)
    listed = {r[0]: r for r in _bulk_matches(conn, settings, body.run_id)[0]}
    known = {r[0] for r in conn.execute("SELECT DISTINCT head_file_id FROM pre_match_candidates WHERE run_id=?",
                                        (body.run_id,))}
    persons = Persons.load(conn)
    done, failed, undo = [], [], []
    for head in body.rows:
        if head not in known:
            failed.append({"id": head, "message": STALE})
            continue
        if head not in listed or head in done:
            answered = head in done or conn.execute(
                "SELECT 1 FROM pre_person_links WHERE file_id=? AND verdict != 'different'", (head,)).fetchone()
            failed.append({"id": head, "message": DECIDED if answered else NOT_BULK})
            continue
        r = listed[head]
        try:
            undo.append(record_match(conn, head, "same", (r[2], r[3]), _now(), persons=persons))
        except sqlite3.OperationalError as e:
            return bulk_busy(e, conn, settings, set(done), done, failed, undo)
        done.append(head)
    return saved({"done": done, "failed": failed, "undo": undo}, try_refresh_pre(conn, settings, set(done)))
