"""Spec 2026-11-27-pre-by-person 4.2, 4.3: the by-person pages and their move, undo and open."""
from __future__ import annotations

import os
import re

import pytest

from pmm.web import lookup_cache
from tests.test_lookup_by_person_move import P, Q, pre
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


def person_url(person=P) -> str:
    return f"/pre/by-person/person?root={person[0]}&dir={person[1]}"


def rows(html: str) -> list[dict]:
    """The picks the page offers: one per checkbox, its values and whether it starts ticked."""
    out = []
    for m in re.finditer(r"<input[^>]*data-pick[^>]*>", html):
        tag = m.group(0)
        get = lambda k: re.search(rf'data-{k}="([^"]*)"', tag).group(1)  # noqa: B023 -- used in this same iteration
        out.append({"root": get("root"), "rel": get("rel"), "tier": get("tier"), "mark": get("mark"),
                    "checked": " checked" in tag})
    return out


def setup_three(env):
    pre(env, "sure\\1.jpg")  # 高, P only → 確実
    pre(env, "sure\\2.jpg")
    for i in range(3):
        pre(env, f"mid\\{i}.jpg", score=0.65)  # 中
    pre(env, "q\\1.jpg", person=Q)
    pre(env, "q\\2.jpg", person=Q)


def test_list_shows_people_with_counts(env, web):
    setup_three(env)
    html = web.get("/pre/by-person").text
    assert "人物ごとにまとめて移す" in html
    assert person_url(P).replace("&", "&amp;") in html and person_url(Q).replace("&", "&amp;") in html
    assert re.search(r"確実\D*1", html) and re.search(r"中\D*1", html)


def test_person_page_rows_and_default_ticks(env, web):
    setup_three(env)
    r = web.get(person_url(P))
    assert r.status_code == 200
    got = {x["rel"]: x for x in rows(r.text)}
    assert set(got) == {"sure", "mid"}
    assert got["sure"]["tier"] == "確実" and got["sure"]["checked"]
    assert got["mid"]["tier"] == "中" and not got["mid"]["checked"]
    assert "P の予定に入れる" in r.text


def test_person_without_folders_says_so(env, web):
    setup_three(env)
    r = web.get("/pre/by-person/person?root=person&dir=nobody")
    assert r.status_code == 200 and "もうありません" in r.text


def test_plan_reports_changed(env, web):
    setup_three(env)
    (pick,) = [x for x in rows(web.get(person_url(P)).text) if x["rel"] == "sure"]
    picks = [{k: pick[k] for k in ("root", "rel", "tier", "mark")} | {"mark": "0" * 16}]
    r = web.post("/pre/by-person/plan", json={"root": P[0], "dir": P[1], "picks": picks})
    assert r.status_code == 200 and r.json() == {"added": 0, "changed": 1}
    assert (env.root("unsorted") / "sure" / "1.jpg").exists()


def test_open_rejects_outside_paths(env, web):
    opened = []
    web.client.app.state.open_folder = opened.append
    assert web.post("/pre/by-person/open", json={"path": r"C:\Windows"}).status_code == 400
    inside = str(env.root("unsorted") / "sure")
    os.makedirs(inside, exist_ok=True)  # only folders are opened
    assert web.post("/pre/by-person/open", json={"path": inside}).status_code == 200
    assert opened == [inside]


def test_follow_moves_the_side_explorer_inside_the_roots_only(env, web):  # 2026-11-29
    followed = []
    web.client.app.state.follower = type("F", (), {"follow": staticmethod(followed.append)})()
    assert web.post("/pre/by-person/follow", json={"path": r"C:\Windows"}).status_code == 400
    inside = str(env.root("unsorted") / "sure")
    assert web.post("/pre/by-person/follow", json={"path": inside}).status_code == 200
    # the path checked is the path followed: normalized, never the raw one
    assert web.post("/pre/by-person/follow", json={"path": inside + "\\x\\..\\"}).status_code == 200
    assert followed == [inside, inside]


def test_the_follower_is_made_with_the_app_and_starts_its_thread_on_the_first_ask(env, web):
    from pmm.lookup.explorer import Follower

    follower = web.client.app.state.follower
    assert isinstance(follower, Follower) and not follower.started


