import contextlib
import time
import webbrowser

import pytest
import uvicorn
from fastapi.testclient import TestClient

from pmm.config import Settings, WebSettings
from pmm.db import open_db
from pmm.web.app import create_app

TOKEN = "tok-abcdefghijklmnopqrstuvwxyz0123456789"
BASE = "http://127.0.0.1:8765"
OK_HOST = {"Host": "127.0.0.1:8765"}
OK_POST = {"Host": "127.0.0.1:8765", "Origin": BASE, "X-PMM-Token": TOKEN}


@pytest.fixture
def app(tmp_path):
    settings = Settings(roots=(), data_dir=tmp_path, web=WebSettings(port=8765))
    db = tmp_path / "pmm.sqlite"
    open_db(db).close()
    app = create_app(settings, lambda: open_db(db, any_thread=True), TOKEN, snapshot_factory=lambda: object())

    async def echo():
        return {"ok": True}

    app.add_api_route("/_test/echo", echo, methods=["POST"])
    return app


@pytest.fixture
def client(app):
    return TestClient(app, base_url=BASE, follow_redirects=False)


@pytest.fixture
def authed(client):
    r = client.get("/open", params={"t": TOKEN}, headers=OK_HOST)
    assert r.status_code == 303
    return client


def test_wrong_host_rejected(client):
    r = client.get("/open", params={"t": TOKEN}, headers={"Host": "evil.example:8765"})
    assert r.status_code == 421
    assert TOKEN not in r.text


def test_wrong_port_host_rejected(client):
    r = client.get("/open", params={"t": TOKEN}, headers={"Host": "127.0.0.1:9999"})
    assert r.status_code == 421


def test_host_case_insensitive_and_localhost(authed):
    assert authed.get("/", headers={"Host": "LocalHost:8765"}).status_code == 200


def test_no_cookie_rejected(client):
    r = client.get("/", headers=OK_HOST)
    assert r.status_code == 403
    assert TOKEN not in r.text


def test_cookieless_static_rejected(client):
    assert client.get("/static/app.js", headers=OK_HOST).status_code == 403


def test_wrong_cookie_rejected(client):
    client.cookies.set("pmm_session", "nope")
    assert client.get("/", headers=OK_HOST).status_code == 403


def test_open_wrong_token_rejected(client):
    r = client.get("/open", params={"t": "wrong"}, headers=OK_HOST)
    assert r.status_code == 403
    assert "set-cookie" not in r.headers
    assert client.get("/open", headers=OK_HOST).status_code == 403


def test_open_sets_strict_cookie(client):
    r = client.get("/open", params={"t": TOKEN}, headers=OK_HOST)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    c = r.headers["set-cookie"].lower()
    assert f"pmm_session={TOKEN}".lower() in c
    assert "httponly" in c and "samesite=strict" in c and "path=/" in c


def test_authed_get_ok_with_security_headers(authed):
    r = authed.get("/", headers=OK_HOST)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-frame-options"] == "DENY"
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "script-src 'self';" in csp and "object-src 'none'" in csp
    assert "unsafe-eval" not in csp and "script-src 'self' 'unsafe-inline'" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert authed.get("/static/app.js", headers=OK_HOST).status_code == 200
    r404 = authed.get("/nope", headers=OK_HOST)
    assert r404.status_code == 404
    assert r404.headers["x-frame-options"] == "DENY"


def test_head_allowed_like_get(authed):
    assert authed.head("/", headers=OK_HOST).status_code == 200


def test_post_without_origin_rejected(authed):
    h = {"Host": "127.0.0.1:8765", "X-PMM-Token": TOKEN}
    assert authed.post("/_test/echo", headers=h).status_code == 403


def test_post_wrong_origin_rejected(authed):
    for origin in ("http://evil.example", "http://127.0.0.1:9999", "https://127.0.0.1:8765", "null"):
        h = {**OK_POST, "Origin": origin}
        assert authed.post("/_test/echo", headers=h).status_code == 403, origin


def test_post_without_token_rejected(authed):
    h = {"Host": "127.0.0.1:8765", "Origin": BASE}
    assert authed.post("/_test/echo", headers=h).status_code == 403
    h["X-PMM-Token"] = "wrong"
    assert authed.post("/_test/echo", headers=h).status_code == 403


def test_post_without_cookie_rejected(client):
    assert client.post("/_test/echo", headers=OK_POST).status_code == 403


def test_post_with_all_ok_accepted(authed):
    assert authed.post("/_test/echo", headers=OK_POST).json() == {"ok": True}
    h = {**OK_POST, "Host": "localhost:8765", "Origin": "http://localhost:8765"}
    assert authed.post("/_test/echo", headers=h).status_code == 200


