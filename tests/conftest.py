from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_real_browser(monkeypatch):
    """`pmm serve` opens the browser from a 0.5 s timer, which can fire after a test's patch of webbrowser.open
    is undone and pop a real tab. Keep auto-open off unless a test deliberately clears this."""
    monkeypatch.setenv("PMM_NO_BROWSER", "1")


@pytest.fixture
def media_dir(tmp_path: Path) -> Path:
    """An empty temporary directory for generated media files."""
    d = tmp_path / "media"
    d.mkdir()
    return d


@pytest.fixture(scope="session")
def models_dir() -> Path:
    """Directory holding the ONNX models (env PMM_MODELS_DIR, default under D:)."""
    return Path(os.environ.get("PMM_MODELS_DIR", r"D:\Tools\person-media-merger-data\models"))


WEB_BASE = "http://127.0.0.1:8765"
WEB_TOKEN = "tok-web-0123456789abcdefghijklmnopqrstuvwxyz"
WEB_GET = {"Host": "127.0.0.1:8765"}
WEB_POST = {"Host": "127.0.0.1:8765", "Origin": WEB_BASE, "X-PMM-Token": WEB_TOKEN}


class WebClient:
    """Authenticated TestClient (cookie via /open; Origin + X-PMM-Token on POST)."""

    def __init__(self, client):
        self.client = client

    def get(self, url, **kw):
        return self.client.get(url, headers=WEB_GET, **kw)

    def post(self, url, json=None):
        return self.client.post(url, json={} if json is None else json, headers=WEB_POST)


@pytest.fixture
def make_web_client():
    """Factory: make_web_client(settings, db_path, snapshot=None, mover=None) -> WebClient."""
    from fastapi.testclient import TestClient

    from pmm.db import open_db
    from pmm.web.app import create_app

    def make(settings, db_path, snapshot=None, mover=None):
        kwargs = {} if mover is None else {"mover": mover}
        app = create_app(
            settings, lambda: open_db(db_path, any_thread=True), WEB_TOKEN,
            snapshot_factory=(lambda: snapshot) if snapshot is not None else None, **kwargs,
        )
        c = TestClient(app, base_url=WEB_BASE, follow_redirects=False)
        assert c.get("/open", params={"t": WEB_TOKEN}, headers=WEB_GET).status_code == 303
        return WebClient(c)

    return make