def test_person_page_offers_follow(env, web):
    setup_three(env)
    assert "data-follow" in web.get(person_url(P)).text


def test_sidebar_and_home_link(env, web):
    assert 'href="/pre/by-person"' in web.get("/").text
    assert 'href="/pre/by-person"' in web.get("/moves").text


def test_person_page_after_the_last_folder_moved(env, web):  # final review Important 1
    setup_three(env)
    picks = [{k: x[k] for k in ("root", "rel", "tier", "mark")} for x in rows(web.get(person_url(Q)).text)]
    assert web.post("/pre/by-person/plan", json={"root": Q[0], "dir": Q[1], "picks": picks}).json()["added"] >= 1
    assert web.post("/pre/by-person/plan/run", json={}).status_code == 200
    web.client.app.state.bp_job.thread.join(10)
    assert web.get("/pre/by-person/plan/progress").json()["run"]["moved"] == 2
    r = web.get(person_url(Q))
    assert r.status_code == 200 and "もうありません" in r.text and 'href="/pre/by-person"' in r.text


def test_close_runner_up_starts_unticked(env, web):  # 2026-11-29
    fid = pre(env, r"close\1.jpg", score=0.72)
    env.conn.execute("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score) VALUES (?,1,?,?,0.70)",
                     (fid, Q[0], Q[1]))
    env.conn.commit()
    pre(env, r"clear\1.jpg", score=0.72)
    r = web.get(person_url(P))
    got = {x["rel"]: x for x in rows(r.text)}
    assert got["close"]["tier"] == "高" and not got["close"]["checked"]
    assert got["clear"]["tier"] == "確実" and got["clear"]["checked"]
    assert "2位と近い" in r.text


def test_row_tells_what_stays(env, web):  # 2026-11-29
    for rel in (r"m\1.jpg", r"m\2.jpg", r"m\3.jpg"):
        pre(env, rel)
    env.add("unsorted", r"m\bare.jpg", b"no face")
    html = web.get(person_url(P)).text
    assert 'data-n="3"' in html and "3 件を移す" in html and "1 件は Pre に残す（未解析 1）" in html


def test_row_says_why_files_stay(env, web):  # 2026-11-29: the reasons without 中を見る
    for rel in (r"m\1.jpg", r"m\2.jpg", r"m\3.jpg", r"m\4.jpg"):
        pre(env, rel)
    pre(env, r"m\q.jpg", person=Q)
    pre(env, r"m\low.jpg", score=0.4)
    env.add("unsorted", r"m\bare.jpg", b"no face")
    html = web.get(person_url(P)).text
    assert "3 件は Pre に残す（Q の顔 1・似た人なし 1・未解析 1）" in html


def test_row_shows_its_files_and_offers_whole(env, web):  # 2026-11-29
    ids = [pre(env, rel) for rel in (r"m\1.jpg", r"m\2.jpg", r"m\3.jpg")]
    bare = env.add("unsorted", r"m\bare.jpg", b"no face")
    html = web.get(person_url(P)).text
    for fid in ids + [bare]:
        assert f'src="/thumbs/{fid}"' in html
    assert "中を見る" in html and "未解析" in html
    assert re.search(r'<input[^>]*data-whole[^>]*data-n="4"', html)


def test_move_with_whole(env, web):
    for rel in (r"m\1.jpg", r"m\2.jpg", r"m\3.jpg"):
        pre(env, rel)
    env.add("unsorted", r"m\bare.jpg", b"no face")
    (x,) = rows(web.get(person_url(P)).text)
    pick = {k: x[k] for k in ("root", "rel", "tier", "mark")} | {"whole": True}
    r = web.post("/pre/by-person/plan", json={"root": P[0], "dir": P[1], "picks": [pick]})
    assert r.status_code == 200 and r.json()["added"] == 1
    assert web.post("/pre/by-person/plan/run", json={}).status_code == 200
    web.client.app.state.bp_job.thread.join(10)
    assert web.get("/pre/by-person/plan/progress").json()["run"]["moved"] == 4



