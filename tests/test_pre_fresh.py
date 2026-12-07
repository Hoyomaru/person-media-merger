"""Stage 3: the Pre lumps follow each answer at once, without working out every lump again (spec 7.3)."""
from __future__ import annotations

import pytest

from pmm.lumps.assemble import assemble, lump_of, unplaced
from pmm.lumps.pre_fresh import refresh_pre
from pmm.people.pre_people import record_match
from pmm.web.people_lanes import open_proposals
from tests.structure_fixtures import NOW, StructureEnv, pre_unplaced


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def join(env, files):
    for f in files:
        link(env, f, files[0], "same")


def test_refresh_pre_rebuilds_only_the_touched_pre_lumps(env):
    a = env.folder("unsorted", "X", [1] * 2); b = env.folder("unsorted", "Y", [2] * 2)
    env.build(); assemble(env.conn, env.settings)
    untouched = {lump_of(env.conn, f)["id"] for f in b}
    link(env, a[0], a[0], "same"); link(env, a[1], a[0], "same")  # the anchor answers itself too (membership rule)
    refresh_pre(env.conn, env.settings, {a[0], a[1]})
    assert lump_of(env.conn, a[0])["id"] == lump_of(env.conn, a[1])["id"]
    assert {lump_of(env.conn, f)["id"] for f in b} == untouched
    assert pre_unplaced(env.conn, env.settings) == []


def test_refresh_pre_takes_in_the_whole_pre_person(env):
    """One file's answer joins two Pre people: both old lumps go, one lump with every file comes."""
    a = env.folder("unsorted", "X", [1] * 3); b = env.folder("unsorted", "Y", [1] * 2)
    env.build(); join(env, a); join(env, b); assemble(env.conn, env.settings)
    link(env, b[0], a[0], "same")  # b's head joins a's person
    refresh_pre(env.conn, env.settings, {b[0]})
    assert len({lump_of(env.conn, f)["id"] for f in a + b}) == 1
    assert pre_unplaced(env.conn, env.settings) == []


def test_refresh_pre_splits_and_leaves_person_roots_alone(env):
    p = env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); join(env, a); assemble(env.conn, env.settings)
    kept = {lump_of(env.conn, f)["id"] for f in p}
    env.conn.execute("DELETE FROM pre_links WHERE file_id=?", (a[2],)); env.conn.commit()
    refresh_pre(env.conn, env.settings, {a[2]})
    assert lump_of(env.conn, a[0])["id"] == lump_of(env.conn, a[1])["id"] != lump_of(env.conn, a[2])["id"]
    assert {lump_of(env.conn, f)["id"] for f in p} == kept
    assert pre_unplaced(env.conn, env.settings) == [] and unplaced(env.conn, env.settings) == []


def test_refresh_pre_follows_a_new_person_made_from_another_pre_person(env):
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 2); b = env.folder("unsorted", "Y", [1] * 2)
    env.build(); join(env, a); join(env, b)
    record_match(env.conn, a[0], "new", None, NOW)
    record_match(env.conn, b[0], "same", ("", f"pre:{a[0]}"), NOW)
    assemble(env.conn, env.settings)
    record_match(env.conn, a[0], "same", ("person", "P"), "2026-11-15T11:00:00")
    refresh_pre(env.conn, env.settings, {a[0]})
    assert (lump_of(env.conn, b[0])["dest"], lump_of(env.conn, b[0])["person_dir"]) == ("person", "P")


def test_1b_join_moves_the_pre_lump_that_goes_to_that_person(env, web):
    env.folder("person", "P", [1] * 4); env.folder("person", "Q", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 2)
    env.build(); join(env, a)
    record_match(env.conn, a[0], "same", ("person", "Q"), NOW)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["person_dir"] == "Q"
    pid = open_proposals(env.conn, "pairs", "normal")[0]
    run = env.conn.execute("SELECT MAX(id) FROM people_runs").fetchone()[0]
    assert web.post("/people/decide", {"proposal_id": pid, "run_id": run, "verdict": "same"}).status_code == 200
    assert lump_of(env.conn, a[0])["person_dir"] == "P"  # no full assemble in between
    assert lump_of(env.conn, a[1])["person_dir"] == "P"


def test_refresh_pre_follows_a_new_person_named_in_a_main_answer(env):
    """A lone Pre file answered "mainly the new person from Pre a" moves when that Pre person is matched later."""
    from pmm.people.pre_main import record_main

    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 2); z = env.folder("unsorted", "Z", [1])
    env.build(); join(env, a)
    record_match(env.conn, a[0], "new", None, NOW)
    record_main(env.conn, [z[0]], [], [("", f"pre:{a[0]}")], NOW)
    assemble(env.conn, env.settings)
    assert (lump_of(env.conn, z[0])["why"], lump_of(env.conn, z[0])["person_dir"]) == ("pre_main", f"pre:{a[0]}")
    record_match(env.conn, a[0], "same", ("person", "P"), "2026-11-15T11:00:00")
    refresh_pre(env.conn, env.settings, {a[0]})
    lump = lump_of(env.conn, z[0])
    assert (lump["why"], lump["dest"], lump["person_root"], lump["person_dir"]) == ("pre_main", "person", "person", "P")
