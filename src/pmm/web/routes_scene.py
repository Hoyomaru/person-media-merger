"""B for the scene links (spec 2026-11-23-scene-links-design 5.3): the lone undecided Pre files whose scene is like a
destination's files at [scene] ask..auto (or like the files of two destinations), asked once per destination ("these
N Pre files of a scene like this person's shoots: this person too?"), each file beside its most alike file of that
destination. The owner unchecks the wrong ones and approves. A person's answers are stage 3 answers
(pre_person_links), a combo's main-person answers (pre_main_links): no new table, and A's fixes and undo work as
they do."""
from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Request
from pydantic import BaseModel

from pmm.db import rows_in
from pmm.lumps.pre_fresh import current_heads, try_refresh_pre
from pmm.lumps.rest import token_of
from pmm.lumps.scene import _people, scene_questions
from pmm.people.decisions import Persons
from pmm.people.pre_main import keys_of, record_main
from pmm.people.pre_people import is_new_key, record_matches
from pmm.people.source import folder_of
from pmm.web import navcache
from pmm.web.deps import Conn
from pmm.web.nav import nav_counts
from pmm.web.common import BUSY, err as _err, is_busy, now as _now
from pmm.web.cards import card_name as _name, person_card as _person_card
from pmm.web.pre_common import STALE, UndoBody, saved, undo_answers

router = APIRouter()


def _files(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for fid, root, rel, kind in rows_in(conn, "SELECT id, root, rel_path, kind FROM files WHERE id IN ({marks})", ids):
        out[fid] = {"root": root, "rel_dir": folder_of(rel), "kind": kind,
                    "name": rel.replace("/", "\\").rsplit("\\", 1)[-1]}
    return out


def _question(names: list[str], n: int) -> str:
    if len(names) == 1:
        return f"シーンが {names[0]} の撮影に似ている Pre のファイル {n:,} 件も、{names[0]} へ？"
    return f"シーンが {' と '.join(names)} の撮影に似ている Pre のファイル {n:,} 件も、この{len(names)}人組へ？"


def _token(q: dict) -> str:
    """The fingerprint of a question's files (an answer is refused when they changed since the page)."""
    return token_of([f["file_id"] for f in q["files"]])


@router.get("/pre/scene")
def scene_page(request: Request, conn: Conn, item: int = 0):
    settings = request.app.state.settings
    try_refresh_pre(conn, settings, set())  # lumps an answer could not bring up to date (database in use)
    qs = navcache.scene_questions_counted(conn, settings)
    c = None
    at = min(max(item, 0), len(qs) - 1) if qs else 0
    if qs:
        q = qs[at]
        keys = sorted(_people(q["dest"]))
        persons = Persons.load(conn)
        heads = current_heads(conn, settings) if any(is_new_key(k) for k in keys) else {}
        cards = [_person_card(conn, k, persons, heads) for k in keys]
        names = [_name(card) for card in cards]
        info = _files(conn, sorted({i for f in q["files"] for i in (f["file_id"], f["best_file_id"])}))
        files = [{**f, **info.get(f["file_id"], {"name": str(f["file_id"]), "kind": "image"}),
                  "best_name": info.get(f["best_file_id"], {}).get("name", "")} for f in q["files"]]
        c = {"item": at, "next": (at + 1) % len(qs), "dest": json.dumps(list(q["dest"]), ensure_ascii=False),
             "combo": q["dest"][0] == "combo", "people": cards, "token": _token(q), "files": files,
             "question": _question(names, len(files))}
    ctx = {"token": request.app.state.token, "section": "pre-scene", "c": c, "pos": at + 1 if c else 0,
           "total": len(qs), "ask": settings.scene.ask, "auto": settings.scene.auto,
           "nav": nav_counts(conn)}
    return request.app.state.templates.TemplateResponse(request, "pre_scene.html", ctx)


class SceneDecideBody(BaseModel):
    dest: list
    same: list[int] = []
    different: list[int] = []
    token: str = ""


@router.post("/pre/scene/decide")
def scene_decide(request: Request, conn: Conn, body: SceneDecideBody):
    """The checked files go to the destination (a person: stage 3 "same"; a combo: main-person "same"), the
    unchecked ones are not of it ("different": never asked under it again)."""
    if set(body.same) & set(body.different):
        return _err(400, "同じファイルが両方に入っています")
    if not body.same and not body.different:
        return _err(400, "ファイルがありません")
    if len(body.dest) != 4 or body.dest[0] not in ("person", "combo"):
        return _err(400, "行き先の形が正しくありません")
    settings = request.app.state.settings
    q = next((q for q in scene_questions(conn, settings) if list(q["dest"]) == list(body.dest)), None)
    if q is None or _token(q) != body.token:
        return _err(409, STALE)
    if not set(body.same) | set(body.different) <= {f["file_id"] for f in q["files"]}:
        return _err(409, STALE)
    now = _now()
    if body.dest[0] == "combo":
        try:
            done = {"kind": "main", **record_main(conn, body.same, body.different, keys_of(body.dest[3]), now)}
        except sqlite3.OperationalError as e:
            if not is_busy(e):
                raise
            return _err(503, BUSY)
    else:
        person = (str(body.dest[1]), str(body.dest[2]))
        answers = [(f, v) for v, files in (("same", body.same), ("different", body.different))
                   for f in sorted(set(files))]
        try:  # one transaction: every answer of this decision or none
            done = {"kind": "match", **record_matches(conn, answers, person, now, Persons.load(conn))}
        except sqlite3.OperationalError as e:
            if not is_busy(e):
                raise
            return _err(503, BUSY)
    # the Pre lumps follow at once; a busy database leaves them for the next refresh, the answer stands
    return saved({"undo": done}, try_refresh_pre(conn, settings, {*body.same, *body.different}))


class SceneUndoBody(UndoBody):
    kind: str = ""


@router.post("/pre/scene/undo")
def scene_undo(request: Request, conn: Conn, body: SceneUndoBody):
    """Take back one answer of this page: stage 3 answers or main-person ones, as their own pages do."""
    if body.kind not in ("match", "main"):
        return _err(400, "取り消す判断の形が正しくありません")
    return undo_answers(conn, request.app.state.settings, body, body.kind)
