from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.people.build import build
from pmm.people.decisions import record
from tests.people_fixtures import PeopleEnv

A, B, C = ("person", "A"), ("unsorted", "B"), ("person", "C")


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def pair(env, a, b, verdict, when):
    return record(env.conn, kind="pair", a=a, b=b, verdict=verdict, score=0.6, now=when)


def run(env):
    build(env.conn, env.settings, env.face_store, use_gpu=False, note=lambda s: None, now=lambda: "2026-11-14T09:00:00")


def test_list_newest_first_and_paged(env, web):
    env.folder("person", "A", [1] * 4)
    env.folder("unsorted", "B", [1] * 4)
    run(env)
    ids = [pair(env, ("person", f"X{i:02d}"), ("person", f"Y{i:02d}"), "different", f"2026-11-14T10:{i:02d}:00")
           for i in range(35)]
    r = web.get("/people/decisions?lane=pairs")
    assert r.status_code == 200 and "判断の一覧" in r.text
    assert r.text.index("X34") < r.text.index("X33")  # newest first
    assert "X04" not in r.text and "start=30" in r.text  # 30 per page by default
    r2 = web.get("/people/decisions?lane=pairs&start=30")
    assert "X04" in r2.text and "X34" not in r2.text
    assert f'data-decision="{ids[0]}"' in r2.text
    assert "別の人" in r.text and "0.60" in r.text


def test_undo_from_list_keeps_others(env, web):
    d1 = pair(env, A, B, "same", "2026-11-14T10:00:00")
    d2 = pair(env, B, C, "different", "2026-11-14T10:01:00")
    d3 = pair(env, ("person", "D"), ("person", "E"), "same", "2026-11-14T10:02:00")
    assert web.post(f"/people/decisions/{d2}/undo").status_code == 200
    left = {r[0] for r in env.conn.execute("SELECT id FROM people_decisions")}
    assert left == {d1, d3}


def test_split_endpoint(env, web):
    pair(env, A, B, "same", "2026-11-14T10:00:00")
    bc = pair(env, B, C, "same", "2026-11-14T10:01:00")
    assert sorted(web.get(f"/people/decisions/{bc}/split").json()["split"]) == [1, 2]
    diff = pair(env, A, ("person", "Z"), "different", "2026-11-14T10:02:00")
    assert web.get(f"/people/decisions/{diff}/split").json() == {"split": None}


def test_missing_folder_row_is_labelled(env, web):
    env.folder("person", "A", [1] * 4)
    run(env)
    pair(env, A, ("unsorted", "GONE"), "same", "2026-11-14T10:00:00")
    t = web.get("/people/decisions?lane=pairs").text
    assert "対象のファイルがないフォルダ" in t


def test_other_lanes_list_their_decisions(env, web):
    fid = env.add_media("person", "A\\x.jpg", faces=[env.vec(1)])
    record(env.conn, kind="mix", a=A, file_id=fid, verdict="outsider", score=0.1, now="2026-11-14T10:00:00")
    record(env.conn, kind="kind", a=C, verdict="multi", score=0.7, now="2026-11-14T10:00:00")
    assert "別人" in web.get("/people/decisions?lane=mix").text and "x.jpg" in web.get("/people/decisions?lane=mix").text
    assert "複数人" in web.get("/people/decisions?lane=kinds").text
    assert "まだ判断はありません" in web.get("/people/decisions?lane=files").text


def test_page_size_is_chosen_and_kept(env, web):
    for i in range(35):
        pair(env, ("person", f"X{i:02d}"), ("person", f"Y{i:02d}"), "different", f"2026-11-14T10:{i:02d}:00")
    r = web.get("/people/decisions?lane=pairs&size=50")
    assert r.status_code == 200 and "X00" in r.text and "start=50" not in r.text
    assert web.client.cookies.get("pmm_page_size") == "50"
    assert "X00" in web.get("/people/decisions?lane=pairs").text  # the choice stays
    assert web.get("/people/decisions?lane=pairs&size=7").status_code == 400
