"""Stage 1b review: one proposal at a time (folder pairs, single files, mix-ins, folder kinds), decisions, undo,
the list of decisions, and face crops cut from the analysis thumbnails (the NAS is never read here)."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from pmm.people.decisions import (KIND_VERDICTS, Conflict, Persons, file_rejections, file_verdicts, record,
                                  replaced_by, restore, undo)
from pmm.people.face_crop import face_jpeg
from pmm.web.deps import Conn
from pmm.web.cards import (bulk_side as _bulk_side, file_card,
                           folder_card, folder_row as _folder_row, show_dir as _show)
from pmm.web.common import err as _err, is_busy, now as _now
from pmm.web.nav import nav_counts
from pmm.web.lumps_fresh import affected, people_folders, refresh_folders, subject_row
from pmm.web.people_lanes import (PEOPLE_LANE_LABELS, PEOPLE_LANES, SUB_LABELS, SUBS, bulk_candidates, bulk_ok,
                                  fixed_folders,
                                  latest_run, new_since, only_new, open_all, open_proposals, pick)
from pmm.web.paging import PAGE_SIZES, next_in_lap, page_size

router = APIRouter()

STALE = "提案が作り直されました。ページを読み直してください"
BUSY = "pmm people が提案を計算中です。終わってから、ページを読み直して決めてください"
VERDICTS = {"pairs": ("same", "different"), "files": ("same", "different"), "mix": ("member", "outsider", "move"),
            "kinds": KIND_VERDICTS}
KIND_LABELS = {"single": "1人のフォルダ", "multi": "複数人のフォルダ", "mixed": "寄せ集め", "few": "顔が少ない",
               "none": "顔なし"}


def _proposal(conn: sqlite3.Connection, pid: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT p.*, fa.root AS a_root, fa.rel_dir AS a_dir, fb.root AS b_root, fb.rel_dir AS b_dir"
        " FROM people_proposals p JOIN people_folders fa ON fa.id=p.a_folder_id"
        " LEFT JOIN people_folders fb ON fb.id=p.b_folder_id WHERE p.id=?", (pid,)).fetchone()


def _view(conn: sqlite3.Connection, p: sqlite3.Row) -> dict:
    persons = Persons.load(conn)
    a = (p["a_root"], p["a_dir"])
    b = (p["b_root"], p["b_dir"]) if p["b_root"] is not None else None
    v = {"id": p["id"], "run": p["run_id"], "lane": p["lane"], "sub": p["sub"], "score": p["score"],
         "n_matched": p["n_matched"], "n_reps": p["n_reps"], "person_level": bool(p["person_level"]),
         "matches": json.loads(p["matches"] or "[]")}
    if p["lane"] == "pairs":
        v["left"], v["right"] = folder_card(conn, a, persons), folder_card(conn, b, persons)
    elif p["lane"] == "files":
        v["file"], v["right"] = file_card(conn, p["file_id"]), folder_card(conn, b, persons)
    elif p["lane"] == "mix":  # a person named (b): the file's own folder is on the file card
        v["file"], v["right"] = file_card(conn, p["file_id"]), folder_card(conn, b or a, persons)
        v["target"] = b is not None
    else:
        v["left"] = folder_card(conn, a, persons, spread=True)
        v["kind_label"] = KIND_LABELS.get(v["left"].get("kind"), "")
    return v


BULK_LANES = ("pairs", "files")
BULK_PAGE = 100
PEOPLE_VIEWS = (("single", "1件ずつ"), ("bulk", "まとめて"))


def _bulk_start(conn: sqlite3.Connection, ids: list[int], from_: int | None, after: int | None) -> int:
    """Where a bulk page starts: at `from_`, or just after `after`, by its place in the order (score, then id), so
    a row decided since (and gone from `ids`) still marks the place. Rows before it are not shown again."""
    mark = from_ if from_ is not None else after
    if mark is None:
        return 0
    row = conn.execute("SELECT score FROM people_proposals WHERE id=?", (mark,)).fetchone()
    if row is None or row[0] is None:
        return 0
    key = (-row[0], mark)
    scores = dict(conn.execute(f"SELECT id, score FROM people_proposals WHERE id IN ({','.join('?' * len(ids))})",
                               ids).fetchall()) if ids else {}
    for i, pid in enumerate(ids):
        k = (-scores[pid], pid)
        if k > key or (from_ is not None and k == key):
            return i
    return len(ids)


def _bulk_page(request: Request, conn: sqlite3.Connection, lane: str, new: bool, from_: int | None, after: int | None):
    people = request.app.state.settings.people
    rows = all_rows = open_all(conn)
    since = new_since(conn)
    new = bool(new and since)
    if new:
        rows = only_new(conn, rows, since)
    ids = bulk_candidates(conn, people, lane, rows)
    start = _bulk_start(conn, ids, from_, after)
    page = ids[start:start + BULK_PAGE]
    persons = Persons.load(conn)
    items = []
    for pid in page:
        p = _proposal(conn, pid)
        it = {"id": pid, "score": p["score"], "n_matched": p["n_matched"], "n_reps": p["n_reps"],
              "right": _bulk_side(conn, (p["b_root"], p["b_dir"]), persons)}
        if lane == "pairs":
            it["left"] = _bulk_side(conn, (p["a_root"], p["a_dir"]), persons)
        else:
            it["file"] = file_card(conn, p["file_id"])
        items.append(it)
    ctx = {
        "token": request.app.state.token, "section": "people", "people_lane": lane, "sub": "normal",
        "lane_label": PEOPLE_LANE_LABELS[lane], "labels": PEOPLE_LANE_LABELS, "items": items, "total": len(ids),
        "first_pos": start + 1, "after_page": len(ids) - start - len(page), "run": latest_run(conn),
        "min_score": people.bulk_min_score, "min_matched": people.bulk_min_matched, "since": since, "new": new,
        "view": "bulk", "views": PEOPLE_VIEWS, "nav": nav_counts(conn, all_rows),
    }
    return request.app.state.templates.TemplateResponse(request, "people_bulk.html", ctx)


@router.get("/people")
def people_page(request: Request, conn: Conn, lane: str = "pairs", sub: str | None = None, item: int | None = None,
                after: int | None = None, lap: int | None = None, new: bool = False, view: str | None = None,
                from_: int | None = Query(None, alias="from")):
    if lane not in PEOPLE_LANES:
        lane = "pairs"
    if view is not None and (view not in dict(PEOPLE_VIEWS) or (view == "bulk" and lane not in BULK_LANES)):
        return _err(400, f"「{PEOPLE_LANE_LABELS[lane]}」では {view!r} の表示は選べません")
    shown = "single"
    if item is None and sub is None and lane in BULK_LANES:  # a named proposal or sub-lane is one at a time
        shown = next((v for v in (view, request.cookies.get(f"pmm_people_view_{lane}")) if v in dict(PEOPLE_VIEWS)),
                     "single")
    if shown == "bulk":
        resp = _bulk_page(request, conn, lane, new, from_, after)
    else:
        resp = _single_page(request, conn, lane, sub, item, after, lap, new)
    if view is not None and resp.status_code == 200:
        resp.set_cookie(f"pmm_people_view_{lane}", view, samesite="strict", path="/", max_age=365 * 24 * 3600)
    return resp


def _single_page(request: Request, conn: sqlite3.Connection, lane: str, sub: str | None, item: int | None, after: int | None,
                 lap: int | None, new: bool):
    run = latest_run(conn)
    rows = all_rows = open_all(conn)
    since = new_since(conn) if lane in ("pairs", "files") else None
    new = bool(new and since)
    if new:
        rows = only_new(conn, rows, since)
    subs = {s: len(pick(rows, lane, s)) for s in SUBS} if lane in ("pairs", "files") else {}
    if lane in ("pairs", "files"):
        if sub not in SUBS:
            sub = "normal" if subs["normal"] or not subs["attention"] else "attention"
    else:
        sub = None
    ids = pick(rows, lane, sub)
    lap_done = False
    if item is not None and item in ids:
        cur = item
    elif after is not None and ids:
        cur = next_in_lap(ids, after, lap)
        lap_done = cur is None
    else:
        cur = ids[0] if ids else None
    view = _view(conn, _proposal(conn, cur)) if cur is not None else None
    ctx = {
        "token": request.app.state.token, "section": "people", "people_lane": lane, "sub": sub, "subs": subs,
        "sub_labels": SUB_LABELS, "lane_label": PEOPLE_LANE_LABELS[lane], "labels": PEOPLE_LANE_LABELS,
        "never": run is None, "p": view, "pos": ids.index(cur) + 1 if cur in ids else 0, "total": len(ids),
        "lap": lap if lap is not None else cur, "lap_done": lap_done, "nav": nav_counts(conn, all_rows),
        "since": since, "new": new, "view": "single", "views": PEOPLE_VIEWS if lane in BULK_LANES else None,
    }
    resp = request.app.state.templates.TemplateResponse(request, "people.html", ctx)
    resp.set_cookie("pmm_people_lane", lane, samesite="strict", path="/")
    return resp


class DecideBody(BaseModel):
    proposal_id: int
    run_id: int
    verdict: str


def _subject(conn: sqlite3.Connection, p: sqlite3.Row, verdict: str = "") -> dict:
    """What a decision on proposal `p` is about, as record() takes it (with the file's fingerprint)."""
    lane = p["lane"]
    a = (p["a_root"], p["a_dir"])
    b = (p["b_root"], p["b_dir"]) if p["b_root"] is not None else None
    if lane == "pairs":
        subject = {"kind": "pair", "a": a, "b": b}
    elif lane == "files":
        subject = {"kind": "file", "a": b, "file_id": p["file_id"]}
    elif lane == "mix" and verdict == "move":  # to the person named: the file's "same" to that folder
        subject = {"kind": "file", "a": b, "file_id": p["file_id"]}
    elif lane == "mix":
        subject = {"kind": "mix", "a": a, "file_id": p["file_id"]}
    else:
        subject = {"kind": "kind", "a": a}
    if "file_id" in subject:
        subject["file_fp"] = conn.execute("SELECT fp FROM files WHERE id=?", (p["file_id"],)).fetchone()[0]
    return subject


@router.post("/people/decide")
def decide(request: Request, conn: Conn, body: DecideBody):
    p = _proposal(conn, body.proposal_id)
    if p is None or p["run_id"] != body.run_id or latest_run(conn) != body.run_id:
        return _err(409, STALE)
    lane = p["lane"]
    if body.verdict not in VERDICTS[lane] or (body.verdict == "move" and p["b_root"] is None):
        return _err(400, "この提案には使えない判断です")
    subject = _subject(conn, p, body.verdict)
    verdict = "same" if body.verdict == "move" else body.verdict
    touched = affected(conn, subject_row(subject))  # before: a pair's people as they are now
    lookup = {k: v for k, v in subject.items() if k != "file_fp"}
    replaced = replaced_by(conn, verdict=verdict, **lookup)  # for undo (Z) to put them back
    try:
        did = record(conn, verdict=verdict, score=p["score"], person_level=bool(p["person_level"]),
                     now=_now(), **subject)
    except Conflict as e:
        return _err(409, str(e))
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    also = []
    if lane == "mix" and body.verdict == "outsider" and p["b_root"] is not None:
        # "neither": not the person named either, so that person is not proposed for this file again
        other = {"kind": "file", "a": (p["b_root"], p["b_dir"]), "file_id": p["file_id"]}
        gone = replaced_by(conn, verdict="different", **other)
        extra = record(conn, verdict="different", score=p["score"], now=_now(), file_fp=subject.get("file_fp"),
                       **other)
        also.append({"id": extra, "replaced": gone})
    refresh_folders(conn, request.app.state.settings, touched | affected(conn, subject_row(subject)))
    ids = open_proposals(conn, lane, p["sub"] if lane in ("pairs", "files") else None)
    return {"decision_id": did, "replaced": replaced, "also": also, "next": next_in_lap(ids, p["id"], None)}


BULK_MAX = 100
NOT_BULK = "まとめて確定できる提案ではありません。1件ずつの画面で決めてください"
DECIDED = "もう決まっています"
JOINED = "ほかの判断ですでに同じ人になりました"
APART = "この2つの人物は、前に別の人と決めています。判断の一覧で確かめてください"


class BulkDecideBody(BaseModel):
    run_id: int
    proposal_ids: list[int]


@router.post("/people/decide-bulk")
def decide_bulk(request: Request, conn: Conn, body: BulkDecideBody):
    """Accept many near-1.00 proposals as "same", in the order sent. Each is checked again first (it may have been
    decided, or joined by an earlier row of this very request); a row that cannot be saved is reported and the rest
    go on. A busy database stops the request: what was saved so far is returned with the 503."""
    if not 1 <= len(body.proposal_ids) <= BULK_MAX:
        return _err(400, f"1回に確定できるのは 1〜{BULK_MAX} 件です")
    people = request.app.state.settings.people
    if latest_run(conn) != body.run_id:
        return _err(409, STALE)
    fixed = fixed_folders(conn)
    decided, failed = [], []
    touched: set = set()
    # read once, then kept up to date in memory as rows are saved (people only join here, never split)
    persons = Persons.load(conn)
    files_done = set(file_verdicts(conn))
    rejections = file_rejections(conn)
    open_of: dict[str, set[int]] = {}  # lane -> proposals open when the request came
    keys: set = set()  # people of the pairs decided, before and after each join: their folders, once at the end

    def still_open(p) -> bool:
        if p["id"] not in open_of[p["lane"]]:
            return False
        if p["lane"] == "pairs":
            pa, pb = persons.person_of((p["a_root"], p["a_dir"])), persons.person_of((p["b_root"], p["b_dir"]))
            return pa != pb and not persons.different(pa, pb)
        pb = persons.person_of((p["b_root"], p["b_dir"]))
        return p["file_id"] not in files_done and all(
            persons.person_of(f) != pb for f in rejections.get(p["file_id"], ()))

    for pid in body.proposal_ids:
        try:
            p = _proposal(conn, pid)
            if p is None or p["run_id"] != body.run_id:
                failed.append({"proposal_id": pid, "message": STALE})
                continue
            if not bulk_ok(p, people, fixed):
                failed.append({"proposal_id": pid, "message": NOT_BULK})
                continue
            if p["lane"] not in open_of:
                open_of[p["lane"]] = set(open_proposals(conn, p["lane"]))
            if not still_open(p):
                message = DECIDED
                if p["lane"] == "pairs":
                    pa, pb = persons.person_of((p["a_root"], p["a_dir"])), persons.person_of((p["b_root"], p["b_dir"]))
                    own = replaced_by(conn, kind="pair", a=(p["a_root"], p["a_dir"]), b=(p["b_root"], p["b_dir"]),
                                      verdict="same")  # a decision on this very pair
                    if own:
                        message = DECIDED
                    elif pa == pb:
                        message = JOINED
                    elif persons.different(pa, pb):
                        message = APART
                failed.append({"proposal_id": pid, "message": message})
                continue
            subject = _subject(conn, p)
            a, b = (p["a_root"], p["a_dir"]), (p["b_root"], p["b_dir"])
            if p["lane"] == "pairs":  # a pair's folders follow its people: the ones before the join count too
                keys |= {persons.person_of(a), persons.person_of(b)}
            replaced = replaced_by(conn, verdict="same", **{k: v for k, v in subject.items() if k != "file_fp"})
            try:
                did = record(conn, verdict="same", score=p["score"], person_level=bool(p["person_level"]),
                             now=_now(), persons=persons if p["lane"] == "pairs" else None, **subject)
            except Conflict as e:
                failed.append({"proposal_id": pid, "message": str(e)})
                continue
            decided.append({"proposal_id": pid, "decision_id": did, "replaced": replaced})
            if p["lane"] == "pairs":
                persons.join(a, b)
                keys.add(persons.person_of(a))
            else:
                files_done.add(p["file_id"])
                touched |= affected(conn, subject_row(subject))
        except sqlite3.OperationalError as e:  # the database is busy: stop, and say what was saved already
            if not is_busy(e):
                raise
            return JSONResponse({"message": BUSY, "decided": decided, "failed": failed}, status_code=503)
    if keys:
        touched |= people_folders(conn, persons, keys)
    refresh_folders(conn, request.app.state.settings, touched)
    return {"decided": decided, "failed": failed}


class RestoreBody(BaseModel):
    rows: list[dict]


@router.post("/people/decisions/restore")
def restore_decisions(request: Request, conn: Conn, body: RestoreBody):
    """Undo of a decision that replaced earlier ones: the page sends back the rows the decision replaced."""
    touched: set = set()
    for row in body.rows:
        try:
            touched |= affected(conn, row)
            restore(conn, row)
            touched |= affected(conn, row)
        except (KeyError, TypeError, ValueError):
            return _err(400, "元に戻す判断の形が正しくありません")
        except Conflict as e:
            return _err(409, str(e))
    refresh_folders(conn, request.app.state.settings, touched)
    return {"restored": len(body.rows)}


@router.post("/people/decisions/{decision_id}/undo")
def undo_decision(request: Request, conn: Conn, decision_id: int):
    row = conn.execute("SELECT * FROM people_decisions WHERE id=?", (decision_id,)).fetchone()
    touched = affected(conn, dict(row)) if row is not None else set()
    try:
        gone = undo(conn, decision_id)
    except Conflict as e:
        return _err(409, str(e))
    if gone is None:
        return _err(404, "この判断はもうありません")
    refresh_folders(conn, request.app.state.settings, touched | affected(conn, gone))
    return {"undone": True}


@router.get("/people/face/{face_id}")
def face_crop(request: Request, conn: Conn, face_id: int):
    data = face_jpeg(conn, request.app.state.settings.data_dir, face_id)
    if data is None:
        return _err(404, "not found")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


DECISION_KIND = {"pairs": "pair", "files": "file", "mix": "mix", "kinds": "kind"}
VERDICT_LABELS = {"same": "同じ人", "different": "別の人", "member": "このフォルダの人", "outsider": "別人（外す）",
                  "single": "1人のフォルダ", "multi": "複数人のフォルダ", "mixed": "寄せ集め"}


def _side(conn: sqlite3.Connection, key) -> dict:
    row = _folder_row(conn, key)
    faces = [] if row is None else [r[0] for r in conn.execute(
        "SELECT face_id FROM people_reps WHERE folder_id=? ORDER BY face_id LIMIT 2", (row["id"],))]
    return {"root": key[0], "dir": _show(key[1]), "missing": row is None, "faces": faces}


def _decision_row(conn: sqlite3.Connection, d: sqlite3.Row) -> dict:
    out = {"id": d["id"], "kind": d["kind"], "verdict": VERDICT_LABELS.get(d["verdict"], d["verdict"]),
           "same_pair": d["kind"] == "pair" and d["verdict"] == "same", "score": d["score"],
           "when": d["decided_at"].replace("T", " ")[:16], "a": _side(conn, (d["a_root"], d["a_dir"])), "file": None}
    if d["kind"] == "pair":
        out["b"] = _side(conn, (d["b_root"], d["b_dir"]))
    if d["file_id"]:
        f = conn.execute("SELECT root, rel_path FROM files WHERE id=?", (d["file_id"],)).fetchone()
        if f is not None:
            folder, _, name = f["rel_path"].replace("/", "\\").rpartition("\\")
            out["file"] = {"id": d["file_id"], "root": f["root"], "dir": _show(folder), "name": name}
    return out


@router.get("/people/decisions")
def decisions_page(request: Request, conn: Conn, lane: str = "pairs", start: int = 0, size: int | None = None):

    if lane not in PEOPLE_LANES:
        lane = "pairs"
    if size is not None and size not in PAGE_SIZES:
        return _err(400, f"1ページの件数は {"・".join(map(str, PAGE_SIZES))} から選んでください")
    asked, size = size, page_size(size, request.cookies.get("pmm_page_size"))
    start = max(0, start)
    kind = DECISION_KIND[lane]
    by_kind = dict(conn.execute("SELECT kind, COUNT(*) FROM people_decisions GROUP BY kind").fetchall())
    counts = {ln: by_kind.get(k, 0) for ln, k in DECISION_KIND.items()}
    total = by_kind.get(kind, 0)
    rows = [_decision_row(conn, d) for d in conn.execute(
        "SELECT * FROM people_decisions WHERE kind=? ORDER BY decided_at DESC, id DESC LIMIT ? OFFSET ?",
        (kind, size, start))]
    ctx = {"token": request.app.state.token, "section": "people-decisions", "list_lane": lane, "rows": rows,
           "total": total, "start": start, "size": size, "sizes": PAGE_SIZES, "counts": counts,
           "labels": PEOPLE_LANE_LABELS,
           "nav": nav_counts(conn)}
    resp = request.app.state.templates.TemplateResponse(request, "people_decisions.html", ctx)
    if asked is not None:  # this browser's choice, kept for next time
        resp.set_cookie("pmm_page_size", str(asked), samesite="strict", path="/", max_age=365 * 24 * 3600)
    return resp


@router.get("/people/decisions/{decision_id}/split")
def decision_split(request: Request, conn: Conn, decision_id: int):
    from pmm.people.decisions import split_preview

    s = split_preview(conn, decision_id)
    return {"split": list(s) if s else None}
