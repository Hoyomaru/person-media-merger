"""Stage 3: Pre files of two or more people (and borderline ones) are asked by the people in them."""
from __future__ import annotations

import json

import pytest

from pmm.lumps.assemble import assemble, lump_of
from pmm.people.pre import build_pre
from pmm.people.pre_main import record_main, undo_main
from tests.structure_fixtures import NOW, StructureEnv
from tests.test_structure_members import two_people_file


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


def cands(env):
    return [tuple(r) for r in env.conn.execute("SELECT people, borderline, n_open FROM pre_main_candidates ORDER BY id")]


def cand_files(env, cid):
    return sorted(r[0] for r in env.conn.execute(
        "SELECT file_id FROM pre_main_candidate_files WHERE candidate_id=?", (cid,)))


def pair_world(env):
    env.folder("person", "P", [1] * 4)
    env.folder("person", "Q", [2] * 4)
    f1 = two_people_file(env, "Z", big=100.0, small=97.5, root="unsorted")
    f2 = two_people_file(env, "Z2", big=100.0, small=98.0, root="unsorted")  # one two.jpg per folder
    env.build()
    return f1, f2


def test_two_people_files_are_asked_by_their_pair(env):
    pair_world(env)
    st = build(env)
    assert cands(env) == [('[["person", "P"], ["person", "Q"]]', 0, 2)]
    assert st["main_groups"] == 1 and st["main_files"] == 2 and st["main_borderline"] == 0


def test_answer_makes_a_combo_lump_and_different_is_not_asked_again(env, web):
    f1, f2 = pair_world(env)
    build(env)
    cid, run = env.conn.execute("SELECT id, run_id FROM pre_main_candidates").fetchone()
    r = web.post("/pre/main/decide", {"candidate_id": cid, "run_id": run, "same": [f1], "different": [f2]})
    assert r.status_code == 200
    lump = lump_of(env.conn, f1)
    assert lump["dest"] == "combo" and lump["why"] == "pre_main"
    assert json.loads(lump["combo"]) == [["person", "P"], ["person", "Q"]]
    assert lump_of(env.conn, f2)["dest"] == "undecided"
    assert "data-candidate" not in web.get("/pre/main").text  # both answered
    assemble(env.conn, env.settings, env.face_store)  # a full assemble keeps it
    assert lump_of(env.conn, f1)["why"] == "pre_main"
    build(env)
    assert cands(env) == []  # f1 answered same, f2 said not to be this pair


def test_undo_takes_the_answer_back(env, web):
    f1, f2 = pair_world(env)
    build(env)
    cid, run = env.conn.execute("SELECT id, run_id FROM pre_main_candidates").fetchone()
    r = web.post("/pre/main/decide", {"candidate_id": cid, "run_id": run, "same": [f1, f2], "different": []})
    u = web.post("/pre/main/undo", r.json()["undo"])
    assert u.status_code == 200 and u.json()["skipped"] == []
    assert env.conn.execute("SELECT COUNT(*) FROM pre_main_links").fetchone()[0] == 0
    assert lump_of(env.conn, f1)["dest"] == "undecided"
    assert f'data-candidate="{cid}"' in web.get("/pre/main").text


def test_borderline_is_one_file(env):
    env.folder("person", "P", [1] * 4)
    env.folder("person", "Q", [2] * 4)
    edge = two_people_file(env, "W", big=100.0, small=74.2, root="unsorted")
    env.build()
    st = build(env)
    (cid, people, borderline, n_open), = env.conn.execute(
        "SELECT id, people, borderline, n_open FROM pre_main_candidates").fetchall()
    assert borderline == 1 and n_open == 1 and cand_files(env, cid) == [edge]
    assert json.loads(people) == [["person", "P"], ["person", "Q"]] and st["main_borderline"] == 1


def test_faces_of_nobody_are_not_asked(env):
    env.folder("person", "P", [1] * 4)
    fid = env.add_media("unsorted", "Z\\two.jpg")
    env.add_face(fid, env.vec(3), idx=0, px=100.0)
    env.add_face(fid, env.vec(4), idx=0, px=98.0)
    env.build()
    build(env)
    assert cands(env) == []


def test_one_main_person_goes_to_that_person(env, web):
    env.folder("person", "P", [1] * 4)
    fid = env.add_media("unsorted", "Z\\two.jpg")
    env.add_face(fid, env.vec(1), idx=0, px=100.0)
    env.add_face(fid, env.vec(5), idx=0, px=98.0)  # nobody known
    env.build()
    build(env)
    (cid, run, people), = env.conn.execute("SELECT id, run_id, people FROM pre_main_candidates").fetchall()
    assert json.loads(people) == [["person", "P"]]
    html = web.get("/pre/main").text
    assert "この 1 件は P？" in html
    r = web.post("/pre/main/decide", {"candidate_id": cid, "run_id": run, "same": [fid], "different": []})
    assert r.status_code == 200
    lump = lump_of(env.conn, fid)
    assert (lump["dest"], lump["person_root"], lump["person_dir"], lump["why"]) == ("person", "person", "P", "pre_main")


def test_page_asks_the_pair(env, web):
    pair_world(env)
    build(env)
    html = web.get("/pre/main").text
    assert "この 2 件は、P と Q の2人組？" in html and 'data-check checked' in html
    assert "pmm pre で作り直すと候補が増えます" not in html


def test_notice_after_a_match_answer(env, web):
    pair_world(env)
    build(env)
    env.conn.execute("INSERT INTO pre_person_links(file_id, verdict, person_root, person_dir, decided_at)"
                     " VALUES (1, 'unknown', '', '', '2099-01-01T00:00:00')")
    env.conn.commit()
    assert "pmm pre で作り直すと候補が増えます" in web.get("/pre/main").text


def test_stale_run_is_409(env, web):
    f1, _ = pair_world(env)
    build(env)
    cid, run = env.conn.execute("SELECT id, run_id FROM pre_main_candidates").fetchone()
    build(env)
    r = web.post("/pre/main/decide", {"candidate_id": cid, "run_id": run, "same": [f1], "different": []})
    assert r.status_code == 409


def test_page_without_candidates(env, web):
    html = web.get("/pre/main").text
    assert "pmm pre" in html and "data-candidate" not in html


def test_record_and_undo_keep_people_by_key(env):
    f1, f2 = pair_world(env)
    done = record_main(env.conn, [f1], [f2], [("person", "Q"), ("person", "P")], NOW)
    rows = [tuple(r) for r in env.conn.execute("SELECT file_id, people, verdict FROM pre_main_links ORDER BY file_id")]
    people = '[["person", "P", null], ["person", "Q", null]]'
    assert rows == [(f1, people, "same"), (f2, people, "different")]
    assert undo_main(env.conn, done["rows"], done["replaced"]) == []
    assert env.conn.execute("SELECT COUNT(*) FROM pre_main_links").fetchone()[0] == 0
