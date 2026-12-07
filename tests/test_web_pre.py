"""Stage 2, B for Pre: one question of tiles at a time, each tile one group shown by one file; the owner unchecks
the wrong tiles (spec 2026-11-23-pre-tiles 5.2, 5.3)."""
from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.people.pre import build_pre
from pmm.people.pre_decisions import record_pre
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def build(env, join=None):
    """`join` -1: the fixture's people (about 0 alike) are all joined into one question."""
    s = env.settings if join is None else replace(env.settings, pre=replace(env.settings.pre, ask_join=join))
    return build_pre(env.conn, s, env.face_store, now=lambda: NOW)


def first_question(env):
    """(question id, run, [candidate ids by tile rank]) of the biggest question."""
    qid, run = env.conn.execute("SELECT id, run_id FROM pre_questions ORDER BY n_files DESC, id LIMIT 1").fetchone()
    tiles = [r[0] for r in env.conn.execute("SELECT id FROM pre_candidates WHERE question_id=? ORDER BY tile_rank",
                                            (qid,))]
    return qid, run, tiles


def anchor_of(env, qid):
    return env.conn.execute("SELECT anchor_file_id FROM pre_questions WHERE id=?", (qid,)).fetchone()[0]


def decide(web, qid, run, same, different=()):
    return web.post("/pre/decide", {"question_id": qid, "run_id": run, "same": list(same),
                                    "different": list(different)})


def test_page_shows_one_tile_per_group_all_checked(env, web):
    a = env.folder("unsorted", "X", [1] * 3)
    b = env.folder("unsorted", "Y", [2] * 2)
    build(env, join=-1.0)
    qid, run, tiles = first_question(env)
    html = web.get("/pre").text
    assert html.count("data-check checked") == 2 and all(f'data-tile="{c}"' in html for c in tiles)
    assert 'data-n="3"' in html and 'data-n="2"' in html and f'data-question="{qid}"' in html
    reps = [r[0] for r in env.conn.execute("SELECT rep_file_id FROM pre_candidates ORDER BY tile_rank")]
    assert set(reps) <= set(a + b) and all(f'<img src="/thumbs/{r}"' in html for r in reps)


def test_page_without_candidates(env, web):
    html = web.get("/pre").text
    assert "pmm pre" in html and "data-check" not in html


def test_a_run_made_before_the_questions_asks_to_run_pmm_pre_again(env, web):
    env.folder("unsorted", "X", [1] * 3)
    build(env)
    env.conn.execute("UPDATE pre_candidates SET question_id=NULL")
    env.conn.execute("DELETE FROM pre_questions")
    env.conn.commit()
    html = web.get("/pre").text
    assert "pmm pre をもう一度実行してください" in html and "data-check" not in html


def test_approve_with_one_tile_unchecked_writes_same_and_different(env, web):
    a = env.folder("unsorted", "X", [1] * 3)
    b = env.folder("unsorted", "Y", [2] * 2)
    build(env, join=-1.0)
    qid, run, (ta, tb) = first_question(env)
    anchor = anchor_of(env, qid)
    r = decide(web, qid, run, [ta], [tb])
    assert r.status_code == 200
    got = {f: (v, x) for f, x, v in env.conn.execute("SELECT file_id, anchor_file_id, verdict FROM pre_links")}
    assert {f: got[f] for f in a} == {f: ("same", anchor) for f in a}
    assert {f: got[f] for f in b} == {f: ("different", anchor) for f in b}
    assert web.post("/pre/undo", r.json()["undo"]).status_code == 200
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 0


def test_decided_question_leaves_the_queue(env, web):
    env.folder("unsorted", "X", [1] * 3)
    env.folder("unsorted", "Y", [2] * 2)
    build(env)
    qid, run, tiles = first_question(env)
    decide(web, qid, run, tiles)
    html = web.get("/pre").text
    assert f'data-question="{qid}"' not in html and "このまとまりは同じ人？" in html