def test_snapshot_factory_stored(app):
    assert app.state.snapshot_factory() is not None


def test_cli_binds_loopback_only(tmp_path, monkeypatch):
    from pmm import cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = "{tmp_path.as_posix()}"\n[[roots]]\nname = "a"\npath = "{tmp_path.as_posix()}"\nkind = "person"\n'
        "[web]\nport = 8123\n",
        encoding="utf-8",
    )
    calls = {}
    opened = []
    for name in cli._NO_BROWSER_ENV:  # the test itself may run under a coding agent
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.update(kw))
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    assert cli.main(["serve", "--config", str(cfg)]) == 0
    assert calls["host"] == "127.0.0.1" and calls["port"] == 8123
    for _ in range(100):
        if opened:
            break
        time.sleep(0.05)
    assert len(opened) == 1 and opened[0].startswith("http://127.0.0.1:8123/open?t=")


def test_cli_no_browser_prints_url_only(tmp_path, monkeypatch, capsys):
    from pmm import cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = "{tmp_path.as_posix()}"\n[[roots]]\nname = "a"\npath = "{tmp_path.as_posix()}"\nkind = "person"\n'
        "[web]\nport = 8123\n",
        encoding="utf-8",
    )
    opened = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    assert cli.main(["serve", "--config", str(cfg), "--no-browser"]) == 0
    time.sleep(1.0)  # longer than the 0.5 s timer that would open it
    assert opened == []
    assert "http://127.0.0.1:8123/open?t=" in capsys.readouterr().out


@pytest.mark.parametrize("env_name", ["PMM_NO_BROWSER", "AI_AGENT", "CLAUDECODE"])
def test_cli_no_browser_under_agent_env(tmp_path, monkeypatch, capsys, env_name):
    from pmm import cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = "{tmp_path.as_posix()}"\n[[roots]]\nname = "a"\npath = "{tmp_path.as_posix()}"\nkind = "person"\n'
        "[web]\nport = 8123\n",
        encoding="utf-8",
    )
    opened = []
    for name in cli._NO_BROWSER_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(env_name, "1")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))
    assert cli.main(["serve", "--config", str(cfg)]) == 0
    time.sleep(1.0)  # longer than the 0.5 s timer that would open it
    assert opened == []
    assert "http://127.0.0.1:8123/open?t=" in capsys.readouterr().out


def test_cli_disables_access_log(tmp_path, monkeypatch):
    from pmm import cli

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = "{tmp_path.as_posix()}"\n[[roots]]\nname = "a"\npath = "{tmp_path.as_posix()}"\nkind = "person"\n',
        encoding="utf-8",
    )
    calls = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.update(kw))
    monkeypatch.setattr(webbrowser, "open", lambda url: None)
    assert cli.main(["serve", "--config", str(cfg)]) == 0
    assert calls["access_log"] is False


def test_lifespan_passes_through(tmp_path):
    settings = Settings(roots=(), data_dir=tmp_path, web=WebSettings(port=8765))
    started = []
    app = create_app(settings, lambda: None, TOKEN)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        started.append(True)
        yield

    app.router.lifespan_context = lifespan

    with TestClient(app, base_url=BASE):
        assert started == [True]


def test_duplicate_headers_rejected(authed):
    def raw(headers):
        return authed.get("/", headers=headers)

    assert raw([("Host", "127.0.0.1:8765"), ("Host", "evil.example")]).status_code == 421
    post = [("Host", "127.0.0.1:8765"), ("Origin", BASE), ("X-PMM-Token", TOKEN)]
    assert authed.post("/_test/echo", headers=post).status_code == 200
    assert authed.post("/_test/echo", headers=post + [("Origin", "http://evil.example")]).status_code == 403
    assert authed.post("/_test/echo", headers=post + [("X-PMM-Token", "wrong")]).status_code == 403


def test_open_path_variants_not_cookieless(client):
    for path in ("//open", "/open/", "/OPEN", "/open/x"):
        r = client.get(path, params={"t": TOKEN}, headers=OK_HOST)
        assert r.status_code == 403, path
        assert "set-cookie" not in r.headers


def test_open_duplicate_t_param(client):
    assert client.get("/open?t=bad&t=" + TOKEN, headers=OK_HOST).status_code == 403
    assert client.get("/open?t=" + TOKEN + "&t=bad", headers=OK_HOST).status_code == 403


def test_options_requires_origin_and_token(authed):
    assert authed.options("/_test/echo", headers=OK_HOST).status_code == 403


def test_websocket_rejected(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers=OK_HOST):
            pass
