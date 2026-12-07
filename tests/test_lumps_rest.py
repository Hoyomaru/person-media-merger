"""Stage 4: "send the rest to the unknown place" and what is left in Pre and the person roots."""
from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.lumps.assemble import lump_of
from pmm.lumps.rest import unknown_rest
from pmm.people.pre import build_pre
from pmm.people.pre_people import record_match
from pmm.structure.members import refresh
from tests.structure_fixtures import NOW, StructureEnv

LATER = "2099-01-01T00:00:00"


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def build(env):
    env.build()
    build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)
    refresh(env.conn, env.face_store, env.settings)


def open_dup(env, *files):
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'open')").lastrowid
    env.conn.executemany("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'undecided')",
                         [(gid, f) for f in files])
    env.conn.commit()


def world(env):
    lone = env.folder("unsorted", "A", [None])  # faceless, no folder check
    asked = env.folder("unsorted", "B", [1] * 3)  # an open stage 2 candidate
    duped = env.folder("unsorted", "C", [None])
    other = env.folder("unsorted", "D", [None])
    build(env)
    open_dup(env, duped[0], other[0])
    return lone, asked, duped, other


def test_only_files_asked_nowhere_go(env):
    lone, asked, duped, other = world(env)
    r = unknown_rest(env.conn, env.settings)
    assert r["heads"] == [lone[0]] and r["files"] == [lone[0]]
    assert r["left_out"]["asked_group"] == 3 and r["left_out"]["open_dup"] == 2
    assert r["counts"]["pre_faceless"] == 1 and r["counts"]["total"] == 1


def test_person_root_files_never_go(env):
    env.folder("person", "P", [1] * 2)
    env.folder("person", "Q", [None])
    build(env)
    assert unknown_rest(env.conn, env.settings)["heads"] == []


def test_confirm_writes_unknown_and_undo_keeps_newer_answers(env, web):  # Review Focus 4
    lone = env.folder("unsorted", "A", [None, None])
    env.folder("person", "P", [1] * 2)
    build(env)
    shown = web.get("/moves/unknown-rest").json()
    assert shown["total"] == 2
    r = web.post("/moves/unknown-rest", {"token": shown["token"]})
    assert r.status_code == 200 and r.json()["written"] == 2
    assert {lump_of(env.conn, f)["dest"] for f in lone} == {"unknown"}
    record_match(env.conn, lone[1], "same", ("person", "P"), LATER)  # answered again meanwhile
    undo = web.post("/moves/unknown-rest/undo", r.json()["undo"])
    assert undo.status_code == 200 and undo.json()["skipped"] == [lone[1]]
    assert lump_of(env.conn, lone[0])["dest"] == "undecided"
    assert (lump_of(env.conn, lone[1])["dest"], lump_of(env.conn, lone[1])["person_dir"]) == ("person", "P")
    assert env.conn.execute("SELECT verdict FROM pre_person_links WHERE file_id=? AND person_dir='P'",
                            (lone[1],)).fetchone()[0] == "same"


def test_stale_token_is_409(env, web):
    env.folder("unsorted", "A", [None])
    build(env)
    token = web.get("/moves/unknown-rest").json()["token"]
    env.folder("unsorted", "E", [None])  # a new lone Pre file appears
    refresh(env.conn, env.face_store, env.settings)
    r = web.post("/moves/unknown-rest", {"token": token})
    assert r.status_code == 409 and "もう一度確かめて" in r.json()["message"]
    assert not env.conn.execute("SELECT 1 FROM pre_person_links").fetchone()


def test_unknown_page_shows_the_rest(env, web):
    world(env)
    page = web.get("/moves/preview?kind=person_move&unknown=1")
    assert page.status_code == 200 and "残りの未定を人物不明へ" in page.text
    assert "重複が決まっていない" in page.text and "この 1 件を人物不明にする" in page.text


# --- what is left (Tasks 5, 6) ------------------------------------------------------------------------------------