def put_in_plan(web, person=P):
    picks = [{k: x[k] for k in ("root", "rel", "tier", "mark")} for x in rows(web.get(person_url(person)).text)
             if x["checked"]]
    return web.post("/pre/by-person/plan", json={"root": person[0], "dir": person[1], "picks": picks})


def test_plan_then_run_in_the_background(env, web):  # 2026-11-29 予定制
    setup_three(env)
    r = put_in_plan(web)
    assert r.status_code == 200 and r.json() == {"added": 1, "changed": 0}
    assert os.path.exists(env.root("unsorted") / "sure" / "1.jpg")  # nothing moved yet
    page = web.get(person_url(P)).text
    assert "予定済み" in page and "予定: 1 フォルダ・2 件" in page
    assert [x["rel"] for x in rows(page)] == ["mid"]  # the planned row has no checkbox any more
    plan = web.get("/pre/by-person/plan").text
    assert "まとめて移す（2 件）" in plan and "sure" in plan
    assert web.post("/pre/by-person/plan/run", json={}).status_code == 200
    web.client.app.state.bp_job.thread.join(10)
    got = web.get("/pre/by-person/plan/progress").json()
    assert not got["running"] and got["error"] == "" and got["run"]["moved"] == 2
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg"]
    assert "予定はありません" in web.get("/pre/by-person/plan").text


def test_unplan_and_empty_run(env, web):
    setup_three(env)
    put_in_plan(web)
    assert web.post("/pre/by-person/plan/remove", json={"folders": [{"root": "unsorted", "rel": "sure"}]}).status_code == 200
    assert "予定済み" not in web.get(person_url(P)).text
    assert web.post("/pre/by-person/plan/run", json={}).status_code == 400


def test_run_needs_a_fresh_snapshot(env, make_web_client):
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", snapshot=FakeSnapshot(ok=False, message="古い"))
    setup_three(env)
    put_in_plan(web)
    r = web.post("/pre/by-person/plan/run", json={})
    assert r.status_code == 409 and "古い" in r.text
    assert os.path.exists(env.root("unsorted") / "sure" / "1.jpg")


def test_skip_then_bring_back(env, web):  # 2026-11-29 見送る
    setup_three(env)
    mid = next(x for x in rows(web.get(person_url(P)).text) if x["rel"] == "mid")
    r = web.post("/pre/by-person/skip", json={"root": P[0], "dir": P[1],
                                              "folders": [{"root": mid["root"], "rel": "mid", "mark": mid["mark"]}]})
    assert r.status_code == 200 and r.json() == {"skipped": 1, "changed": 0}
    assert [x["rel"] for x in rows(web.get(person_url(P)).text)] == ["sure"]
    assert "見送ったフォルダ（1）" in web.get("/pre/by-person").text
    page = web.get("/pre/by-person/skipped").text
    assert "data-unskip" in page and "mid" in page
    assert web.post("/pre/by-person/unskip", json={"folders": [{"root": mid["root"], "rel": "mid"}]}).status_code == 200
    assert sorted(x["rel"] for x in rows(web.get(person_url(P)).text)) == ["mid", "sure"]


def test_person_page_offers_skip(env, web):
    setup_three(env)
    html = web.get(person_url(P)).text
    assert "data-skip-rest" in html and html.count("data-skip ") == 2


def test_row_marks_mixed_and_faceless(env, web):  # 2026-11-30: 混在 = another person's face; 顔なし入り otherwise
    for rel in (r"a\1.jpg", r"a\2.jpg", r"a\3.jpg"):
        pre(env, rel)
    pre(env, r"a\q.jpg", person=Q)
    for rel in (r"b\1.jpg", r"b\2.jpg"):
        pre(env, rel)
    env.add("unsorted", r"b\bare.jpg", b"no face")
    pre(env, r"c\1.jpg")
    html = web.get(person_url(P)).text
    mark = lambda rel: re.search(rf'data-rel="{rel}".*?</label>', html, re.S).group(0)
    assert ">混在</span>" in mark("a") and "bp-mixed" in mark("a")
    assert ">顔なし入り</span>" in mark("b") and "bp-mixed" not in mark("b")
    assert "bp-kind" not in mark("c")