def test_these_too_title_and_samples(env, web):
    env.folder("unsorted", "X", [1] * 3)
    build(env)
    qid, run, tiles = first_question(env)
    decide(web, qid, run, tiles)
    env.folder("unsorted", "Y", [1] * 2)
    build(env)
    html = web.get("/pre").text
    assert "この 2 件も、すでに決めた人と同じ？" in html and html.count('class="sample"') == 3


def test_decide_rejects_a_tile_not_in_the_question(env, web):
    env.folder("unsorted", "X", [1] * 3)
    env.folder("unsorted", "Y", [2] * 2)
    build(env)
    qid, run, tiles = first_question(env)
    other = env.conn.execute("SELECT id FROM pre_candidates WHERE question_id<>?", (qid,)).fetchone()[0]
    assert decide(web, qid, run, tiles + [other]).status_code == 409
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 0


def test_decide_rejects_an_old_run(env, web):  # Review Focus 5
    env.folder("unsorted", "X", [1] * 3)
    build(env)
    qid, run, tiles = first_question(env)
    build(env)
    r = decide(web, qid, run, tiles)
    assert r.status_code == 409 and "作り直されました" in r.json()["message"]


def test_decide_rejects_a_tile_answered_elsewhere(env, web):  # Review Focus 5
    a = env.folder("unsorted", "X", [1] * 3)
    b = env.folder("unsorted", "Y", [2] * 2)
    build(env, join=-1.0)
    qid, run, (ta, tb) = first_question(env)
    record_pre(env.conn, b, [], b[0], "2026-11-22T00:00:00")  # every file of tile b answered since
    assert decide(web, qid, run, [ta, tb]).status_code == 409
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links WHERE file_id IN (?,?,?)", tuple(a)).fetchone()[0] == 0


def test_decide_rejects_a_tile_on_both_sides(env, web):
    env.folder("unsorted", "X", [1] * 3)
    build(env)
    qid, run, tiles = first_question(env)
    assert decide(web, qid, run, tiles, tiles).status_code == 400
    assert decide(web, qid, run, []).status_code == 400


def test_stale_undo_leaves_a_newer_answer(env, web):
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    qid, run, tiles = first_question(env)
    old = decide(web, qid, run, tiles).json()["undo"]
    record_pre(env.conn, [], [a[1]], anchor_of(env, qid), "2026-11-22T00:00:00")  # changed elsewhere since
    r = web.post("/pre/undo", old)
    assert r.json()["skipped"] == [a[1]]
    assert env.conn.execute("SELECT verdict FROM pre_links WHERE file_id=?", (a[1],)).fetchone()[0] == "different"


def test_record_replaces_and_undo_restores_the_earlier_answer(env):
    a = env.folder("unsorted", "X", [1] * 2)
    first = record_pre(env.conn, [a[1]], [], a[0], "2026-11-21T01:00:00")
    second = record_pre(env.conn, [], [a[1]], a[0], "2026-11-21T02:00:00")
    assert first["replaced"] == [] and [r["verdict"] for r in second["replaced"]] == ["same"]
    from pmm.people.pre_decisions import undo_pre

    assert undo_pre(env.conn, second["rows"], second["replaced"]) == []
    assert [r[0] for r in env.conn.execute("SELECT verdict FROM pre_links")] == ["same"]


def test_sidebar_links(env, web):  # spec 2026-11-27-current-flow: listed only while an old Pre screen is open
    assert 'href="/pre/faceless"' not in web.get("/").text
    html = web.get("/pre").text
    assert 'href="/pre"' in html and 'href="/pre/faceless"' in html


def test_busy_refresh_keeps_the_answer_and_its_undo(env, web, monkeypatch):
    import sqlite3

    import pmm.lumps.pre_fresh as pf
    from pmm.lumps.assemble import assemble, lump_of

    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    assemble(env.conn, env.settings)
    qid, run, tiles = first_question(env)

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(pf, "assemble", locked)
        r = decide(web, qid, run, tiles)
        assert r.status_code == 200 and r.json()["stale"] is True and r.json()["undo"]["rows"]
        assert len({lump_of(env.conn, f)["id"] for f in a}) == 3  # not joined yet
    web.get("/pre")  # the next page load repairs the lumps
    assert len({lump_of(env.conn, f)["id"] for f in a}) == 1
    with monkeypatch.context() as m:
        m.setattr(pf, "assemble", locked)
        u = web.post("/pre/undo", r.json()["undo"])
        assert u.status_code == 200 and u.json()["stale"] is True
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 0
    web.post("/pre/undo", {"rows": [], "replaced": []})  # the next answer repairs them too
    assert len({lump_of(env.conn, f)["id"] for f in a}) == 3