def test_pre_left_counts_each_reason(env):
    from pmm.lumps.rest import pre_left
    from pmm.structure.persons import fix
    from tests.test_pre_people import join

    und = env.folder("unsorted", "U", [None])  # undecided, asked nowhere
    unk = env.folder("unsorted", "K", [None])  # the owner said unknown, not moved yet
    new = env.folder("unsorted", "N", [7, 7])  # a new person from Pre, no number
    env.folder("person", "P", [1] * 3)
    num = env.folder("unsorted", "M", [None])  # P's, numbered, no category
    env.conn.execute("INSERT INTO files(root, rel_path, kind, size) VALUES ('unsorted', 'U\\a.txt', 'other', 1)")
    env.conn.commit()
    build(env)
    join(env, new)
    record_match(env.conn, unk[0], "unknown", None, NOW)
    record_match(env.conn, new[0], "new", None, NOW)
    record_match(env.conn, num[0], "same", ("person", "P"), NOW)
    fix(env.conn, ("person", "P"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    left = pre_left(env.conn, env.settings)
    assert (left["undecided"], left["unknown_waiting"], left["person_unnumbered"], left["person_no_category"],
            left["not_media"]) == (1, 1, 2, 1, 1)
    assert left["media"] == 5 and sum(left[k] for k in left if k not in ("media", "not_media")) == 5
    assert und and env.conn.execute("SELECT kind FROM files WHERE rel_path LIKE '%a.txt'").fetchone()[0] == "other"


def test_pre_is_zero_after_everything_moved(env):
    from pmm.lumps.rest import person_root_left, pre_left
    from pmm.move.executor import execute_batch
    from pmm.move.person_plan import plan_person_move
    from pmm.structure.persons import assign_keys
    from pmm.structure.tree import create
    from tests.test_move import FakeSnapshot
    from tests.test_person_move import realize

    p = env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [None, None])
    realize(env, p + a)
    build(env)
    record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    record_match(env.conn, a[1], "unknown", None, NOW)
    cat = create(env.conn, "分類", None)
    assign_keys(env.conn, [("person", "P")], cat, NOW)
    refresh(env.conn, env.face_store, env.settings)
    left = pre_left(env.conn, env.settings)
    assert (left["person_waiting"], left["unknown_waiting"], left["media"]) == (1, 1, 2)
    for kw in ({"cat_ids": [cat]}, {"cat_ids": None, "unknown": True}):
        bid = plan_person_move(env.conn, env.settings, **kw)
        assert pre_left(env.conn, env.settings)["planned"] >= 1
        execute_batch(env.conn, env.settings, bid, FakeSnapshot())
        refresh(env.conn, env.face_store, env.settings)
    assert pre_left(env.conn, env.settings)["media"] == 0
    assert person_root_left(env.conn, env.settings)["media"] == 0


def test_person_root_left_never_counts_tool_made_unknowns(env):
    from pmm.lumps.assemble import set_unknown
    from pmm.lumps.rest import person_root_left

    env.folder("person", "P", [1] * 3)
    q = env.folder("person", "Q", [2] * 2)
    build(env)
    fp = env.conn.execute("SELECT fp FROM files WHERE id=?", (q[0],)).fetchone()[0]
    set_unknown(env.conn, "person", "Q", q[0], fp, NOW)
    refresh(env.conn, env.face_store, env.settings)
    left = person_root_left(env.conn, env.settings)
    assert (left["person_unnumbered"], left["unknown_waiting"], left["undecided"], left["media"]) == (4, 1, 0, 5)


def test_moves_page_shows_what_is_left(env, web):
    world(env)
    env.folder("person", "P", [1] * 2)
    build(env)
    page = web.get("/moves")
    assert page.status_code == 200 and "Pre に残っているもの" in page.text and "人物別に残っているもの" in page.text
    assert "重複が決まっていない" in page.text and "番号のない人物へ" in page.text


# --- final review (stage 4) -------------------------------------------------------------------------------------

def test_send_never_writes_over_an_answer_the_lumps_do_not_show_yet(env, web):  # final review I-1
    lone = env.folder("unsorted", "A", [None, None])
    env.folder("person", "P", [1] * 2)
    build(env)
    token = web.get("/moves/unknown-rest").json()["token"]
    record_match(env.conn, lone[0], "same", ("person", "P"), NOW)  # the lumps are not worked out after it
    r = web.post("/moves/unknown-rest", {"token": token})
    assert r.status_code == 200 and r.json()["skipped"] == [lone[0]] and r.json()["written"] == 1
    refresh(env.conn, env.face_store, env.settings)
    assert (lump_of(env.conn, lone[0])["dest"], lump_of(env.conn, lone[0])["person_dir"]) == ("person", "P")
    assert lump_of(env.conn, lone[1])["dest"] == "unknown"


def test_a_bulk_unknown_never_outvotes_an_identified_pre_person(env):  # final review I-2
    from pmm.lumps.rest import send_rest
    from tests.test_pre_people import join, link

    g = env.folder("unsorted", "G", [None, None])
    late = env.folder("unsorted", "L", [None])
    env.folder("person", "P", [1] * 2)
    build(env)
    join(env, g)
    record_match(env.conn, g[0], "same", ("person", "P"), NOW)
    send_rest(env.conn, env.settings, late, LATER)  # "nobody known" for the lone file
    link(env, late[0], g[0], "same")  # later it joins G
    refresh(env.conn, env.face_store, env.settings)
    assert {(lump_of(env.conn, f)["dest"], lump_of(env.conn, f)["person_dir"]) for f in g + late} == {("person", "P")}


def test_files_said_different_on_main_people_are_no_longer_asked(env):  # final review I-3
    from pmm.people.pre_main import record_main

    f = env.folder("unsorted", "M", [None])
    env.folder("person", "P", [1] * 2)
    build(env)
    env.conn.execute("UPDATE pre_file_marks SET mark='combo' WHERE file_id=?", (f[0],))
    run = env.conn.execute("INSERT INTO pre_runs(created_at, settings_json) VALUES (?, '{}')", (NOW,)).lastrowid
    cid = env.conn.execute("INSERT INTO pre_main_candidates(run_id, people, borderline, n_open) VALUES"
                           " (?, '[[\"person\", \"P\"]]', 0, 1)", (run,)).lastrowid
    env.conn.execute("INSERT INTO pre_main_candidate_files(candidate_id, file_id) VALUES (?,?)", (cid, f[0]))
    env.conn.commit()
    assert unknown_rest(env.conn, env.settings)["left_out"]["asked_main"] == 1
    record_main(env.conn, [], [f[0]], [("person", "P")], NOW)
    r = unknown_rest(env.conn, env.settings)
    assert r["left_out"]["asked_main"] == 0 and f[0] in r["files"]


def test_undo_takes_only_its_own_rows(env, web):  # final review M-3
    bad = {"rows": [{"file_id": 1, "verdict": "same", "person_root": "person", "person_dir": "P",
                     "decided_at": NOW}], "replaced": []}
    assert web.post("/moves/unknown-rest/undo", bad).status_code == 400


def test_owner_unknown_after_a_head_change_still_wins(env):  # final re-review I-a
    from tests.test_pre_people import join, link

    g = env.folder("unsorted", "G", [None, None, None])
    env.folder("person", "P", [1] * 2)
    build(env)
    join(env, g[1:])  # head g1
    record_match(env.conn, g[1], "same", ("person", "P"), NOW)
    link(env, g[0], g[0], "same")
    link(env, g[1], g[0], "same")  # a later run: g0 becomes the head
    record_match(env.conn, g[0], "unknown", None, LATER)  # the owner's U in A, on the new head
    refresh(env.conn, env.face_store, env.settings)
    assert {lump_of(env.conn, f)["dest"] for f in g} == {"unknown"}


def test_an_unchecked_anchor_beside_an_answered_pre_person_can_be_sent(env, web):  # final re-review M-a
    from tests.test_pre_people import join, link

    g = env.folder("unsorted", "G", [None, None])
    env.folder("person", "P", [1] * 2)
    build(env)
    join(env, g[1:])
    link(env, g[0], g[1], "different")  # an anchor-side file the owner left out
    record_match(env.conn, g[1], "same", ("person", "P"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    shown = web.get("/moves/unknown-rest").json()
    r = web.post("/moves/unknown-rest", {"token": shown["token"]}).json()
    assert r["skipped"] == [] and lump_of(env.conn, g[0])["dest"] == "unknown"


def test_asked_scene_files_count_as_undecided_asked(env):  # scene links: B asks a 0.90-0.95 scene file
    from pmm.lumps.assemble import assemble
    from pmm.lumps.rest import pre_left

    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])  # faceless, alike to P's photo at 0.92
    lone = env.folder("unsorted", "A", [None])  # faceless, asked nowhere
    rid = env.conn.execute("INSERT INTO pre_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                           (NOW, "{}", "{}")).lastrowid
    env.conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?,?,?,?)",
                     (rid, min(p[0], x[0]), max(p[0], x[0]), 0.92))
    env.conn.commit()
    assemble(env.conn, env.settings)
    left = pre_left(env.conn, env.settings)
    assert (left["undecided_asked"], left["undecided"]) == (1, 1)
    r = unknown_rest(env.conn, env.settings)
    assert r["heads"] == [lone[0]] and r["left_out"]["asked_scene"] == 1