def setup_marks(env):
    for rel in (r"a\1.jpg", r"a\2.jpg", r"a\3.jpg"):
        pre(env, rel)
    pre(env, r"a\q.jpg", person=Q)  # 混在
    for rel in (r"b\1.jpg", r"b\2.jpg"):
        pre(env, rel)
    env.add("unsorted", r"b\bare.jpg", b"no face")  # 顔なし入り
    pre(env, r"c\1.jpg")  # no mark


def test_person_page_filters_by_mark(env, web):  # 2026-11-30 画面で分ける
    setup_marks(env)
    html = web.get(person_url(P)).text
    for word in ("すべて（3）", "混在（1）", "顔なし入り（1）", "印なし（1）"):
        assert word in html
    assert 'data-kind="混在"' in html and 'data-kind="顔なし入り"' in html and 'data-kind=""' in html


def test_list_counts_marks_per_person(env, web):
    setup_marks(env)
    html = web.get("/pre/by-person").text
    assert "全員の混在フォルダ（1）" in html and "全員の顔なし入りフォルダ（1）" in html
    assert "kind=%E6%B7%B7%E5%9C%A8" in html  # the person's 混在 count links to the filtered page


def test_kind_page_lists_every_persons_rows(env, web):
    setup_marks(env)
    html = web.get("/pre/by-person/kind", params={"k": "混在"}).text
    assert "全員の混在フォルダ（1）" in html and "Q の顔 1" in html and "data-follow-area" in html
    assert web.get("/pre/by-person/kind", params={"k": "顔なし入り"}).text.count("<li>") == 1
    assert web.get("/pre/by-person/kind", params={"k": "x"}).status_code == 400


def test_mixed_rows_start_unticked(env, web):  # 2026-11-30: 混在 is not ticked by default
    setup_marks(env)
    got = {x["rel"]: x["checked"] for x in rows(web.get(person_url(P)).text)}
    assert got == {"a": False, "b": True, "c": True}


def test_sure_page_lists_every_persons_sure_rows(env, web):  # 2026-11-30 全員の確実
    setup_three(env)
    html = web.get("/pre/by-person").text
    assert "/pre/by-person/sure" in html
    page = web.get("/pre/by-person/sure").text
    got = rows(page)
    assert {(x["rel"], x["tier"]) for x in got} == {("sure", "確実"), ("q", "確実")}
    assert all(x["checked"] for x in got) and "bp-sure" in page


def test_sure_page_leaves_out_planned_rows(env, web):
    setup_three(env)
    assert put_in_plan(web).status_code == 200
    got = {x["rel"] for x in rows(web.get("/pre/by-person/sure").text)}
    assert got == {"q"}


def test_sure_page_leaves_mixed_unticked(env, web, monkeypatch):
    import pmm.web.routes_pre_people as routes

    setup_three(env)
    monkeypatch.setattr(routes, "mix_kind", lambda w: "混在")
    got = rows(web.get("/pre/by-person/sure").text)
    assert got and not any(x["checked"] for x in got)


def test_all_people_page_offers_high_unticked(env, web):  # 2026-12-01: 高 too, never ticked at first
    fid = pre(env, r"close\1.jpg", score=0.72)
    env.conn.execute("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score) VALUES (?,1,?,?,0.70)",
                     (fid, Q[0], Q[1]))
    env.conn.commit()
    pre(env, r"clear\1.jpg", score=0.72)
    assert "/pre/by-person/sure?t=%E9%AB%98" in web.get("/pre/by-person").text
    r = web.get("/pre/by-person/sure", params={"t": "高"})
    got = rows(r.text)
    assert [(x["rel"], x["tier"], x["checked"]) for x in got] == [("close", "高", False)]
    assert "2位と近い" in r.text and "確実（1）" in r.text and "高（1）" in r.text
    assert web.get("/pre/by-person/sure", params={"t": "中"}).status_code == 400