def test_busy_decide_is_503_and_writes_nothing(env, web, monkeypatch):
    import sqlite3

    import pmm.web.routes_pre as rp

    env.folder("unsorted", "X", [1] * 3)
    build(env)
    qid, run, tiles = first_question(env)

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rp, "record_pre", locked)
    r = decide(web, qid, run, tiles)
    assert r.status_code == 503 and "使用中" in r.json()["message"]


def test_busy_undo_is_503(env, web, monkeypatch):
    import sqlite3

    import pmm.web.routes_pre as rp

    env.folder("unsorted", "X", [1] * 3)
    build(env)
    qid, run, tiles = first_question(env)
    r = decide(web, qid, run, tiles)

    def locked(*args, **kw):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rp, "undo_pre", locked)
    u = web.post("/pre/undo", r.json()["undo"])
    assert u.status_code == 503 and "使用中" in u.json()["message"]


# --- Stage 3, Task 9: answering keeps the place in the list ---

def _link(env, f, anchor):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, "same", NOW))
    env.conn.commit()


def test_faceless_page_keeps_its_place_after_an_answer(env, web):
    folders = {}
    for name, seed, faceless in (("X", 1, 4), ("Y", 2, 3), ("Z", 3, 2)):  # asked in this order: most faceless first
        folders[name] = env.folder("unsorted", name, [seed] * 2 + [None] * faceless)
    env.build()
    for a in folders.values():
        for f in a[:2]:
            _link(env, f, a[0])
    key = {n: f"unsorted|{n}|{a[0]}" for n, a in folders.items()}
    html = web.get("/pre/faceless", params={"item": key["Y"]}).text
    assert 'data-pos="1"' in html
    r = web.post("/pre/faceless/decide", {"root": "unsorted", "rel_dir": "Y", "anchor": folders["Y"][0], "same": []})
    assert r.status_code == 200
    html = web.get("/pre/faceless", params={"after": key["Y"], "at": 1}).text
    assert f'data-item="{key["Z"]}"' in html  # the old 3rd, now at the 2nd place; not the 1st
    html = web.get("/pre/faceless", params={"after": key["Y"], "at": 5}).text
    assert f'data-item="{key["Z"]}"' in html  # past the end: the last
    html = web.get("/pre/faceless", params={"after": key["X"], "at": 0}).text
    assert f'data-item="{key["Z"]}"' in html  # `after` still listed: the next one


def test_groups_page_keeps_its_place_when_after_is_gone(env, web):
    env.folder("unsorted", "X", [1] * 3)
    env.folder("unsorted", "Y", [2] * 2)
    build(env)
    ids = [r[0] for r in env.conn.execute("SELECT id FROM pre_questions ORDER BY n_files DESC, id")]
    html = web.get("/pre", params={"item": ids[1]}).text
    assert 'data-pos="1"' in html
    html = web.get("/pre", params={"after": 999999, "at": 1}).text  # `after` from an older run
    assert f'data-question="{ids[1]}"' in html


def test_samples_never_come_from_another_group(env, web):  # deferred minor 1
    a = env.folder("unsorted", "X", [1] * 3)
    b = env.folder("unsorted", "Y", [2] * 2)
    build(env, join=-1.0)
    qid, run, _ = first_question(env)
    anchor = anchor_of(env, qid)
    record_pre(env.conn, a, [], b[0], "2026-11-22T00:00:00")  # the anchor's own tile answered elsewhere since
    html = web.get("/pre").text
    samples = html.split('class="pre-known"', 1)[1].split("</section>", 1)[0]
    assert f'src="/thumbs/{anchor}"' in samples and not any(f'src="/thumbs/{f}"' in samples for f in b)
