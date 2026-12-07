"""Sidebar counts: remembered per database and count version; pages never wait for them."""
from __future__ import annotations

import importlib

from pmm.db import open_db
from pmm.web import navcache
from pmm.web.nav import nav_counts, nav_counts_now


def count_calls(monkeypatch, target: str):
    """Wrap module.func so the test can ask how many times it ran."""
    mod_name, func = target.rsplit(".", 1)
    mod = importlib.import_module(mod_name)
    orig = getattr(mod, func)
    n = [0]

    def wrapped(*a, **kw):
        n[0] += 1
        return orig(*a, **kw)

    monkeypatch.setattr(mod, func, wrapped)
    return lambda: n[0]


def test_cached_is_none_until_computed_then_reused(tmp_path, monkeypatch):
    conn = open_db(tmp_path / "a.sqlite")
    assert navcache.cached(conn) is None
    calls = count_calls(monkeypatch, "pmm.web.navcache.lane_counts")
    first = navcache.compute(conn)
    assert navcache.cached(conn) == first and calls() == 1
    assert first["pending"] is False and first["unmoved"] == 0 and first["people"] is None
    conn.close()


def test_write_makes_cache_stale(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    navcache.compute(conn)
    conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact','open')")
    assert navcache.cached(conn) is None
    assert navcache.compute(conn)["open_total"] == 1
    conn.close()


def test_nav_counts_never_counts(tmp_path, monkeypatch):
    conn = open_db(tmp_path / "a.sqlite")
    calls = count_calls(monkeypatch, "pmm.web.navcache.lane_counts")
    nav = nav_counts(conn)
    assert nav["pending"] is True and nav["open_total"] is None and nav["unmoved"] is None and calls() == 0
    conn.close()


def test_nav_counts_uses_the_remembered_counts(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    now = nav_counts_now(conn)
    nav = nav_counts(conn)
    assert nav == now and nav["pending"] is False
    nav["lanes"]["sure"] = 99  # a caller changing its copy does not change what is remembered
    assert navcache.cached(conn)["lanes"]["sure"] == 0
    conn.close()


def test_two_databases_do_not_share_counts(tmp_path):
    a, b = open_db(tmp_path / "a.sqlite"), open_db(tmp_path / "b.sqlite")
    a.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact','open')")
    a.commit()
    navcache.compute(a)
    assert navcache.cached(b) is None
    a.close()
    b.close()


def test_write_from_another_connection_makes_cache_stale(tmp_path):
    path = tmp_path / "a.sqlite"
    web, cli = open_db(path), open_db(path)
    navcache.compute(web)
    cli.execute("INSERT INTO dup_groups(kind, status) VALUES ('visual','open')")
    cli.commit()
    assert navcache.cached(web) is None
    web.close()
    cli.close()


# --- pages fill the counts afterwards (GET /nav/counts + nav.js) ---

import pytest
from fastapi.testclient import TestClient

from pmm.config import Settings, WebSettings
from pmm.web.app import create_app

TOKEN = "tok-nav-0123456789abcdefghijklmnopqrstuvwxyz"
H = {"Host": "127.0.0.1:8765"}


def _app(tmp_path):
    settings = Settings(roots=(), data_dir=tmp_path, web=WebSettings(port=8765))
    db = tmp_path / "pmm.sqlite"
    conn = open_db(db)
    gid = conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact','open')").lastrowid
    for role in ("keep", "retreat"):
        fid = conn.execute("INSERT INTO files(root, rel_path, kind, size, present) VALUES ('r', ?, 'image', 1, 1)",
                           (f"{role}.jpg",)).lastrowid
        conn.execute("INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?,?,?,'{}')", (gid, fid, role))
    conn.commit()
    conn.close()
    return create_app(settings, lambda: open_db(db, any_thread=True), TOKEN)


class _Web:
    def __init__(self, client):
        self.client = client

    def get(self, url):
        return self.client.get(url, headers=H)


@pytest.fixture
def web_env(tmp_path):
    c = TestClient(_app(tmp_path), base_url="http://127.0.0.1:8765", follow_redirects=False)
    assert c.get("/open", params={"t": TOKEN}, headers=H).status_code == 303
    return _Web(c)


@pytest.fixture
def raw_client(tmp_path):
    return _Web(TestClient(_app(tmp_path), base_url="http://127.0.0.1:8765", follow_redirects=False))


def test_page_does_not_wait_for_counts(web_env, monkeypatch):
    calls = count_calls(monkeypatch, "pmm.web.navcache.lane_counts")
    r = web_env.get("/moves")
    assert r.status_code == 200 and calls() == 0
    assert "data-nav-pending" in r.text and "nav.js" in r.text
    assert 'data-lane-count="sure">0<' not in r.text  # blank, not 0, before the counts arrive
    assert 'data-lane-count="sure"></span>' in r.text


def test_counts_endpoint_fills_and_caches(web_env):
    r = web_env.get("/nav/counts")
    assert r.status_code == 200 and set(r.json()) == {"lanes", "unmoved", "people", "scene"}
    assert r.json()["lanes"]["sure"] == 1 and r.json()["unmoved"] == 0 and r.json()["people"] is None
    assert r.json()["scene"] == 0
    page = web_env.get("/moves")
    assert "data-nav-pending" not in page.text  # counted once: the next page has them inline
    assert 'data-lane-count="sure">1<' in page.text
    assert 'data-nav="scene"' not in page.text  # spec 2026-11-27-current-flow: the old Pre screens are not listed


def test_counts_endpoint_needs_the_session(raw_client):
    assert raw_client.get("/nav/counts").status_code in (401, 403)


def test_the_scene_count_is_remembered_until_the_lumps_or_answers_change(tmp_path):
    conn = open_db(tmp_path / "a.sqlite")
    assert navcache.scene_cached(conn) is None
    settings = Settings(roots=(), data_dir=tmp_path)
    assert navcache.scene_questions_counted(conn, settings) == [] and navcache.scene_cached(conn) == 0
    conn.execute("INSERT INTO meta(key, value) VALUES ('lumps_version', '1')")  # the lumps were written
    assert navcache.scene_cached(conn) is None
    navcache.scene_questions_counted(conn, settings)
    conn.execute("INSERT INTO pre_person_links(file_id, verdict, person_root, person_dir, decided_at)"
                 " VALUES (1, 'different', 'p', 'P', '2026-11-23T00:00:00')")  # an answer
    assert navcache.scene_cached(conn) is None
    conn.close()
