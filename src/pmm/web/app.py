"""Loopback-only review app. Host binding is done by `pmm serve`, never by settings."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from importlib import resources
from collections.abc import Callable

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from pmm.fs.winmove import move_no_replace
from pmm.lookup.explorer import Follower, ShellFollow
from pmm.web.folders import open_in_explorer
from pmm.web.jobs import BackgroundJob
from pmm.web.nav import make_place
from pmm.web.fmt import batch_kind, batch_state, clock, duration, human_size, reason_label, state_label, when
from pmm.web.routes_accuracy import router as accuracy_router
from pmm.web.routes_dups import router as dups_router
from pmm.web.routes_home import router as home_router
from pmm.web.routes_moves import router as moves_router
from pmm.web.routes_people import router as people_router
from pmm.web.routes_pre import router as pre_router
from pmm.web.routes_pre_match import router as pre_match_router
from pmm.web.routes_pre_people import router as pre_people_router
from pmm.web.routes_pre_leftovers import router as pre_leftovers_router
from pmm.web.routes_scene import router as scene_router
from pmm.web.routes_search import clear_tmp
from pmm.web.routes_search import router as search_router
from pmm.web.routes_lumps import router as lumps_router
from pmm.web.routes_structure import router as structure_router
from pmm.web.security import SecurityMiddleware

log = logging.getLogger(__name__)


def static_url(static_dir):
    """A template function: /static/<name>?v=<hash of the file>, so a browser fetches a file again when it
    changes instead of keeping an old stylesheet or script. Hashes are read once per file and process."""
    import hashlib
    seen: dict[str, str] = {}

    def url(name: str) -> str:
        if name not in seen:
            seen[name] = hashlib.sha256(static_dir.joinpath(name).read_bytes()).hexdigest()[:12]
        return f"/static/{name}?v={seen[name]}"

    return url


def create_app(
    settings,
    conn_factory: Callable[[], sqlite3.Connection],
    token: str,
    snapshot_factory: Callable[[], object] | None = None,
    mover: Callable | None = None,
    search_engine=None,
) -> FastAPI:
    if snapshot_factory is None:

        def snapshot_factory():  # built lazily: no TrueNAS access until a move needs it
            from pmm.move.snapshot import SnapshotChecker

            return SnapshotChecker(settings)

    web = resources.files("pmm").joinpath("web")
    if search_engine is None:  # the face model is loaded by the first search, not here
        from pmm.search.engine import SearchEngine

        search_engine = SearchEngine(settings, conn_factory)
    clear_tmp(settings)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        from fastapi.concurrency import run_in_threadpool

        from pmm.search.engine import TICK_S

        async def ticks():
            failing = False  # one log line per run of failures, not one every tick
            while True:
                await asyncio.sleep(TICK_S)
                try:
                    await run_in_threadpool(search_engine.tick)
                    failing = False
                except Exception:
                    if not failing:
                        log.exception("search engine tick (unloading the idle face model) failed")
                    failing = True

        task = asyncio.create_task(ticks())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.search = search_engine
    app.state.settings = settings
    app.state.conn_factory = conn_factory
    app.state.token = token
    app.state.snapshot_factory = snapshot_factory
    app.state.mover = mover or move_no_replace
    app.state.open_folder = open_in_explorer  # tests put a recorder here
    app.state.bp_job = BackgroundJob("bp-plan-run")  # moving the by-person plan (routes_pre_people)
    app.state.leftover_job = BackgroundJob("leftover-run")  # moving what a move left in Pre (routes_pre_leftovers)
    app.state.follower = Follower(ShellFollow)  # the side Explorer of the by-person page; its thread starts on the first ask
    app.state.templates = Jinja2Templates(directory=str(web.joinpath("templates")))
    app.state.templates.env.filters.update(
        human_size=human_size, duration=duration, clock=clock, batch_kind=batch_kind, state_label=state_label,
        reason_label=reason_label, place=make_place(settings.roots), batch_state=batch_state, when=when,
    )
    app.state.templates.env.globals["asset"] = static_url(web.joinpath("static"))
    # spec 2026-11-27-current-flow: the new structure's screens only when [people] target_dir is set
    app.state.templates.env.globals["structure"] = bool(settings.people.target_dir)
    app.mount("/static", StaticFiles(directory=str(web.joinpath("static"))), name="static")
    app.include_router(home_router)
    app.include_router(dups_router)
    app.include_router(moves_router)
    app.include_router(people_router)
    app.include_router(structure_router)
    app.include_router(search_router)
    app.include_router(lumps_router)
    app.include_router(pre_router)
    app.include_router(pre_match_router)
    app.include_router(pre_people_router)
    app.include_router(pre_leftovers_router)
    app.include_router(scene_router)
    app.include_router(accuracy_router)
    _html_errors(app)
    app.add_middleware(SecurityMiddleware, token=token, port=settings.web.port)  # outermost: it checks first
    return app


ERROR_HINTS = {404: "古いブックマークや履歴から開いたときは、その項目がもう無いことがあります。サイドバーから開き直してください。"}


def _html_errors(app: FastAPI) -> None:
    """A page opened in the browser (GET asking for HTML) that answers with a JSON error is shown as a page of the
    app instead: the message, the sidebar and a way home. Requests from the pages' scripts get the JSON as before."""
    import json

    from starlette.requests import Request
    from starlette.responses import Response

    @app.middleware("http")
    async def html_errors(request: Request, call_next):
        response = await call_next(request)
        if (request.method != "GET" or response.status_code < 400 or "text/html" not in request.headers.get("accept", "")
                or not response.headers.get("content-type", "").startswith("application/json")):
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        try:
            data = json.loads(body)
            message = str(data.get("message") or data.get("detail") or "")
        except (ValueError, AttributeError):
            message = ""
        if not message or message == "Not Found":
            message = "このアドレスのページはありません"
        try:
            return app.state.templates.TemplateResponse(
                request, "error.html", {"token": app.state.token, "message": message,
                                        "hint": ERROR_HINTS.get(response.status_code, "")},
                status_code=response.status_code)
        except Exception:  # noqa: BLE001  (never hide the error behind a broken error page)
            return Response(body, status_code=response.status_code, media_type="application/json")
