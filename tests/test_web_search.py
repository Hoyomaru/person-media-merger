"""Stage 1c-3 search screen and upload (spec 3.1, 3.2, 6). The engine is replaced by a fake."""
from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from pmm.config import SearchSettings, WebSettings
from pmm.db import open_db
from pmm.search.engine import SearchError
from pmm.search.index import Candidate
from pmm.web.app import create_app
from tests.conftest import WEB_BASE, WEB_GET, WEB_POST, WEB_TOKEN
from tests.test_move import Env


class FakeEngine:
    def __init__(self, fail=None):
        self.seen: list[tuple[bool, str, bytes]] = []
        self.fail = fail

    def status(self):
        return {"model": "none", "error": None}

    def tick(self):
        pass

    def search(self, path, kind):
        self.seen.append((path.exists(), kind, path.read_bytes()))
        if self.fail:
            raise self.fail
        return {"faces": [{"bbox": [0, 0, 10, 10], "group": 0, "crop_jpeg_b64": "AAAA"}],
                "candidates": {0: [Candidate("person", 3, ("person", "A"), "P00003_佐藤", 0.82, [11, 12], 40, 12,
                                             ["金髪", "眼鏡"]),
                                   Candidate("candidate", None, ("unsorted", "取り込み"), "P— unsorted / 取り込み",
                                             0.61, [13], 5, 0)]},
                "same": [{"file_id": 9, "root": "person", "rel_path": "佐藤\\IMG_1.jpg", "how": "same"}],
                "device": "gpu"}


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765), search=SearchSettings(max_upload_bytes=1000))
    return e


def client(env, engine):
    app = create_app(env.settings, lambda: open_db(env.settings.data_dir / "pmm.sqlite", any_thread=True), WEB_TOKEN,
                     search_engine=engine)
    c = TestClient(app, base_url=WEB_BASE, follow_redirects=False)
    assert c.get("/open", params={"t": WEB_TOKEN}, headers=WEB_GET).status_code == 303
    return c


def tmp_dir(env):
    return env.settings.data_dir / "tmp" / "search"


def leftovers(env):
    d = tmp_dir(env)
    return list(d.iterdir()) if d.exists() else []


def upload(c, data: bytes, name="q.jpg", headers=None):
    return c.post("/search", params={"name": name}, content=data,
                  headers={**WEB_POST, "Content-Type": "application/octet-stream", **(headers or {})})


def test_page_and_status(env):
    c = client(env, FakeEngine())
    r = c.get("/search", headers=WEB_GET)
    assert r.status_code == 200 and "検索" in r.text and "ドロップ" in r.text
    assert 'href="/search"' in r.text  # in the sidebar
    assert c.get("/search/status", headers=WEB_GET).json() == {"model": "none", "error": None}


def test_upload_searches_and_deletes_temp(env):
    eng = FakeEngine()
    c = client(env, eng)
    r = upload(c, b"x" * 500)
    assert r.status_code == 200, r.text
    assert eng.seen == [(True, "image", b"x" * 500)]
    body = r.json()
    first = body["groups"][0]["candidates"][0]
    assert first["url"] == "/structure/person/3" and first["label"] == "P00003_佐藤" and first["score"] == 0.82
    second = body["groups"][0]["candidates"][1]
    assert second["url"].startswith("/structure?cat=none#")
    assert body["same"][0]["place"] == "person / 佐藤 / IMG_1.jpg"
    assert body["device"] == "gpu"
    assert first["tags"] == ["金髪", "眼鏡"] and second["tags"] == []
    assert leftovers(env) == []


def test_search_candidates_carry_tags(env):
    c = client(env, FakeEngine())
    first = upload(c, b"x" * 10).json()["groups"][0]["candidates"][0]
    assert first["tags"] == ["金髪", "眼鏡"]
    assert "c.tags" in c.get("/static/search.js", headers=WEB_GET).text  # the row shows them


def test_video_kind_by_extension(env):
    eng = FakeEngine()
    c = client(env, eng)
    assert upload(c, b"v" * 10, name="clip.MP4").status_code == 200
    assert eng.seen[0][1] == "video"


def test_too_large_is_413_and_no_temp_left(env):
    eng = FakeEngine()
    c = client(env, eng)
    r = upload(c, b"x" * 1001)
    assert r.status_code == 413 and "大きすぎます" in r.json()["message"]
    assert eng.seen == [] and leftovers(env) == []