def test_asked_group_follows_the_questions(env):  # pre-tiles: open against the question's anchor
    x = env.folder("unsorted", "X", [1] * 3)
    y = env.folder("unsorted", "Y", [2] * 2)
    env.build()
    s = replace(env.settings, pre=replace(env.settings.pre, ask_join=-1.0))  # one question of both groups
    build_pre(env.conn, s, env.face_store, now=lambda: NOW)
    refresh(env.conn, env.face_store, env.settings)
    from pmm.lumps.rest import _asked_group, _latest_run

    run = _latest_run(env.conn)
    assert _asked_group(env.conn, run) == set(x + y)
    anchor = env.conn.execute("SELECT anchor_file_id FROM pre_questions").fetchone()[0]
    for f in y:  # the owner unchecked Y's tile: not asked any more
        env.conn.execute("INSERT INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                         (f, anchor, "different", NOW))
    assert _asked_group(env.conn, run) == set(x)


def test_asked_group_still_counts_candidates_made_before_the_questions(env):  # deferred minor 3: a v15 run
    x = env.folder("unsorted", "X", [1] * 3)
    build(env)
    env.conn.execute("UPDATE pre_candidates SET question_id=NULL")
    env.conn.execute("DELETE FROM pre_questions")
    env.conn.commit()
    from pmm.lumps.rest import _asked_group, _latest_run

    assert _asked_group(env.conn, _latest_run(env.conn)) == set(x)
