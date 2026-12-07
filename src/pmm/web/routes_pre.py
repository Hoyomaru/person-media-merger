"""B for Pre (spec 2026-11-21-lumps-design 5.2, 5.4, 7.2; 2026-11-23-pre-tiles 5.2, 5.3): one question of tiles at a
time, each tile one group shown by one file; the owner unchecks the wrong tiles. Every answer is the owner's fact "file F is (not) the same person as anchor file A" (pre_links), so
pmm pre can rebuild the candidates without losing it."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Request
from pydantic import BaseModel

from pmm.lumps.pre_fresh import is_busy, try_refresh_pre
from pmm.people.pre_decisions import record_pre, undo_pre
from pmm.people.source import folder_of
from pmm.web.deps import Conn
from pmm.web.common import BUSY, err as _err, now as _now
from pmm.web.pre_common import STALE, latest_run, pick_candidate as _pick, saved
from pmm.web.nav import nav_counts

router = APIRouter()

SAMPLES = 6

OLD_RUN = "pmm pre をもう一度実行してください"

# questions in the order they are asked (pre-tiles 5.2), with a file still open against the question's anchor: no
# "same" yet, no "different" to that anchor
_QUEUE = (
    "SELECT q.id, q.anchor_file_id FROM pre_questions q JOIN pre_candidates c ON c.question_id=q.id"
    " JOIN pre_candidate_files f ON f.candidate_id=c.id"
    " WHERE q.run_id=? AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.verdict='same')"
    " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.anchor_file_id=q.anchor_file_id"
    " AND l.verdict='different') GROUP BY q.id ORDER BY q.n_files DESC, q.id")
# a question's tiles with their open files against the question's anchor
_TILE_FILES = (
    "SELECT c.id, c.rep_file_id, f.file_id, f.sim, x.rel_path, c.anchor_file_id FROM pre_candidates c"
    " JOIN pre_candidate_files f ON f.candidate_id=c.id JOIN files x ON x.id=f.file_id"
    " WHERE c.question_id=? AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.verdict='same')"
    " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.anchor_file_id=? AND l.verdict='different')"
    " ORDER BY c.tile_rank, c.id, f.sim DESC, f.file_id")


def _tiles(conn: sqlite3.Connection, qid: int, anchor: int) -> list[dict]:
    """The question's tiles that still have open files, in their order: {"candidate_id", "rep_file_id", "n_open",
    "folders", "files", "anchor"} (anchor: the tile's own ask's anchor). The representative is the one pmm pre chose while it is open, else the most alike open file.
    No face features are read."""
    out: dict[int, dict] = {}
    for cid, rep, fid, _sim, rel, own in conn.execute(_TILE_FILES, (qid, anchor)):
        t = out.setdefault(cid, {"candidate_id": cid, "rep": rep, "files": [], "dirs": set(), "anchor": own})
        t["files"].append(fid)
        t["dirs"].add(folder_of(rel))
    return [{"candidate_id": t["candidate_id"], "rep_file_id": t["rep"] if t["rep"] in t["files"] else t["files"][0],
             "n_open": len(t["files"]), "folders": len(t["dirs"]), "files": t["files"], "anchor": t["anchor"]}
            for t in out.values()]


def _approved(conn: sqlite3.Connection, anchor: int) -> tuple[int, list[int]]:
    """How many files are approved with the anchor, and a few of them (the latest first)."""
    n = conn.execute("SELECT COUNT(*) FROM pre_links WHERE anchor_file_id=? AND verdict='same'", (anchor,)).fetchone()[0]
    ids = [r[0] for r in conn.execute("SELECT file_id FROM pre_links WHERE anchor_file_id=? AND verdict='same'"
                                      " ORDER BY decided_at DESC, file_id LIMIT ?", (anchor, SAMPLES))]
    return n, ids


@router.get("/pre")
def pre_page(request: Request, conn: Conn, item: int | None = None, after: int | None = None, at: int | None = None):
    try_refresh_pre(conn, request.app.state.settings, set())  # lumps an answer could not bring up to date
    run = latest_run(conn)
    # a run made before the questions (v16) has candidates and no question: pmm pre must run again
    old = run is not None and conn.execute("SELECT 1 FROM pre_questions WHERE run_id=? LIMIT 1", (run,)).fetchone() \
        is None and conn.execute("SELECT 1 FROM pre_candidates WHERE run_id=? LIMIT 1", (run,)).fetchone() is not None
    queue = conn.execute(_QUEUE, (run,)).fetchall() if run is not None else []
    order = [r[0] for r in conn.execute("SELECT id FROM pre_questions WHERE run_id=? ORDER BY n_files DESC, id",
                                        (run,))] if run is not None else []
    q = _pick(queue, item, after, order, at)
    c = None
    if q is not None:
        qid, anchor = q
        tiles = _tiles(conn, qid, anchor)
        n_approved, samples = _approved(conn, anchor)
        if not samples:  # the anchor's own group: a few of its tile's open files, else the anchor (pre-tiles 5.2)
            own = next((t for t in tiles if t["anchor"] == anchor), None)
            samples = own["files"][:SAMPLES] if own else [anchor]
        c = {"id": qid, "run": run, "anchor": anchor, "approved": n_approved > 0, "n_approved": n_approved,
             "samples": samples, "tiles": tiles, "n_files": sum(t["n_open"] for t in tiles)}
    ctx = {"token": request.app.state.token, "section": "pre", "mode": "groups", "never": run is None,
           "old": old, "c": c, "pos": ([x[0] for x in queue].index(c["id"]) + 1) if c else 0,
           "total": len(queue), "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "pre.html", ctx)


class DecideBody(BaseModel):
    question_id: int
    run_id: int
    same: list[int] = []  # tiles (pre_candidates ids) checked
    different: list[int] = []  # tiles unchecked


@router.post("/pre/decide")
def pre_decide(request: Request, conn: Conn, body: DecideBody):
    """pre-tiles 5.3: the open files of the checked tiles are 'same' as the question's anchor, those of the
    unchecked tiles 'different', in one record_pre call. Every tile must be in the question and still open."""
    if set(body.same) & set(body.different):
        return _err(400, "同じまとまりが両方に入っています")
    if not body.same and not body.different:
        return _err(400, "まとまりがありません")
    row = conn.execute("SELECT run_id, anchor_file_id FROM pre_questions WHERE id=?", (body.question_id,)).fetchone()
    if row is None or row[0] != body.run_id or latest_run(conn) != body.run_id:
        return _err(409, STALE)
    anchor = row[1]
    open_of = {t["candidate_id"]: t["files"] for t in _tiles(conn, body.question_id, anchor)}
    if not set(body.same) | set(body.different) <= set(open_of):
        return _err(409, STALE)
    same = [f for cid in body.same for f in open_of[cid]]
    different = [f for cid in body.different for f in open_of[cid]]
    try:
        done = record_pre(conn, same, different, anchor, _now())
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    # the lumps follow at once; a busy database leaves them for the next refresh, the answer stands
    return saved({"undo": done}, try_refresh_pre(conn, request.app.state.settings, {*same, anchor}))


class UndoBody(BaseModel):
    rows: list[dict] = []
    replaced: list[dict] = []
    check: dict | None = None


@router.post("/pre/undo")
def pre_undo(request: Request, conn: Conn, body: UndoBody):
    try:
        skipped = undo_pre(conn, body.rows, body.replaced, body.check)
        touched = {int(r[k]) for r in [*body.rows, *body.replaced] for k in ("file_id", "anchor_file_id")}
    except (KeyError, TypeError, ValueError):
        return _err(400, "取り消す判断の形が正しくありません")
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    return saved({"skipped": skipped}, try_refresh_pre(conn, request.app.state.settings, touched))


def _dino(conn: sqlite3.Connection, settings):
    """The scene features, read only, or None when there are none."""
    from pathlib import Path

    from pmm.analysis.store import FeatureStore

    feats = Path(settings.data_dir) / "features" / "dino"
    return FeatureStore(conn, feats, "dino", 384, read_only=True) if feats.exists() else None


@router.get("/pre/faceless")
def faceless_page(request: Request, conn: Conn, item: str | None = None, after: str | None = None, at: int | None = None):
    """One folder at a time; `item` / `after` are "root|rel_dir|anchor". After `after`: the next one (wrapping
    round), or when `after` was answered (gone from the list), the one now at its place `at` (the last when the
    list got shorter)."""
    from pmm.people.pre_faceless import World, faceless_question, folders_to_check

    settings = request.app.state.settings
    world = World(conn, settings)
    folders = folders_to_check(conn, settings, world)
    keys = [f"{g['root']}|{g['rel_dir']}|{g['anchor']}" for g in folders]
    pick = None
    if item in keys:
        pick = keys.index(item)
    elif after is not None and keys:
        if after in keys:
            pick = (keys.index(after) + 1) % len(keys)
        else:
            pick = min(max(at or 0, 0), len(keys) - 1)
    elif keys:
        pick = 0
    q = None
    if pick is not None:
        g = folders[pick]
        store = _dino(conn, settings)
        try:
            q = faceless_question(conn, store, settings, g["root"], g["rel_dir"], g["anchor"], world)
        finally:
            if store is not None:
                store.close()
        q["key"] = keys[pick]
    ctx = {"token": request.app.state.token, "section": "pre-faceless", "mode": "faceless", "q": q,
           "pos": (pick + 1) if q else 0, "total": len(keys), "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "pre.html", ctx)


class FacelessBody(BaseModel):
    root: str
    rel_dir: str
    anchor: int
    same: list[int] = []


@router.post("/pre/faceless/decide")
def faceless_decide(request: Request, conn: Conn, body: FacelessBody):
    """The checked files go with the anchor's Pre person; the others are left as they are (undecided). The
    folder is not asked again for this person."""
    from pmm.people.pre_faceless import folder_question

    settings = request.app.state.settings
    q = folder_question(conn, settings, body.root, body.rel_dir)
    if q is None or q["anchor"] != body.anchor or not set(body.same) <= set(q["open"]):
        return _err(409, STALE)
    try:
        done = record_pre(conn, sorted(set(body.same)), [], body.anchor, _now(), folder=(body.root, body.rel_dir))
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return _err(503, BUSY)
    return saved({"undo": done}, try_refresh_pre(conn, settings, {*body.same, body.anchor}))


# --- shared with the bulk approval of stage 3 matches (routes_pre_match). The stage 2 bulk page is removed
# (spec 2026-11-23-pre-tiles 5.5) ---

