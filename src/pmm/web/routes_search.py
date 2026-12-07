"""Search screen (stage 1c-3, spec 3.1): give an image or a video, see who in the database looks like it.

The file is sent as the raw request body (POST /search?name=<its name>), written in pieces to
data_dir\\tmp\\search under a random name and deleted as soon as the search is over, whatever happens. Larger than
`[search] max_upload_bytes`: 413, and nothing is kept. The security middleware checks the token and the Origin
before this code runs.
"""
from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from pmm.search.engine import SearchError
from pmm.web.deps import Conn
from pmm.web.common import err as _err
from pmm.web.nav import nav_counts

router = APIRouter()
log = logging.getLogger(__name__)


def tmp_dir(settings) -> Path:
    return Path(settings.data_dir) / "tmp" / "search"


def clear_tmp(settings) -> None:
    """Files left by a server that stopped in the middle of a search."""
    d = tmp_dir(settings)
    if d.is_dir():
        for p in d.iterdir():
            if p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass


def _kind(settings, name: str) -> str | None:
    ext = os.path.splitext(name or "")[1].lower()
    if ext in {e.lower() for e in settings.media.image_exts}:
        return "image"
    if ext in {e.lower() for e in settings.media.video_exts}:
        return "video"
    return None


def _gb(n: int) -> str:
    return f"{n / (1 << 30):g}GB" if n >= 1 << 30 else f"{n / (1 << 20):.0f}MB"


def _show(root: str, rel: str) -> str:
    return " / ".join([root, *[p for p in rel.replace("/", "\\").split("\\") if p]])


def _candidate(c) -> dict:
    if c.person_id is not None:
        url = f"/structure/person/{c.person_id}"
    elif c.photos + c.videos <= 1:  # one file, no number yet: not on the assign screen, only in the one-file move
        url = "/moves/preview?kind=person_move&single=1"
    else:
        url = "/structure?cat=none#" + quote(f"{c.key[0]}|{c.key[1]}", safe="")
    return {"kind": c.kind, "label": c.label, "score": round(c.score, 2), "faces": c.faces, "photos": c.photos,
            "videos": c.videos, "tags": list(c.tags), "url": url, "numbered": c.kind != "candidate"}


def shape(result: dict) -> dict:
    groups = [{"face": f, "candidates": [_candidate(c) for c in result["candidates"].get(f["group"], [])]}
              for f in result["faces"]]
    return {"groups": groups, "same": [{"place": _show(s["root"], s["rel_path"]), "how": s["how"]}
                                       for s in result["same"]], "device": result["device"]}


@router.get("/search")
def search_page(request: Request, conn: Conn):
    ctx = {"token": request.app.state.token, "section": "search", "nav": nav_counts(conn),
           "limit": _gb(request.app.state.settings.search.max_upload_bytes),
           "limit_bytes": request.app.state.settings.search.max_upload_bytes,
           "status": request.app.state.search.status()}
    return request.app.state.templates.TemplateResponse(request, "search.html", ctx)


@router.get("/search/status")
def search_status(request: Request):
    return request.app.state.search.status()


@router.post("/search")
async def upload(request: Request, name: str = ""):
    settings = request.app.state.settings
    limit = settings.search.max_upload_bytes
    too_big = f"ファイルが大きすぎます（上限 {_gb(limit)}）"
    kind = _kind(settings, name)
    if kind is None:
        return _err(400, "画像か動画のファイルを渡してください（この種類は調べられません）")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        return _err(413, too_big)
    d = tmp_dir(settings)
    d.mkdir(parents=True, exist_ok=True)
    path = d / (secrets.token_hex(16) + os.path.splitext(name)[1].lower())
    try:
        size = 0
        with open(path, "wb") as f:  # noqa: ASYNC230 - a new file on this PC's disk; the writes go to a thread below
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    return _err(413, too_big)
                await run_in_threadpool(f.write, chunk)  # a slow disk does not hold up other requests
        if size == 0:
            return _err(400, "ファイルが空です")
        try:
            result = await run_in_threadpool(request.app.state.search.search, path, kind)
        except SearchError as e:
            return _err(503, str(e))
        except Exception as e:
            log.exception("search failed")  # the window and the day's log keep the traceback the message points to
            return _err(500, f"調べられませんでした（{type(e).__name__}）。もう一度試すか、サーバーの画面の表示を見てください")
        return shape(result)
    except ClientDisconnect:
        return _err(400, "ファイルを送る途中で切れました。もう一度送ってください")
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
