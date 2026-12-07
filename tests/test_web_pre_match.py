"""Stage 3, B: match each Pre person with a person, one key per answer (spec 7.2)."""
from __future__ import annotations

import pytest

from pmm.lumps.assemble import lump_of
from pmm.people.pre import build_pre
from pmm.people.pre_people import record_match
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def build(env):
    return build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)


def link(env, f, anchor, verdict="same"):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def answer_group(env, files):
    for f in files:
        link(env, f, files[0])


def run_id(env):
    return env.conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]


def decide(web, env, head, verdict, person=("person", "P")):
    return web.post("/pre/match/decide", {"run_id": run_id(env), "head": head, "verdict": verdict,
                                          "person_root": person[0], "person_dir": person[1]})


def test_page_shows_pre_person_and_first_candidate(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    html = web.get("/pre/match").text
    assert "同じ人？" in html and 'data-person="person|P"' in html
    assert f'data-head="{a[0]}"' in html


def test_page_without_candidates(env, web):
    html = web.get("/pre/match").text
    assert "pmm pre" in html and "data-head" not in html


def test_decide_same_then_undo(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    r = decide(web, env, a[0], "same")
    assert r.status_code == 200
    assert lump_of(env.conn, a[0])["dest"] == "person" and lump_of(env.conn, a[2])["person_dir"] == "P"
    assert f'data-head="{a[0]}"' not in web.get("/pre/match").text
    u = web.post("/pre/match/undo", r.json()["undo"])
    assert u.status_code == 200 and u.json()["skipped"] == []
    assert lump_of(env.conn, a[0])["dest"] == "undecided"
    assert f'data-head="{a[0]}"' in web.get("/pre/match").text


def test_different_shows_the_next_candidate_then_asks_new(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    assert decide(web, env, a[0], "different").status_code == 200
    html = web.get(f"/pre/match?item={a[0]}").text
    assert 'data-person="person|P"' not in html and "新しい人物にしますか？" in html
    assert lump_of(env.conn, a[0])["dest"] == "undecided"


def test_next_candidate_without_an_answer(env, web):
    env.folder("person", "P", [1] * 4); env.folder("person", "Q", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    first = web.get("/pre/match").text
    second = web.get(f"/pre/match?item={a[0]}&k=1").text
    assert first.count('data-person="') == 1 and second.count('data-person="') == 1
    assert ('data-person="person|P"' in first) != ('data-person="person|P"' in second)
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0


def test_new_sends_the_lump_to_a_new_person(env, web):
    a = env.folder("unsorted", "X", [1] * 3)
    env.folder("person", "P", [1] * 4)
    env.build(); answer_group(env, a); build(env)
    assert decide(web, env, a[0], "new", ("", "")).status_code == 200
    got = env.conn.execute("SELECT verdict, person_dir FROM pre_person_links").fetchone()
    assert tuple(got) == ("new", f"pre:{a[0]}")


def test_after_an_answer_the_item_at_the_same_place_is_shown(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3); b = env.folder("unsorted", "Y", [1] * 2)
    env.build(); answer_group(env, a); answer_group(env, b); build(env)
    decide(web, env, a[0], "same")
    html = web.get(f"/pre/match?after={a[0]}&at=0").text
    assert f'data-head="{b[0]}"' in html
    html = web.get(f"/pre/match?after={b[0]}&at=0").text  # later: the next one, wrapping round
    assert f'data-head="{b[0]}"' in html


def test_stale_undo_keeps_a_newer_answer(env, web):  # Review Focus 5
    env.folder("person", "P", [1] * 4); env.folder("person", "Q", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    old = decide(web, env, a[0], "same", ("person", "P")).json()["undo"]
    record_match(env.conn, a[0], "same", ("person", "Q"), "2099-01-01T00:00:00")  # answered again elsewhere
    build(env)
    r = web.post("/pre/match/undo", old)
    assert r.json()["skipped"] == [a[0]]
    assert lump_of(env.conn, a[0])["person_dir"] == "Q"


def test_decide_rejects_a_head_that_changed(env, web):
    env.folder("person", "P", [1] * 4)
    c = env.folder("unsorted", "W", [2])
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    link(env, c[0], c[0]); link(env, a[1], c[0])  # joined with a smaller anchor: the head is c now
    r = decide(web, env, a[0], "same")
    assert r.status_code == 409 and "作り直されました" in r.json()["message"]
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0


def test_decide_rejects_an_old_run_and_unknown_head(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    old = run_id(env)
    build(env)
    r = web.post("/pre/match/decide", {"run_id": old, "head": a[0], "verdict": "same", "person_root": "person",
                                       "person_dir": "P"})
    assert r.status_code == 409
    assert decide(web, env, a[1], "same").status_code == 409


def test_sidebar_link(env, web):  # spec 2026-11-27-current-flow: listed only while an old Pre screen is open
    assert 'href="/pre/match"' not in web.get("/").text and 'href="/pre/match"' in web.get("/pre/match").text


def _lock_refresh(monkeypatch):
    """The Pre lumps' write finds the database in use (refresh_pre's own assemble raises, as SQLite would)."""
    import sqlite3

    import pmm.lumps.pre_fresh as pf

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pf, "assemble", locked)


def test_busy_refresh_keeps_the_answer_and_its_undo(env, web, monkeypatch):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    from pmm.lumps.assemble import assemble

    assemble(env.conn, env.settings)
    with monkeypatch.context() as m:
        _lock_refresh(m)
        r = decide(web, env, a[0], "same")
        assert r.status_code == 200 and r.json()["stale"] is True and r.json()["undo"]["rows"]
        assert lump_of(env.conn, a[0])["dest"] == "undecided"  # not brought up to date yet
    web.get("/pre/match")  # the next page load repairs the lumps
    assert lump_of(env.conn, a[0])["dest"] == "person"
    with monkeypatch.context() as m:
        _lock_refresh(m)
        u = web.post("/pre/match/undo", r.json()["undo"])
        assert u.status_code == 200 and u.json()["stale"] is True and u.json()["skipped"] == []
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0
    web.get("/pre/match")
    assert lump_of(env.conn, a[0])["dest"] == "undecided"


def test_busy_undo_is_503(env, web, monkeypatch):
    import sqlite3

    import pmm.web.pre_common as rm

    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    r = decide(web, env, a[0], "same")

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rm, "undo_match", locked)
    u = web.post("/pre/match/undo", r.json()["undo"])
    assert u.status_code == 503 and "使用中" in u.json()["message"]


def test_scene_badge_only_for_a_scene_candidate(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a); build(env)
    assert "シーンが似ている" not in web.get("/pre/match").text
    env.conn.execute("UPDATE pre_match_candidates SET via_scene=1")
    env.conn.commit()
    assert "シーンが似ている" in web.get("/pre/match").text