def test_plan_page_shows_progress_above_the_list(env, web):  # 2026-12-01
    setup_three(env)
    put_in_plan(web)
    html = web.get("/pre/by-person/plan").text
    assert html.index('id="bp-progress"') < html.index("data-plan")


def test_list_breaks_down_what_is_left_in_pre(env, web):  # 2026-12-01: Pre -> 0, by why
    from pmm.lookup.by_person import group_by_person, hidden, planned, pre_breakdown

    setup_three(env)
    env.add("unsorted", r"none\bare.jpg", b"no face")  # no candidate
    put_in_plan(web, Q)
    html = web.get("/pre/by-person").text
    assert "Pre の残り" in html and "予定に入れた" in html
    index = lookup_cache.get_index(env.conn, env.settings)
    hide = hidden(env.conn)
    got = pre_breakdown(index, group_by_person(index, hide), hide, planned(env.conn))
    assert sum(n for _, n in got.values()) == len(index.files)
    assert got["予定"] == (1, 2) and got["候補なし"] == (1, 1) and got["中"] == (1, 3)


def test_all_people_page_offers_whole_on_rows_that_leave_files(env, web):  # 2026-12-01
    setup_marks(env)
    html = web.get("/pre/by-person/sure", params={"t": "確実"}).text + web.get("/pre/by-person/sure", params={"t": "高"}).text
    assert "data-whole" in html and "全部移す（残す 1 件も）" in html
    assert "data-whole" in html and ' data-whole data-n="1"' not in html  # only rows with files to leave


def test_run_that_cannot_open_the_database_is_not_left_running(env, web):
    """The run's own thread opens the database; when that fails (locked) the page must not say もう移しています
    until pmm serve restarts. The error is shown and the plan can be run again."""
    import sqlite3

    setup_three(env)
    put_in_plan(web)
    st = web.client.app.state
    real = st.conn_factory
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:  # the first is the route's own check, the second the run's thread
            raise sqlite3.OperationalError("database is locked")
        return real()

    st.conn_factory = flaky
    assert web.post("/pre/by-person/plan/run", json={}).status_code == 200
    st.bp_job.thread.join(10)
    got = web.get("/pre/by-person/plan/progress").json()
    assert not got["running"] and "database is locked" in got["error"]
    assert web.post("/pre/by-person/plan/run", json={}).status_code == 200  # not もう移しています
    st.bp_job.thread.join(10)
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg"]


def test_two_runs_at_once_start_only_one(env, web):
    """A double click: the check that nothing runs and the mark that it now runs are one step, so a second
    request answers もう移しています instead of starting a second thread."""
    import threading

    setup_three(env)
    put_in_plan(web)
    st = web.client.app.state
    entered, gate = threading.Event(), threading.Event()
    real = st.snapshot_factory

    class SlowSnapshot:  # the first request waits inside its snapshot check until the gate opens
        def __init__(self):
            self.inner = real()

        def check(self):
            entered.set()
            gate.wait(3)
            return self.inner.check()

    st.snapshot_factory = SlowSnapshot
    codes: list[int] = []
    first = threading.Thread(target=lambda: codes.append(web.post("/pre/by-person/plan/run", json={}).status_code))
    first.start()
    assert entered.wait(5)  # the first request is between its check and its start
    second = web.post("/pre/by-person/plan/run", json={})
    gate.set()
    first.join(10)
    st.bp_job.thread.join(10)
    assert sorted(codes + [second.status_code]) == [200, 409]
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg"]

def test_the_click_to_move_of_before_the_plan_is_gone(env, web):  # 2026-12-03: nothing used it any more
    assert web.post("/pre/by-person/move", json={"root": "x", "dir": "y", "picks": []}).status_code in (404, 405)
    assert web.post("/pre/by-person/undo", json={"batch_ids": [1]}).status_code in (404, 405)


def test_open_only_opens_folders(env, web):
    """A file inside Pre (a .lnk, a .bat) would be launched by explorer.exe: only folders are opened."""
    opened = []
    web.client.app.state.open_folder = opened.append
    f = env.root("unsorted") / "x" / "run.bat"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("echo hi")
    assert web.post("/pre/by-person/open", json={"path": str(f)}).status_code == 400
    assert opened == []