def test_too_large_without_length_is_413(env):
    eng = FakeEngine()
    c = client(env, eng)

    def chunks():
        for _ in range(5):
            yield b"y" * 300

    r = c.post("/search", params={"name": "q.jpg"}, content=chunks(),
               headers={**WEB_POST, "Content-Type": "application/octet-stream"})
    assert r.status_code == 413 and eng.seen == [] and leftovers(env) == []


def test_unknown_type_is_400(env):
    eng = FakeEngine()
    c = client(env, eng)
    r = upload(c, b"x", name="notes.txt")
    assert r.status_code == 400 and "画像か動画" in r.json()["message"]
    assert eng.seen == [] and leftovers(env) == []


def test_upload_requires_token(env):
    eng = FakeEngine()
    c = client(env, eng)
    r = c.post("/search", params={"name": "q.jpg"}, content=b"x",
               headers={"Host": WEB_GET["Host"], "Origin": WEB_BASE, "Content-Type": "application/octet-stream"})
    assert r.status_code == 403 and eng.seen == []
    r = c.post("/search", params={"name": "q.jpg"}, content=b"x",
               headers={**WEB_POST, "Origin": "http://evil.example", "Content-Type": "application/octet-stream"})
    assert r.status_code == 403 and eng.seen == [] and leftovers(env) == []


def test_broken_upload_leaves_no_temp(env):
    """Any failure in the search gives a Japanese reason (not a bare 500) and leaves nothing behind."""
    eng = FakeEngine(fail=RuntimeError("boom"))
    c = client(env, eng)
    r = upload(c, b"x" * 10)
    assert r.status_code == 500 and "調べられませんでした" in r.json()["message"]
    assert leftovers(env) == []


def test_a_search_that_breaks_keeps_its_traceback_in_the_log(env, caplog):
    """The 500 says to look at the server's window: the traceback is there (and in data_dir/logs)."""
    import logging

    c = client(env, FakeEngine(fail=RuntimeError("boom")))
    with caplog.at_level(logging.ERROR, logger="pmm.web.routes_search"):
        assert upload(c, b"x" * 10).status_code == 500
    assert any(r.exc_info and str(r.exc_info[1]) == "boom" for r in caplog.records)


def test_page_carries_the_size_limit_for_the_browser(env):
    """The browser checks the size before sending: a 2GB+ upload cut off by the server would show no reason."""
    c = client(env, FakeEngine())
    page = c.get("/search", headers=WEB_GET).text
    assert 'data-limit="1000"' in page
    js = c.get("/static/search.js", headers=WEB_GET).text
    assert "dataset.limit" in js and "大きすぎます" in js


def test_search_error_is_shown(env):
    eng = FakeEngine(fail=SearchError("顔のモデルを読み込めません"))
    c = client(env, eng)
    r = upload(c, b"x" * 10)
    assert r.status_code == 503 and "顔のモデル" in r.json()["message"]
    assert leftovers(env) == []


def test_cut_off_upload_leaves_no_temp(env, tmp_path):
    """The browser goes away in the middle of sending: nothing stays behind and nothing is searched."""
    import asyncio

    from pmm.web import routes_search

    eng = FakeEngine()

    class Req:
        def __init__(self):
            self.app = type("A", (), {})()
            self.app.state = type("S", (), {"settings": env.settings, "search": eng})()
            self.headers = {}

        async def stream(self):
            yield b"z" * 10
            from starlette.requests import ClientDisconnect
            raise ClientDisconnect()

    r = asyncio.run(routes_search.upload(Req(), name="q.jpg"))
    assert r.status_code == 400 and "途中で切れました" in r.body.decode("utf-8")
    assert eng.seen == [] and leftovers(env) == []


def test_one_file_candidate_links_to_the_one_file_move(env):
    class OneFile(FakeEngine):
        def search(self, path, kind):
            out = super().search(path, kind)
            out["candidates"][0] = [Candidate("candidate", None, ("unsorted", "x"), "P— unsorted / x", 0.7, [1], 1, 0)]
            return out

    c = client(env, OneFile())
    first = upload(c, b"x" * 10).json()["groups"][0]["candidates"][0]
    assert first["url"] == "/moves/preview?kind=person_move&single=1"


def test_model_error_shown_on_the_page(env):
    class Failed(FakeEngine):
        def status(self):
            return {"model": "none", "error": "顔のモデルを読み込めません（CPU: x）"}

    c = client(env, Failed())
    page = c.get("/search", headers=WEB_GET).text
    assert "顔のモデルを読み込めません" in page
    js = c.get("/static/search.js", headers=WEB_GET).text
    assert "s.error" in js
