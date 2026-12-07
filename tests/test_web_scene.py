"""B for the scene links (spec 2026-11-23-scene-links-design 5.3): the lone undecided Pre files whose scene is
0.90-0.95 like a destination's files (or like two destinations' files), asked once per destination; the owner
unchecks the wrong ones and approves. The answers are stage 3 answers (a person) or main-person answers (a combo)."""
from __future__ import annotations

import json
import re
from html import unescape

import pytest

from pmm.lumps.assemble import assemble, lump_of
from pmm.lumps.scene import scene_questions
from pmm.people.decisions import record
from pmm.people.pre_main import record_main
from pmm.web.pre_common import STALE
from tests.structure_fixtures import NOW, StructureEnv

P, Q = ("person", "P"), ("person", "Q")


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def pair(env, a: int, b: int, sim: float) -> None:
    """A scene pair as `pmm pre` keeps it (its own run)."""
    rid = env.conn.execute("INSERT INTO pre_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                           (NOW, "{}", "{}")).lastrowid
    env.conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?,?,?,?)",
                     (rid, min(a, b), max(a, b), sim))
    env.conn.commit()


def shown(web, item: int = 0) -> dict:
    """The question on /pre/scene?item=: its destination, token and files."""
    html = web.get(f"/pre/scene?item={item}").text
    dest = re.search(r'data-dest="([^"]*)"', html)
    token = re.search(r'data-token="([0-9a-f]+)"', html)
    files = [int(f) for f in re.findall(r'data-file="(\d+)"', html)]
    return {"html": html, "dest": json.loads(unescape(dest.group(1))) if dest else None,
            "token": token.group(1) if token else None, "files": files}


def decide(web, q: dict, same: list[int], different: list[int] = ()):
    return web.post("/pre/scene/decide", {"dest": q["dest"], "same": list(same), "different": list(different),
                                          "token": q["token"]})


def test_a_092_file_is_asked_under_its_person_and_approving_sends_it(web, env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    q = shown(web)
    assert "P" in q["html"] and f'data-file="{x[0]}"' in q["html"]
    assert q["dest"] == ["person", "person", "P", None] and q["files"] == [x[0]]
    assert f'data-best="{p[0]}"' in q["html"]  # the most alike file of that person beside it
    r = decide(web, q, [x[0]])
    assert r.status_code == 200 and r.json()["undo"]["kind"] == "match"
    lump = lump_of(env.conn, x[0])
    assert (lump["dest"], lump["person_dir"], lump["why"]) == ("person", "P", "pre_person")
    assert shown(web)["files"] == []


def test_the_first_check_is_at_093(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.92)
    pair(env, p[0], x[1], 0.935)
    assemble(env.conn, env.settings)
    qs = scene_questions(env.conn, env.settings)
    assert [(f["file_id"], f["best_file_id"], f["checked"]) for f in qs[0]["files"]] == [
        (x[1], p[0], True), (x[0], p[0], False)]  # the most alike first


def test_an_unchecked_file_is_never_asked_for_that_person_again(web, env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.92)
    pair(env, p[0], x[1], 0.94)
    assemble(env.conn, env.settings)
    q = shown(web)
    assert sorted(q["files"]) == sorted(x)
    assert decide(web, q, [x[1]], [x[0]]).status_code == 200
    assert tuple(env.conn.execute("SELECT verdict, person_dir FROM pre_person_links WHERE file_id=?",
                                  (x[0],)).fetchone()) == ("different", "P")
    assert lump_of(env.conn, x[0])["dest"] == "undecided"
    assert scene_questions(env.conn, env.settings) == []
    assert f'data-file="{x[0]}"' not in shown(web)["html"]


def test_a_split_file_is_asked_under_both_and_one_yes_wins(web, env):  # Review Focus 1
    p = env.folder("person", "P", [1])
    q_ = env.folder("person", "Q", [2])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.96)
    pair(env, q_[0], x[0], 0.91)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, x[0])["dest"] == "undecided"  # no auto: two destinations
    qs = scene_questions(env.conn, env.settings)
    assert sorted(q["dest"][2] for q in qs) == ["P", "Q"]
    assert all([f["file_id"] for f in q["files"]] == [x[0]] for q in qs)
    at_q = next(i for i, q in enumerate(qs) if q["dest"][2] == "Q")
    q = shown(web, at_q)
    assert q["dest"][2] == "Q"
    assert decide(web, q, [x[0]]).status_code == 200
    lump = lump_of(env.conn, x[0])
    assert (lump["dest"], lump["person_dir"]) == ("person", "Q")
    assert scene_questions(env.conn, env.settings) == []


def test_a_no_survives_a_1b_merge(web, env):  # Review Focus 3
    p = env.folder("person", "P", [1])
    p2 = env.folder("person", "P2", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    q = shown(web)
    assert decide(web, q, [], [x[0]]).status_code == 200
    record(env.conn, kind="pair", a=P, b=("person", "P2"), verdict="same", score=0.9, now=NOW)  # P joins P2
    pair(env, p2[0], x[0], 0.99)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, x[0])["dest"] == "undecided"  # not attached on its own either
    assert scene_questions(env.conn, env.settings) == []


