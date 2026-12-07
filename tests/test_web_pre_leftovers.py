"""Spec 2026-12-06-pre-leftovers 5.3: the page of what a move left in Pre, its run, skip and the by-person count."""
from __future__ import annotations

import os
import re

import pytest

from pmm.web import lookup_cache
from tests.test_lookup_by_person_move import P, Q, pre
from tests.test_lookup_leftovers import dest, faceless, move, setup_a
from tests.test_move import Env, FakeSnapshot


@pytest.fixture
def env(tmp_path):
    lookup_cache.forget()
    e = Env(tmp_path)
    yield e
    e.conn.close()
    lookup_cache.forget()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", snapshot=FakeSnapshot())


def folders(html: str) -> list[dict]:
    """Each folder row of the page: its keys, whether it starts ticked, its places and its files."""
    out = []
    for m in re.finditer(r'<fieldset class="lo-row[^"]*"(.*?)</fieldset>', html, re.S):
        body = m.group(1)
        get = lambda k: re.search(rf'data-{k}="([^"]*)"', body).group(1)  # noqa: B023 -- used in this same iteration
        box = re.search(r"<input[^>]*data-folder[^>]*>", body).group(0)
        dests = [(re.search(r'value="([^"]*)"', t).group(1), " checked" in t)
                 for t in re.findall(r"<input[^>]*data-dest[^>]*>", body)]
        files = {int(re.search(r'value="(\d+)"', t).group(1)): " checked" in t
                 for t in re.findall(r"<input[^>]*data-file[^>]*>", body)}
        out.append({"root": get("root"), "rel": get("rel"), "mark": get("mark"), "checked": " checked" in box,
                    "dests": dests, "files": files, "body": body})
    return out


def test_page_shows_the_folder_its_place_and_its_files(env, web):  # 受け入れ条件 1, 2, 3
    ids = setup_a(env)
    r = web.get("/pre/leftovers")
    assert r.status_code == 200
    (row,) = folders(r.text)
    assert (row["root"], row["rel"], row["checked"]) == ("unsorted", "a", True)
    assert row["dests"] == [(dest(env), True)]
    assert row["files"] == {ids["none"]: True, ids["todo"]: True, ids["nobody"]: False}
    assert "Q の顔 1" in row["body"] and f"/thumbs/{ids['none']}" in row["body"]
    assert "顔なし" in row["body"] and "似た人なし" in row["body"]


def test_two_places_offer_a_choice_most_first(env, web):  # 受け入れ条件 2
    a, b, c = pre(env, "m\\1.jpg"), pre(env, "m\\2.jpg"), pre(env, "m\\3.jpg", person=Q)
    faceless(env, "m\\4.jpg")
    move(env, [a, b], "m")
    move(env, [c], "m", person=Q)
    (row,) = folders(web.get("/pre/leftovers").text)
    assert row["dests"] == [(dest(env, P), True), (dest(env, Q), False)]


def test_empty_page_says_so(env, web):
    r = web.get("/pre/leftovers")
    assert r.status_code == 200 and "移したあとの残りはありません" in r.text


def run(web, picks):
    r = web.post("/pre/leftovers/run", json={"picks": picks})
    if r.status_code == 200:
        web.client.app.state.leftover_job.thread.join(10)
    return r


def pick_of(row, dest_path=None, fids=None):
    return {"root": row["root"], "rel": row["rel"], "mark": row["mark"],
            "dest": dest_path or next(d for d, on in row["dests"] if on),
            "fids": fids if fids is not None else [f for f, on in row["files"].items() if on]}


def test_run_moves_the_ticked_files_and_the_page_follows(env, web):  # 受け入れ条件 4
    ids = setup_a(env)
    (row,) = folders(web.get("/pre/leftovers").text)
    assert run(web, [pick_of(row)]).status_code == 200
    got = web.get("/pre/leftovers/progress").json()
    assert not got["running"] and got["error"] == "" and got["run"]["moved"] == 2
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg", "3.jpg"]
    (left,) = folders(web.get("/pre/leftovers").text)  # the like-nobody file is still offered
    assert left["files"] == {ids["nobody"]: False}


def test_changed_pick_is_counted_not_moved(env, web):  # 受け入れ条件 5
    setup_a(env)
    (row,) = folders(web.get("/pre/leftovers").text)
    other = str(env.root("person") / "R")
    assert run(web, [pick_of(row, dest_path=other)]).status_code == 200
    got = web.get("/pre/leftovers/progress").json()["run"]
    assert got["changed"] == 1 and got["moved"] == 0
    assert (env.root("unsorted") / "a" / "2.jpg").exists()


def test_run_refuses_nothing_picked_a_stale_snapshot_and_a_second_run(env, web, make_web_client):  # 受け入れ条件 9
    setup_a(env)
    assert web.post("/pre/leftovers/run", json={"picks": []}).status_code == 400
    (row,) = folders(web.get("/pre/leftovers").text)
    stale = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite",
                            snapshot=FakeSnapshot(ok=False, message="古い"))
    r = stale.post("/pre/leftovers/run", json={"picks": [pick_of(row)]})
    assert r.status_code == 409 and "古い" in r.text
    job = web.client.app.state.leftover_job
    assert job.claim()  # as if one were moving
    try:
        r = web.post("/pre/leftovers/run", json={"picks": [pick_of(row)]})
        assert r.status_code == 409 and "もう移しています" in r.text
    finally:
        job.release()
    assert (env.root("unsorted") / "a" / "2.jpg").exists()


def test_skip_then_bring_back(env, web):  # 受け入れ条件 6
    setup_a(env)
    (row,) = folders(web.get("/pre/leftovers").text)
    r = web.post("/pre/leftovers/skip", json={"folders": [{k: row[k] for k in ("root", "rel", "mark")}]})
    assert r.status_code == 200 and r.json()["skipped"] == 1
    assert folders(web.get("/pre/leftovers").text) == []
    page = web.get("/pre/leftovers/skipped").text
    assert 'data-unskip' in page and 'data-rel="a"' in page
    assert web.post("/pre/leftovers/unskip", json={"folders": [{"root": "unsorted", "rel": "a"}]}).status_code == 200
    assert len(folders(web.get("/pre/leftovers").text)) == 1


def test_by_person_breakdown_counts_the_leftovers_apart(env, web):  # 受け入れ条件 7
    p = pre(env, "b\\1.jpg")
    faceless(env, "b\\2.jpg")
    faceless(env, "b\\3.jpg", analysed=False)
    move(env, [p], "b")
    faceless(env, "lone\\1.jpg")  # nothing moved from here: still 候補なし
    html = web.get("/pre/by-person").text
    left = re.search(r'<a href="/pre/leftovers">移したあとの残り</a></dt><dd class="num">([\d,]+) 件', html)
    assert left and left.group(1) == "2"
    nothing = re.search(r"ここに出ない[^<]*</dt><dd class=\"num\">([\d,]+) 件", html)
    assert nothing and nothing.group(1) == "1"


def test_nav_has_the_page(env, web):  # 受け入れ条件 8
    html = web.get("/pre/leftovers").text
    assert re.search(r'<a class="nav sub" href="/pre/leftovers" aria-current="page">移したあとの残り</a>', html)
    assert 'href="/pre/leftovers"' in web.get("/pre/by-person").text
