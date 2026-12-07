"""Stage 2: each Pre folder's faceless files are asked once, for the Pre person most of its faced files are with
(spec 2026-11-21-lumps-design 5.4)."""
from __future__ import annotations

import numpy as np
import pytest

from pmm.lumps.assemble import assemble, lump_of
from pmm.people.pre_faceless import faceless_question, folders_to_check
from tests.scene_fixtures import DINO, add_scene, alike, make_env
from tests.structure_fixtures import NOW


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    yield e
    e.dino_store.close()
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def test_folder_is_asked_when_one_pre_person_holds_most_faced_files(env):
    a = env.folder("unsorted", "X", [1] * 3 + [None] * 2)
    env.build()
    for f in a[:3]:
        link(env, f, a[0], "same")
    got = folders_to_check(env.conn, env.settings)
    assert [(g["root"], g["rel_dir"], g["anchor"], g["faceless"]) for g in got] == [("unsorted", "X", a[0], 2)]
    assert got[0]["share"] == 1.0


def test_below_the_share_is_not_asked(env):
    a = env.folder("unsorted", "X", [1, 2, 3, 4, None])
    env.build()
    link(env, a[1], a[0], "same")  # 2 of 4 faced files: below 0.6
    assert folders_to_check(env.conn, env.settings) == []


def test_no_open_faceless_file_is_not_asked(env):
    a = env.folder("unsorted", "X", [1] * 3 + [None] * 2)
    env.build()
    for f in a[:3]:
        link(env, f, a[0], "same")
    link(env, a[3], a[0], "same")
    link(env, a[4], a[0], "different")
    assert folders_to_check(env.conn, env.settings) == []


def test_person_root_folders_are_not_asked(env):
    a = env.folder("person", "P", [1] * 3 + [None])
    env.build()
    for f in a[:3]:
        link(env, f, a[0], "same")
    assert folders_to_check(env.conn, env.settings) == []


def test_more_faceless_files_first(env):
    a = env.folder("unsorted", "X", [1] * 2 + [None])
    b = env.folder("unsorted", "Y", [2] * 2 + [None] * 3)
    env.build()
    for f in a[:2]:
        link(env, f, a[0], "same")
    for f in b[:2]:
        link(env, f, b[0], "same")
    assert [g["rel_dir"] for g in folders_to_check(env.conn, env.settings)] == ["Y", "X"]


def scene_world(env):
    a = env.folder("unsorted", "X", [1] * 2 + [None] * 3)
    env.build()
    link(env, a[0], a[0], "same")
    link(env, a[1], a[0], "same")
    base = np.zeros(DINO, np.float32)
    base[0] = 1.0
    add_scene(env, a[0], base)
    add_scene(env, a[1], alike(base, 0.5, 1))
    add_scene(env, a[2], alike(base, 0.2, 2))  # unlike
    add_scene(env, a[3], alike(base, 0.9, 3))  # alike
    return a, a[0], a[3], a[2], a[4]


def test_scene_orders_and_checks(env):
    a, anchor, like, unlike, none = scene_world(env)
    q = faceless_question(env.conn, env.dino_store, env.settings, "unsorted", "X", anchor)
    assert [(f["file_id"], f["checked"]) for f in q["faceless"]] == [(like, True), (unlike, False), (none, False)]
    assert abs(q["faceless"][0]["scene"] - 0.9) < 0.01 and q["faceless"][2]["scene"] is None
    assert q["faced"] == [a[0], a[1]] and q["share"] == 1.0


def test_answered_folder_is_not_asked_again_and_unchecked_stay_open(env, web):  # Review Focus 4
    a, anchor, like, unlike, none = scene_world(env)
    html = web.get("/pre/faceless").text
    assert "このフォルダの顔なし 3 件も、この人へ？" in html and html.count("data-check checked") == 1
    assert ">未定<" in html and ">違う<" not in html  # unchecked faceless files are left undecided, not "different"
    r = web.post("/pre/faceless/decide", {"root": "unsorted", "rel_dir": "X", "anchor": anchor, "same": [like]})
    assert r.status_code == 200
    assert folders_to_check(env.conn, env.settings) == []
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, unlike)["why"] == "pre_faceless" and lump_of(env.conn, like)["id"] == lump_of(env.conn, anchor)["id"]
    assert web.post("/pre/undo", r.json()["undo"]).status_code == 200
    assert [g["rel_dir"] for g in folders_to_check(env.conn, env.settings)] == ["X"]
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links WHERE file_id=?", (like,)).fetchone()[0] == 0


def test_none_of_them_records_the_check_only(env, web):
    a, anchor, *_ = scene_world(env)
    r = web.post("/pre/faceless/decide", {"root": "unsorted", "rel_dir": "X", "anchor": anchor, "same": []})
    assert r.status_code == 200 and folders_to_check(env.conn, env.settings) == []
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 2  # only the two made above


def test_decide_rejects_a_folder_not_asked_or_a_faced_file(env, web):
    a, anchor, like, *_ = scene_world(env)
    assert web.post("/pre/faceless/decide", {"root": "unsorted", "rel_dir": "Y", "anchor": anchor,
                                             "same": []}).status_code == 409
    assert web.post("/pre/faceless/decide", {"root": "unsorted", "rel_dir": "X", "anchor": anchor,
                                             "same": [a[1]]}).status_code == 409


def test_page_without_folders(env, web):
    assert "顔なしの確認はありません" in web.get("/pre/faceless").text


def test_remembered_files_follow_new_files_and_new_faces(env):
    a = env.folder("unsorted", "X", [1] * 3 + [None])
    env.build()
    for f in a[:3]:
        link(env, f, a[0], "same")
    assert [g["faceless"] for g in folders_to_check(env.conn, env.settings)] == [1]
    env.add_media("unsorted", "X\\new.jpg")  # a new faceless file
    assert [g["faceless"] for g in folders_to_check(env.conn, env.settings)] == [2]
    env.add_face(a[3], env.vec(1))  # analysed again: it has a face now
    assert [g["faceless"] for g in folders_to_check(env.conn, env.settings)] == [1]


def test_a_file_a_scene_placed_is_not_asked(env):  # F-I2 (scene-links spec 5.4)
    from pmm.people.pre_faceless import folder_question

    p = env.folder("person", "P", [9])
    a = env.folder("unsorted", "X", [1] * 3 + [None] * 2)
    env.build()
    for f in a[:3]:
        link(env, f, a[0], "same")
    rid = env.conn.execute("INSERT INTO pre_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                           (NOW, "{}", "{}")).lastrowid
    env.conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?,?,?,0.96)",
                     (rid, min(p[0], a[3]), max(p[0], a[3])))
    env.conn.commit()
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[3])["why"] == "scene"
    assert [g["faceless"] for g in folders_to_check(env.conn, env.settings)] == [1]
    assert folder_question(env.conn, env.settings, "unsorted", "X")["open"] == [a[4]]
