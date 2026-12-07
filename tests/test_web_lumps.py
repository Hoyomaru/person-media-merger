"""Lumps plan 1-3, Tasks 5-6: the explorer reads people and corrects lumps; every correction is the owner's
decision and the lumps follow at once."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pmm.db import open_db
from pmm.lumps.assemble import lump_of
from pmm.structure.persons import fix, resolve
from pmm.web.app import create_app
from tests.conftest import WEB_BASE, WEB_TOKEN
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


@pytest.fixture
def raw_client(env):
    app = create_app(env.settings, lambda: open_db(env.settings.data_dir / "pmm.sqlite", any_thread=True), WEB_TOKEN)
    return TestClient(app, base_url=WEB_BASE, follow_redirects=False)


def test_move_two_files_and_undo(env, web):
    a = env.folder("person", "A", [1] * 5 + [2, 2])
    env.folder("person", "B", [2] * 5)
    env.build()
    r = web.post("/lumps/move", {"file_ids": [a[5], a[6]], "to": "person|B"})
    assert r.status_code == 200 and r.json()["skipped"] == []
    assert {lump_of(env.conn, f)["person_dir"] for f in a[5:]} == {"B"}
    assert any(t["key"] == "person|B" and t["files"] == 7 for t in web.get("/lumps/people").json())
    assert web.post("/lumps/undo", r.json()["undo"]).status_code == 200
    assert {lump_of(env.conn, f)["why"] for f in a[5:]} == {"folder"}


def test_move_again_replaces_and_undo_puts_it_back(env, web):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.folder("person", "C", [3] * 5)
    env.build()
    web.post("/lumps/move", {"file_ids": [a[5]], "to": "person|B"})
    r = web.post("/lumps/move", {"file_ids": [a[5]], "to": "person|C"})
    assert lump_of(env.conn, a[5])["person_dir"] == "C"
    web.post("/lumps/undo", r.json()["undo"])
    assert lump_of(env.conn, a[5])["person_dir"] == "B"


def test_remove_and_kind(env, web):
    a = env.folder("person", "A", [1] * 5 + [9])
    env.build()
    web.post("/lumps/remove", {"file_ids": [a[5]]})
    assert (lump_of(env.conn, a[5])["dest"], lump_of(env.conn, a[5])["why"]) == ("undecided", "removed")
    r = web.post("/lumps/kind", {"folder": "person|A", "kind": "multi"})
    assert r.status_code == 200 and lump_of(env.conn, a[0])["kind"] == "file"
    assert web.post("/lumps/kind", {"folder": "person|A", "kind": "other"}).status_code == 400


def test_unknown_folder_then_one_file_to_a_person(env, web):
    a = env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.build()
    r = web.post("/lumps/unknown", {"folder": "person|A"})
    assert r.status_code == 200 and lump_of(env.conn, a[1])["dest"] == "unknown"
    web.post("/lumps/move", {"file_ids": [a[0]], "to": "person|B"})
    assert lump_of(env.conn, a[0])["person_dir"] == "B" and lump_of(env.conn, a[1])["dest"] == "unknown"
    web.post("/lumps/undo", r.json()["undo"])
    assert lump_of(env.conn, a[1])["why"] == "folder"


def test_same_joins_numbered_people_smaller_number_stays(env, web):
    env.folder("person", "A", [1] * 4)
    c = env.folder("person", "C", [1] * 4)
    env.build()
    pa, pc = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "C"), NOW)
    r = web.post("/lumps/same", {"folder": "person|C", "to": "person|A"})
    assert r.status_code == 200
    assert resolve(env.conn, pc) == pa
    lump = lump_of(env.conn, c[0])
    assert (lump["person_root"], lump["person_dir"]) == ("person", "A")


def test_stale_page_remove_is_skipped_not_an_error(env, web):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.build()
    web.post("/lumps/move", {"file_ids": [a[5]], "to": "person|B"})
    r = web.post("/lumps/remove", {"file_ids": [a[5]]})  # an old tab still shows a[5] in A
    assert r.status_code == 200 and r.json()["skipped"] == [a[5]]
    assert lump_of(env.conn, a[5])["person_dir"] == "B"


def test_page_and_json_reads(env, web):
    env.folder("person", "A", [1] * 3)
    env.build()
    env.conn.execute("DELETE FROM lump_files")
    env.conn.execute("DELETE FROM lumps")
    env.conn.commit()
    html = web.get("/lumps").text  # built on first use
    assert "人物別" in html and "未定" in html and "人物不明" in html
    assert web.get("/lumps/person", params={"key": "person|A"}).json()["total"] == 3
    assert web.get("/lumps/people").json()[0]["key"] == "person|A"


def test_page_has_the_tree_grid_and_keys(env, web):  # Task 6
    env.folder("person", "A", [1] * 3)
    env.build()
    html = web.get("/lumps", params={"person": "person|A"}).text
    for part in ("data-tree", "data-grid", "lumps.js", "<kbd>M</kbd>", "<kbd>U</kbd>", "<kbd>X</kbd>", "<kbd>S</kbd>",
                 "<kbd>K</kbd>", "<kbd>Z</kbd>", "<kbd>B</kbd>", 'data-key="person|A" data-label="A" class="cur"'):
        assert part in html
    assert 'href="/lumps"' in web.get("/").text  # the sidebar link


def test_proposal_lookup_for_b(env, web):  # Task 6: B opens the file's mix proposal
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.build()
    pid = env.conn.execute("SELECT id FROM people_proposals WHERE lane='mix' AND file_id=?", (a[5],)).fetchone()[0]
    assert web.get("/lumps/proposal", params={"file_id": a[5]}).json() == {"proposal_id": pid}
    assert web.get("/lumps/proposal", params={"file_id": a[0]}).json() == {"proposal_id": None}


# --- final review fixes ---

def _all_lumps(env):
    return sorted((r[0], r[1], r[2], r[3], r[4], r[5]) for r in env.conn.execute(
        "SELECT f.file_id, l.kind, l.dest, l.person_root, l.person_dir, l.why FROM lump_files f"
        " JOIN lumps l ON l.id=f.lump_id"))


def test_pair_same_and_its_undo_match_a_full_rebuild(env, web):  # I1
    from pmm.lumps.assemble import assemble

    env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 4)
    c = env.folder("person", "C", [3] * 4 + [2])
    env.build()
    web.post("/lumps/move", {"file_ids": [c[4]], "to": "person|B"})
    r = web.post("/lumps/same", {"folder": "person|B", "to": "person|A"})
    partial = _all_lumps(env)
    assemble(env.conn, env.settings)
    assert partial == _all_lumps(env) and lump_of(env.conn, c[4])["person_dir"] == "A"
    web.post("/lumps/undo", r.json()["undo"])
    partial = _all_lumps(env)
    assemble(env.conn, env.settings)
    assert partial == _all_lumps(env) and lump_of(env.conn, c[4])["person_dir"] == "B"


def test_stale_undo_does_not_overwrite_a_newer_decision(env, web):  # I2
    a = env.folder("person", "A", [1] * 5 + [2])
    for name, seed in (("Q", 2), ("P", 3), ("R", 4)):
        env.folder("person", name, [seed] * 4)
    env.build()
    web.post("/lumps/move", {"file_ids": [a[5]], "to": "person|Q"})
    tab1 = web.post("/lumps/move", {"file_ids": [a[5]], "to": "person|P"}).json()["undo"]
    web.post("/lumps/move", {"file_ids": [a[5]], "to": "person|R"})  # tab 2, newer
    r = web.post("/lumps/undo", tab1)  # tab 1 presses Z late
    assert r.status_code == 200 and r.json()["skipped"]
    assert lump_of(env.conn, a[5])["person_dir"] == "R"


def test_stale_undo_of_a_kind_set_again_elsewhere(env, web):  # I2: same subject, decided again in place
    env.folder("person", "A", [1] * 4)
    env.build()
    tab1 = web.post("/lumps/kind", {"folder": "person|A", "kind": "multi"}).json()["undo"]
    web.post("/lumps/kind", {"folder": "person|A", "kind": "mixed"})
    web.post("/lumps/undo", tab1)
    got = env.conn.execute("SELECT verdict FROM people_decisions WHERE kind='kind'").fetchone()
    assert got is not None and got[0] == "mixed"


def test_conflict_in_undo_still_refreshes_what_was_undone(env, web):  # I3
    a = env.folder("person", "A", [1] * 4)
    c = env.folder("person", "C", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.build()
    fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "C"), NOW)
    same = web.post("/lumps/same", {"folder": "person|C", "to": "person|A"}).json()["undo"]
    move = web.post("/lumps/move", {"file_ids": [a[0]], "to": "person|B"}).json()["undo"]
    both = {"decisions": same["decisions"] + move["decisions"], "unknown": []}
    r = web.post("/lumps/undo", both)  # the move is undone first, then the numbered "same" cannot be split
    assert r.status_code == 409
    assert lump_of(env.conn, a[0])["why"] == "folder"  # the undone move shows at once
    assert c[0]


def test_page_finds_the_place_again_after_a_change(env, web):  # I5
    a = env.folder("person", "A", [1] * 5 + [9])
    env.folder("person", "C", [1] * 4)
    env.build()
    web.post("/lumps/remove", {"file_ids": [a[5]]})
    web.post("/lumps/same", {"folder": "person|C", "to": "person|A"})
    html = web.get("/lumps", params={"person": "person|C"}).text  # C is now part of A
    assert 'data-key="person|A" data-label="A" class="cur"' in html
    html = web.get("/lumps", params={"left": "undecided|person|A"}).text
    assert 'data-place="undecided|person|A"' in html and 'class="cur"' in html.split('data-place="undecided|person|A"')[1][:40]


def test_structure_merge_refreshes_the_lumps(env, web):  # I6
    env.folder("person", "A", [1] * 4)
    c = env.folder("person", "C", [5] * 4)
    env.build()
    pa, pc = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "C"), NOW)
    web.get("/lumps")
    assert web.post("/structure/merge", {"a": pa, "b": pc}).status_code == 200
    assert (lump_of(env.conn, c[0])["person_root"], lump_of(env.conn, c[0])["person_dir"]) == ("person", "A")


def test_rail_offers_the_whole_folder_to_unknown(env, web):  # I4
    env.folder("person", "A", [1] * 2)
    env.build()
    assert 'data-act="unknownFolder"' in web.get("/lumps").text


def test_edits_need_the_token(raw_client):
    assert raw_client.post("/lumps/unknown", json={"folder": "person|A"}).status_code in (401, 403)


# --- Stage 3, Task 9: the Pre branch of A, and correcting Pre files ---

def link(env, f, anchor, verdict="same"):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def pre_person(env, files):
    for f in files:
        link(env, f, files[0])


def _built(env):
    from pmm.lumps.assemble import assemble

    assemble(env.conn, env.settings)


def test_send_a_pre_person_to_a_person_from_a(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [2] * 3)
    env.build(); pre_person(env, a); _built(env)
    r = web.post("/lumps/move", {"file_ids": [a[1]], "to": "person|P"})  # a member, not the head
    assert r.status_code == 200 and r.json()["skipped"] == []
    assert {(lump_of(env.conn, f)["dest"], lump_of(env.conn, f)["person_dir"]) for f in a} == {("person", "P")}
    got = [tuple(r) for r in env.conn.execute("SELECT file_id, verdict, person_dir FROM pre_person_links")]
    assert got == [(a[0], "same", "P")]  # the answer is the Pre person's (its head file)
    assert any(t["key"] == "person|P" and t["files"] == 7 for t in web.get("/lumps/people").json())
    assert web.post("/lumps/undo", r.json()["undo"]).status_code == 200
    assert {lump_of(env.conn, f)["dest"] for f in a} == {"undecided"}
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0


def test_send_a_lone_pre_file_to_unknown_and_undo(env, web):
    a = env.folder("unsorted", "X", [2, 3])
    env.build(); _built(env)
    r = web.post("/lumps/unknown", {"file_ids": [a[1]]})
    assert r.status_code == 200 and lump_of(env.conn, a[1])["dest"] == "unknown"
    assert [tuple(r) for r in env.conn.execute("SELECT file_id, verdict FROM pre_person_links")] == [(a[1], "unknown")]
    assert lump_of(env.conn, a[0])["dest"] == "undecided"
    web.post("/lumps/undo", r.json()["undo"])
    assert lump_of(env.conn, a[1])["dest"] == "undecided"


def test_remove_from_pre_person(env, web):
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); pre_person(env, a); _built(env)
    r = web.post("/lumps/remove", {"file_ids": [a[1]]})
    assert r.status_code == 200 and r.json()["skipped"] == []
    assert (lump_of(env.conn, a[1])["kind"], lump_of(env.conn, a[1])["why"]) == ("file", "pre_open")
    assert [r[0] for r in env.conn.execute("SELECT verdict FROM pre_links WHERE file_id=?", (a[1],))] == ["different"]
    assert lump_of(env.conn, a[0])["id"] == lump_of(env.conn, a[2])["id"]
    web.post("/lumps/undo", r.json()["undo"])
    assert len({lump_of(env.conn, f)["id"] for f in a}) == 1


def test_remove_the_head_keeps_the_rest_where_it_went(env, web):
    """The Pre person's answer is on its head file: taking the head out leaves the rest with the person, and the
    head open."""
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [2] * 3)
    env.build(); pre_person(env, a); _built(env)
    web.post("/lumps/move", {"file_ids": [a[0]], "to": "person|P"})
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200
    assert lump_of(env.conn, a[0])["dest"] == "undecided"
    assert {(lump_of(env.conn, f)["dest"], lump_of(env.conn, f)["person_dir"]) for f in a[1:]} == {("person", "P")}
    web.post("/lumps/undo", r.json()["undo"])
    assert {(lump_of(env.conn, f)["dest"], lump_of(env.conn, f)["person_dir"]) for f in a} == {("person", "P")}
    assert len({lump_of(env.conn, f)["id"] for f in a}) == 1


def test_remove_a_lone_pre_file_from_its_person(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [2])
    env.build(); _built(env)
    web.post("/lumps/move", {"file_ids": [a[0]], "to": "person|P"})
    assert lump_of(env.conn, a[0])["dest"] == "person"
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200 and lump_of(env.conn, a[0])["dest"] == "undecided"
    web.post("/lumps/undo", r.json()["undo"])
    assert lump_of(env.conn, a[0])["person_dir"] == "P"


def test_open_lone_pre_file_cannot_be_removed(env, web):
    a = env.folder("unsorted", "X", [2])
    env.build(); _built(env)
    assert web.post("/lumps/remove", {"file_ids": [a[0]]}).json()["skipped"] == [a[0]]


def test_same_and_kind_refuse_a_pre_folder(env, web):
    env.folder("person", "P", [1] * 4)
    env.folder("unsorted", "X", [2])
    env.build(); _built(env)
    assert web.post("/lumps/same", {"folder": "unsorted|X", "to": "person|P"}).status_code == 400
    assert web.post("/lumps/kind", {"folder": "unsorted|X", "kind": "multi"}).status_code == 400


def test_page_shows_the_pre_branch(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [2] * 2 + [None])
    env.build(); pre_person(env, a[:2]); _built(env)
    html = web.get("/lumps").text
    for part in ('data-pre="waiting"', 'data-pre="candidates"', 'data-pre="pre_faceless"', 'data-pre="pre_open"',
                 'data-pre-folders'):
        assert part in html, part
    assert "data-dir=" not in html  # the Pre folders are read only when opened
    html = web.get("/lumps", params={"dir": "unsorted|X"}).text
    assert 'data-dir="unsorted|X"' in html and 'class="cur"' in html.split('data-dir="unsorted|X"')[1][:300]
    w = web.get("/lumps/pre/waiting").json()
    assert w["total"] == 1 and w["items"][0]["file_id"] == a[0]
    assert web.get("/lumps/pre/open", params={"why": "pre_faceless"}).json()["items"][0]["file_id"] == a[2]
    assert web.get("/lumps/pre/open", params={"why": "folder"}).status_code == 400
    assert [f["rel_dir"] for f in web.get("/lumps/pre/folders", params={"prefix": ""}).json()] == ["X"]
    assert web.get("/lumps/pre/folder", params={"dir": "unsorted|X"}).json()["total"] == 3
    html = web.get("/lumps", params={"pre": "waiting"}).text
    assert 'data-pre="waiting" data-label' in html and 'class="cur"' in html.split('data-pre="waiting"')[1][:200]


# --- Task 9 fix round 1 ---

def test_remove_changes_only_the_deciding_answer(env, web):
    """m once got "same Q" alone; its Pre person later went to P by the head's newer answer. X on m takes it out of
    P's lump only: "m is Q" stays the owner's, and once alone m goes to Q by it."""
    from pmm.people.pre_people import record_match

    env.folder("person", "P", [1] * 4)
    env.folder("person", "Q", [3] * 4)
    a = env.folder("unsorted", "X", [2] * 3)
    env.build()
    record_match(env.conn, a[1], "same", ("person", "Q"), "2026-11-15T09:00:00")
    pre_person(env, a)
    record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    _built(env)
    assert {lump_of(env.conn, f)["person_dir"] for f in a} == {"P"}
    r = web.post("/lumps/remove", {"file_ids": [a[1]]})
    assert r.status_code == 200
    got = {(row[0], row[1], row[2]) for row in env.conn.execute(
        "SELECT file_id, verdict, person_dir FROM pre_person_links")}
    assert got == {(a[1], "same", "Q"), (a[0], "same", "P")}  # nothing turned into its opposite
    assert lump_of(env.conn, a[1])["person_dir"] == "Q"
    assert {lump_of(env.conn, f)["person_dir"] for f in (a[0], a[2])} == {"P"}


def test_candidate_tiles_are_not_corrected(env, web):
    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [2] * 3)
    env.build(); _built(env)
    for path, body in (("/lumps/move", {"file_ids": [a[0]], "to": "person|P"}),
                       ("/lumps/unknown", {"file_ids": [a[0]]}), ("/lumps/remove", {"file_ids": [a[0]]}),
                       ("/lumps/same", {"folder": "unsorted|X", "to": "person|P"}),
                       ("/lumps/kind", {"folder": "unsorted|X", "kind": "multi"})):
        r = web.post(path, {**body, "place": "candidates"})
        assert r.status_code == 400 and "B でまとまりの画面へ" in r.json()["message"], path
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links WHERE verdict='different'").fetchone()[0] == 0


def test_a_new_person_from_pre_is_no_target_for_person_root_files(env, web):
    p = env.folder("person", "P", [1] * 4 + [3])
    env.build()
    r = web.post("/lumps/move", {"file_ids": [p[4]], "to": "|pre:12345"})
    assert r.status_code == 400
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions WHERE kind='file'").fetchone()[0] == 0
    assert web.post("/lumps/same", {"folder": "person|P", "to": "|pre:12345"}).status_code == 400


# --- final review 3: X on a lone Pre file that goes to a person by the duplicate rule or a main answer ---

def decided_dup(env, keep, retreats):
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'decided')").lastrowid
    env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'keep')", (gid, keep))
    for f in retreats:
        env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'retreat')", (gid, f))
    env.conn.commit()


def _where(env, f):
    lump = lump_of(env.conn, f)
    return lump["why"], lump["dest"], lump["person_dir"]


def test_remove_a_dup_file_from_its_person_and_undo(env, web):
    p = env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [None])
    env.build(); decided_dup(env, a[0], [p[3]]); _built(env)
    assert _where(env, a[0]) == ("dup", "person", "P")
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200 and r.json()["skipped"] == []
    assert _where(env, a[0]) == ("pre_faceless", "undecided", None)
    assert [tuple(x) for x in env.conn.execute("SELECT file_id, verdict, person_dir FROM pre_person_links")] == [
        (a[0], "different", "P")]
    assert web.post("/lumps/undo", r.json()["undo"]).json()["skipped"] == []
    assert _where(env, a[0]) == ("dup", "person", "P")
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0


def test_remove_a_scene_file_from_its_person_and_undo(env, web):
    from tests.test_scene_links import pair

    p = env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [None])
    env.build(); pair(env, p[0], a[0], 0.97); _built(env)
    assert _where(env, a[0]) == ("scene", "person", "P")
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200 and r.json()["skipped"] == []
    assert _where(env, a[0]) == ("pre_faceless", "undecided", None)
    assert [tuple(x) for x in env.conn.execute("SELECT file_id, verdict, person_dir FROM pre_person_links")] == [
        (a[0], "different", "P")]
    assert web.post("/lumps/undo", r.json()["undo"]).json()["skipped"] == []
    assert _where(env, a[0]) == ("scene", "person", "P")
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links WHERE file_id=?", (a[0],)).fetchone()[0] == 0


def test_remove_a_dup_file_of_two_people(env, web):
    p = env.folder("person", "P", [1] * 4); q = env.folder("person", "Q", [2] * 4)
    a = env.folder("unsorted", "X", [None])
    env.build(); decided_dup(env, a[0], [p[3], q[3]]); _built(env)
    assert lump_of(env.conn, a[0])["dest"] == "combo"
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200 and lump_of(env.conn, a[0])["dest"] == "undecided"
    assert {x[0] for x in env.conn.execute("SELECT person_dir FROM pre_person_links WHERE verdict='different'")} == {
        "P", "Q"}
    web.post("/lumps/undo", r.json()["undo"])
    assert lump_of(env.conn, a[0])["dest"] == "combo"
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0


def test_remove_a_pre_main_file_and_undo(env, web):
    from pmm.people.pre_main import record_main

    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [None])
    env.build(); record_main(env.conn, [a[0]], [], [("person", "P")], NOW); _built(env)
    assert _where(env, a[0]) == ("pre_main", "person", "P")
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200 and r.json()["skipped"] == []
    assert _where(env, a[0])[1] == "undecided"
    assert [x[0] for x in env.conn.execute("SELECT verdict FROM pre_main_links")] == ["different"]
    assert any("main" in e for e in r.json()["undo"]["pre"])
    assert web.post("/lumps/undo", r.json()["undo"]).json()["skipped"] == []
    assert _where(env, a[0]) == ("pre_main", "person", "P")
    assert [x[0] for x in env.conn.execute("SELECT verdict FROM pre_main_links")] == ["same"]


def test_remove_a_pre_main_file_that_is_also_a_dup_of_that_person(env, web):
    """Without ruling the duplicate's person out too, the file would go straight back to the same person."""
    from pmm.people.pre_main import record_main

    p = env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [None])
    env.build(); decided_dup(env, a[0], [p[3]]); record_main(env.conn, [a[0]], [], [("person", "P")], NOW)
    _built(env)
    assert _where(env, a[0]) == ("pre_main", "person", "P")
    r = web.post("/lumps/remove", {"file_ids": [a[0]]})
    assert r.status_code == 200 and _where(env, a[0])[1] == "undecided"
    web.post("/lumps/undo", r.json()["undo"])
    assert _where(env, a[0]) == ("pre_main", "person", "P")
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0
