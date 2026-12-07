"""The demo server (scripts/ui_demo.py: generated media and a made-up database, never real data) and a page on it.

Each test module gets a fresh demo, built in a folder of its own under the system temp folder: a test that answers
or undoes changes the demo's database, and the next module starts again from the same data.
Every page is watched: a console error or an uncaught exception fails the test that met it.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
APP_PY = REPO / ".venv" / "Scripts" / "python.exe"  # the app's own environment runs the demo
TOKEN = "demo-token"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def demo():
    """Start the demo for one test module; yield its base URL."""
    if not APP_PY.exists():
        pytest.exit(f"{APP_PY} がありません。先に pwsh -File scripts\\setup_env.ps1 を実行してください", 2)
    port = _free_port()
    folder = Path(tempfile.gettempdir()) / f"pmm-ui-test-{port}"
    log = open(folder.with_suffix(".log"), "w", encoding="utf-8")  # closed below, after the demo stops
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    proc = subprocess.Popen([str(APP_PY), str(REPO / "scripts" / "ui_demo.py"), "--dir", str(folder), "--port", str(port)],
                            cwd=REPO, stdout=log, stderr=subprocess.STDOUT, env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 120
        while True:
            if proc.poll() is not None:
                log.flush()
                raise RuntimeError("ui_demo.py が止まりました:\n" + folder.with_suffix(".log").read_text(encoding="utf-8"))
            try:
                urllib.request.urlopen(base + "/", timeout=2)
                break
            except urllib.error.HTTPError:  # an answer (403 without the cookie): it is up
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.3)
        yield base
    finally:
        proc.terminate()
        proc.wait(10)
        log.close()


@pytest.fixture
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": {"width": 1600, "height": 900}, "reduced_motion": "reduce"}


class Watched:
    """Console errors and uncaught exceptions of a page."""

    def __init__(self, page):
        self.problems: list[str] = []
        self.allowed: list[str] = []  # substrings of console errors a test caused on purpose (a refused request)
        page.on("console", lambda m: m.type == "error" and self.problems.append("console: " + m.text))
        page.on("pageerror", lambda e: self.problems.append("pageerror: " + str(e)))

    def real(self) -> list[str]:
        return [p for p in self.problems if not any(a in p for a in self.allowed)]


@pytest.fixture
def page(page, demo):
    """A page signed in to the demo; at the end, no console error and no uncaught exception may have happened."""
    page.context.add_cookies([{"name": "pmm_session", "value": TOKEN, "url": demo}])
    page.set_default_timeout(10000)
    page.watched = Watched(page)
    page.demo = demo
    yield page
    assert page.watched.real() == [], "ブラウザのエラー: " + "; ".join(page.watched.real())


def pytest_configure(config):
    sys.stdout.reconfigure(encoding="utf-8")  # Japanese assertion messages on a Windows console