def test_a_combo_destination_records_a_main_answer(web, env):
    env.folder("person", "P", [1])
    env.folder("person", "Q", [2])
    c = env.folder("unsorted", "C", [None])
    x = env.folder("unsorted", "X", [None])
    record_main(env.conn, [c[0]], [], [P, Q], NOW)
    pair(env, c[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    q = shown(web)
    assert q["dest"][0] == "combo" and json.loads(q["dest"][3]) == [list(P), list(Q)]
    r = decide(web, q, [x[0]])
    assert r.status_code == 200 and r.json()["undo"]["kind"] == "main"
    assert env.conn.execute("SELECT verdict FROM pre_main_links WHERE file_id=?", (x[0],)).fetchone()[0] == "same"
    lump = lump_of(env.conn, x[0])
    assert (lump["dest"], lump["why"]) == ("combo", "pre_main")
    u = web.post("/pre/scene/undo", r.json()["undo"])
    assert u.status_code == 200 and u.json()["skipped"] == []
    assert lump_of(env.conn, x[0])["dest"] == "undecided"
    assert env.conn.execute("SELECT COUNT(*) FROM pre_main_links WHERE file_id=?", (x[0],)).fetchone()[0] == 0


def test_undo_takes_the_answer_back(web, env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.92)
    pair(env, p[0], x[1], 0.92)
    assemble(env.conn, env.settings)
    r = decide(web, shown(web), [x[0]], [x[1]])
    assert lump_of(env.conn, x[0])["dest"] == "person"
    u = web.post("/pre/scene/undo", r.json()["undo"])
    assert u.status_code == 200 and u.json()["skipped"] == []
    assert lump_of(env.conn, x[0])["dest"] == "undecided"
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0
    assert sorted(shown(web)["files"]) == sorted(x)
    assert web.post("/pre/scene/undo", {"kind": "other", "rows": [], "replaced": []}).status_code == 400


def test_a_stale_token_is_refused(web, env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    q = shown(web)
    pair(env, p[0], x[1], 0.92)  # a new file under P since the page was shown
    assemble(env.conn, env.settings)
    r = decide(web, q, [x[0]])
    assert r.status_code == 409 and r.json()["message"] == STALE
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0
    gone = decide(web, {**q, "dest": ["person", "person", "Z", None]}, [x[0]])
    assert gone.status_code == 409


def test_the_sidebar_counts_the_scene_questions(web, env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    assert 'data-nav="scene">1<' in web.get("/pre/scene").text
    assert web.get("/nav/counts").json()["scene"] == 1
    assert 'data-nav="scene">1<' in web.get("/pre/match").text  # remembered for the other pages
    decide(web, shown(web), [x[0]])
    assert web.get("/nav/counts").json()["scene"] == 0


def test_the_page_without_questions(web, env):
    html = web.get("/pre/scene").text
    assert "data-file" not in html and "シーン" in html


def test_a_busy_write_in_the_middle_leaves_no_answer(web, env, monkeypatch):  # fix round 1, I-1
    import sqlite3

    import pmm.people.pre_people as pp

    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.92)
    pair(env, p[0], x[1], 0.92)
    assemble(env.conn, env.settings)
    q = shown(web)
    real, n = pp._put, [0]

    def put(conn, row):
        n[0] += 1
        if n[0] == 2:
            raise sqlite3.OperationalError("database is locked")
        real(conn, row)

    monkeypatch.setattr(pp, "_put", put)
    r = decide(web, q, [x[0]], [x[1]])
    assert r.status_code == 503 and n[0] == 2
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0
    assert sorted(shown(web)["files"]) == sorted(x)


def test_a_pre_answer_recounts_only_the_scene(web, env, monkeypatch):  # fix round 1, I-2
    from pmm.web import navcache

    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    assert web.get("/nav/counts").json()["scene"] == 1  # the sidebar counts are remembered now
    calls, real = [0], navcache.compute

    def compute(conn):
        calls[0] += 1
        return real(conn)

    monkeypatch.setattr(navcache, "compute", compute)
    r = decide(web, shown(web), [x[0]])
    assert web.get("/nav/counts").json()["scene"] == 0 and calls[0] == 0
    assert web.post("/pre/scene/undo", r.json()["undo"]).status_code == 200
    assert web.get("/nav/counts").json()["scene"] == 1 and calls[0] == 0


def test_a_pre_links_no_is_not_asked_where_that_pre_person_goes(env):  # F-I1
    from pmm.people.pre_decisions import record_pre
    from pmm.people.pre_people import record_match

    p = env.folder("person", "P", [1])
    a = env.folder("unsorted", "A", [None] * 2)
    x = env.folder("unsorted", "X", [None])
    record_pre(env.conn, [a[1]], [x[0]], a[0], NOW)
    record_match(env.conn, a[1], "same", P, NOW)
    pair(env, p[0], x[0], 0.92)
    assemble(env.conn, env.settings)
    assert scene_questions(env.conn, env.settings) == []


def test_a_file_answered_since_the_last_assemble_is_no_target(env):  # M-2: the busy-refresh window
    from pmm.lumps.scene import scene_targets
    from pmm.people.pre_people import record_match

    p = env.folder("person", "P", [1])
    env.folder("person", "Q", [2])
    x = env.folder("unsorted", "X", [None] * 4)
    for f in x:
        pair(env, p[0], f, 0.92)
    assemble(env.conn, env.settings)
    assert scene_targets(env.conn, env.settings) == set(x)
    record_match(env.conn, x[0], "same", P, NOW)  # answers the lumps do not show yet
    record_match(env.conn, x[1], "different", Q, NOW)  # a "different" leaves it open
    record_main(env.conn, [x[2]], [], [P, Q], NOW)
    record_main(env.conn, [], [x[3]], [P, Q], NOW)
    env.conn.commit()
    assert scene_targets(env.conn, env.settings) == {x[1], x[3]}
