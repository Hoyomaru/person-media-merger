from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.structure.tree import create
from tests.structure_fixtures import StructureEnv
from tests.test_person_move import ready


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def test_preview_lists_categories_with_reasons(env, web):
    ids, cat, pid = ready(env)
    empty = create(env.conn, "空の分類", None)
    r = web.get("/moves/preview?kind=person_move")
    assert r.status_code == 200 and "人物の移動" in r.text
    assert f'value="{cat}"' in r.text and "人物がいません" in r.text
    assert f'value="{empty}" disabled' in r.text


def test_preview_with_selection_shows_counts(env, web):
    ids, cat, pid = ready(env)
    r = web.get(f"/moves/preview?kind=person_move&cats={cat}")
    assert "4 件" in r.text and "P00001_佐藤" in r.text


def test_plan_person_move_creates_batch(env, web):
    ids, cat, pid = ready(env)
    r = web.post("/moves/plan", {"kind": "person_move", "cats": [cat]})
    assert r.status_code == 200
    bid = r.json()["batch_id"]
    assert env.conn.execute("SELECT kind FROM batches WHERE id=?", (bid,)).fetchone()[0] == "person_move"
    assert web.get(f"/moves/{bid}").status_code == 200


def test_blocked_plan_400(env, web):
    ready(env)
    empty = create(env.conn, "空の分類", None)
    r = web.post("/moves/plan", {"kind": "person_move", "cats": [empty]})
    assert r.status_code == 400 and "人物がいません" in r.json()["message"]


def test_single_entry(env, web):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "S", [7])
    env.build()
    r = web.get("/moves/preview?kind=person_move&single=1")
    assert r.status_code == 200 and "1件だけの人物" in r.text and "1 件" in r.text
    r = web.post("/moves/plan", {"kind": "person_move", "single": True})
    assert r.status_code == 200


def test_history_shows_person_move(env, web):
    ids, cat, pid = ready(env)
    web.post("/moves/plan", {"kind": "person_move", "cats": [cat]})
    assert "人物の移動" in web.get("/moves").text


def test_plan_counts_files_again_first(env, web):
    from pmm.structure.persons import assign_keys
    from tests.structure_fixtures import NOW
    from tests.test_person_move import realize
    ids = env.folder("person", "A", [1] * 4)
    realize(env, ids)
    env.build()
    cat = create(env.conn, "A", None)
    assign_keys(env.conn, [("person", "A")], cat, NOW)  # nobody pressed "数え直す"
    assert "4 件" in web.get(f"/moves/preview?kind=person_move&cats={cat}").text
    r = web.post("/moves/plan", {"kind": "person_move", "cats": [cat]})
    assert r.status_code == 200
    bid = r.json()["batch_id"]
    assert env.conn.execute("SELECT COUNT(*) FROM move_ops WHERE batch_id=? AND state='planned'", (bid,)).fetchone()[0] == 4


def test_preview_and_plan_say_how_long_their_parts_took(env, web):  # for measuring C-2 on the owner's data
    ids, cat, pid = ready(env)
    timing = web.get(f"/moves/preview?kind=person_move&cats={cat}").headers["Server-Timing"]
    names = [p.split(";")[0] for p in timing.split(", ")]
    assert names[:4] == ["lumps-load", "lumps-person", "lumps-main", "pre-files"]
    assert names[-7:] == ["lumps-write", "refresh-lumps", "refresh", "check", "plan", "nav", "page"]
    assert all(";dur=" in p for p in timing.split(", "))
    r = web.post("/moves/plan", {"kind": "person_move", "cats": [cat]})
    assert r.status_code == 200 and "batch_id" in r.json()
    plan_names = [p.split(";")[0] for p in r.headers["Server-Timing"].split(", ")]
    assert plan_names[-4:] == ["lumps-write", "refresh-lumps", "refresh", "plan"]
