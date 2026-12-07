"""A lone undecided Pre file follows the destination of the files its scene is very like (spec
2026-11-23-scene-links-design 5.2): never a decided destination changed, the owner's answers always win."""
from __future__ import annotations

import json
from dataclasses import replace

from pmm.lumps.assemble import assemble, lump_of
from pmm.lumps.scene import scene_destinations
from pmm.people.decisions import record
from pmm.people.pre_decisions import record_pre
from pmm.people.pre_main import record_main
from pmm.people.pre_people import record_match
from tests.scene_fixtures import env  # noqa: F401  (env is the fixture)
from tests.structure_fixtures import NOW

P, Q = ("person", "P"), ("person", "Q")


def pair(env, a: int, b: int, sim: float) -> None:
    """A scene pair as `pmm pre` keeps it (its own run)."""
    rid = env.conn.execute("INSERT INTO pre_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                           (NOW, "{}", "{}")).lastrowid
    env.conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?,?,?,?)",
                     (rid, min(a, b), max(a, b), sim))
    env.conn.commit()


def where(env, fid: int) -> tuple:
    lump = lump_of(env.conn, fid)
    return lump["dest"], lump["person_dir"], lump["why"]


def test_alike_at_095_takes_the_person(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.96)
    st = assemble(env.conn, env.settings)
    lump = lump_of(env.conn, x[0])
    assert (lump["dest"], lump["person_root"], lump["person_dir"], lump["why"]) == ("person", "person", "P", "scene")
    assert lump["kind"] == "file" and st["pre_scene"] == 1 and st["pre_faceless"] == 0


def test_between_090_and_095_stays_undecided(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.92)
    st = assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless") and st["pre_scene"] == 0


def test_two_destinations_stop_the_auto(env):
    p = env.folder("person", "P", [1])
    q = env.folder("person", "Q", [2])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.96)
    pair(env, q[0], x[0], 0.91)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_two_folders_of_one_person_are_one_destination(env):
    p = env.folder("person", "P", [1])
    p2 = env.folder("person", "P2", [1])
    x = env.folder("unsorted", "X", [None])
    record(env.conn, kind="pair", a=P, b=("person", "P2"), verdict="same", score=0.9, now=NOW)  # a 1b join
    pair(env, p[0], x[0], 0.96)
    pair(env, p2[0], x[0], 0.91)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, x[0])["why"] == "scene"
    assert lump_of(env.conn, x[0])["person_dir"] == lump_of(env.conn, p[0])["person_dir"]


def test_a_scene_file_is_never_a_source(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.96)
    pair(env, x[0], x[1], 0.99)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("person", "P", "scene")
    assert where(env, x[1]) == ("undecided", None, "pre_faceless")


def test_a_decided_lump_never_moves(env):
    p = env.folder("person", "P", [1])
    q = env.folder("person", "Q", [2])
    y = env.folder("unsorted", "Y", [None])
    record_match(env.conn, y[0], "same", Q, NOW)
    pair(env, p[0], q[0], 0.99)
    pair(env, p[0], y[0], 0.99)
    assemble(env.conn, env.settings)
    assert where(env, q[0]) == ("person", "Q", "folder")
    assert where(env, y[0]) == ("person", "Q", "pre_person")


def test_combo_and_pending_marks_are_left_alone(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    env.conn.execute("INSERT INTO pre_file_marks(file_id, mark) VALUES (?, 'combo')", (x[0],))
    env.conn.execute("INSERT INTO pre_file_marks(file_id, mark) VALUES (?, 'pending')", (x[1],))
    env.conn.commit()
    pair(env, p[0], x[0], 0.99)
    pair(env, p[0], x[1], 0.99)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_combo")
    assert where(env, x[1]) == ("undecided", None, "pre_pending")


def test_a_pre_person_lump_is_never_given_one(env):
    p = env.folder("person", "P", [1])
    a = env.folder("unsorted", "A", [None] * 2)
    record_pre(env.conn, [a[1]], [], a[0], NOW)  # a[1] (and through it the anchor a[0]) is a Pre person
    pair(env, p[0], a[1], 0.99)
    assemble(env.conn, env.settings)
    lump = lump_of(env.conn, a[1])
    assert (lump["kind"], lump["dest"]) == ("pre", "undecided")


def test_the_owners_no_beats_the_scene(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    record_match(env.conn, x[0], "different", P, NOW)
    pair(env, p[0], x[0], 0.99)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_the_owners_no_holds_after_a_1b_join(env):  # Review Focus 3
    env.folder("person", "P", [1])
    p2 = env.folder("person", "P2", [1])
    x = env.folder("unsorted", "X", [None])
    record_match(env.conn, x[0], "different", P, NOW)
    record(env.conn, kind="pair", a=P, b=("person", "P2"), verdict="same", score=0.9, now=NOW)
    pair(env, p2[0], x[0], 0.99)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_a_main_no_beats_the_scene(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    record_main(env.conn, [], [x[0]], [P], NOW)
    pair(env, p[0], x[0], 0.99)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_a_pre_links_no_blocks_that_pre_persons_files(env):
    env.folder("person", "P", [1])
    a = env.folder("unsorted", "A", [None] * 2)
    x = env.folder("unsorted", "X", [None])
    record_pre(env.conn, [a[1]], [x[0]], a[0], NOW)  # x is not the Pre person of the anchor a[0]
    record_match(env.conn, a[1], "same", P, NOW)  # ... which goes to P
    pair(env, a[1], x[0], 0.97)
    assemble(env.conn, env.settings)
    assert where(env, a[1]) == ("person", "P", "pre")
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_another_pre_person_is_a_source(env):
    a = env.folder("unsorted", "A", [None] * 2)
    x = env.folder("unsorted", "X", [None])
    env.folder("person", "P", [1])
    record_pre(env.conn, [a[1]], [], a[0], NOW)
    record_match(env.conn, a[1], "same", P, NOW)
    pair(env, a[1], x[0], 0.97)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("person", "P", "scene")


def test_a_combo_source_gives_the_combo(env):
    env.folder("person", "P", [1])
    env.folder("person", "Q", [2])
    c = env.folder("unsorted", "C", [None])
    x = env.folder("unsorted", "X", [None])
    record_main(env.conn, [c[0]], [], [P, Q], NOW)
    pair(env, c[0], x[0], 0.97)
    assemble(env.conn, env.settings)
    got, src = lump_of(env.conn, x[0]), lump_of(env.conn, c[0])
    assert (got["dest"], got["why"]) == ("combo", "scene") and got["combo"] == src["combo"]
    assert json.loads(got["combo"]) == [list(P), list(Q)]


def test_the_unknown_place_is_no_source(env):
    u = env.folder("人物", "人物不明\\U", [None])
    x = env.folder("unsorted", "X", [None])
    pair(env, u[0], x[0], 0.99)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, u[0])["dest"] == "unknown"
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_auto_above_one_turns_it_off(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 1.0)
    settings = replace(env.settings, scene=replace(env.settings.scene, auto=2.0))
    assemble(env.conn, settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_a_partial_assemble_reads_the_other_sources_from_the_lumps(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    assemble(env.conn, env.settings)
    pair(env, p[0], x[0], 0.97)
    assemble(env.conn, env.settings, pre_files={x[0]})
    assert where(env, x[0]) == ("person", "P", "scene")
    assert where(env, p[0]) == ("person", "P", "folder")


def test_scene_destinations_rule(env):
    a, b = ("person", "person", "P", None), ("person", "person", "Q", None)
    s = env.settings
    assert scene_destinations({1: [(10, 0.96, a), (11, 0.92, a)]}, s) == {1: a}
    assert scene_destinations({1: [(10, 0.96, a), (11, 0.91, b)]}, s) == {}
    assert scene_destinations({1: [(10, 0.94, a)], 2: []}, s) == {}


def test_the_owners_no_to_p_also_rules_out_a_combo_with_p(env):
    env.folder("person", "P", [1])
    env.folder("person", "Q", [2])
    c = env.folder("unsorted", "C", [None])
    x = env.folder("unsorted", "X", [None])
    record_main(env.conn, [c[0]], [], [P, Q], NOW)
    record_match(env.conn, x[0], "different", P, NOW)
    pair(env, c[0], x[0], 0.97)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, c[0])["dest"] == "combo"
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")


def test_a_scene_file_is_in_the_person_move_plan(env):
    from pmm.move.person_plan import compute_person_plan
    from pmm.structure.members import refresh
    from pmm.structure.persons import assign_keys
    from pmm.structure.tree import create

    p = env.folder("person", "P", [1] * 2)
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.97)
    env.build()
    cat = create(env.conn, "分類", None)
    pid, = assign_keys(env.conn, [P], cat, NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert lump_of(env.conn, x[0])["why"] == "scene"
    assert tuple(env.conn.execute("SELECT person_id, reason FROM person_files WHERE file_id=?",
                                  (x[0],)).fetchone()) == (pid, "pre")
    ops, _ = compute_person_plan(env.conn, env.settings, [cat])
    assert x[0] in {o.file_id for o in ops if o.state == "planned"}


def test_a_scene_file_shows_in_its_pre_folder(env):
    from pmm.lumps.browse import pre_folder_files, pre_folders

    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.97)
    assemble(env.conn, env.settings)
    page = pre_folder_files(env.conn, "unsorted", "X", 0, 50)
    assert [(i["file_id"], i["why"], i["dest"]) for i in page["items"]] == [(x[0], "scene", "person")]
    assert [(f["rel_dir"], f["files"]) for f in pre_folders(env.conn, "", "unsorted")] == [("X", 1)]


def test_an_answer_for_the_source_moves_the_scene_file_at_once(env):  # Review Focus 2
    from pmm.lumps.pre_fresh import refresh_pre

    env.folder("person", "P", [1])
    x0 = env.folder("unsorted", "X0", [1])
    x1 = env.folder("unsorted", "X1", [None])
    pair(env, x0[0], x1[0], 0.97)
    assemble(env.conn, env.settings)
    assert where(env, x1[0]) == ("undecided", None, "pre_faceless")
    record_match(env.conn, x0[0], "same", P, NOW)
    refresh_pre(env.conn, env.settings, {x0[0]})
    assert where(env, x1[0]) == ("person", "P", "scene")
    env.conn.execute("DELETE FROM pre_person_links WHERE file_id=?", (x0[0],))  # the answer is undone
    env.conn.commit()
    refresh_pre(env.conn, env.settings, {x0[0]})
    assert where(env, x1[0])[0] == "undecided"


def test_a_1b_join_moves_the_scene_file_with_its_person(env):
    from pmm.web.lumps_fresh import affected, refresh_folders

    p = env.folder("person", "P", [1])
    q = env.folder("person", "Q", [2])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.97)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("person", "P", "scene")
    row = {"kind": "pair", "a_root": "person", "a_dir": "P", "b_root": "person", "b_dir": "Q", "file_id": 0}
    before = affected(env.conn, row)
    record(env.conn, kind="pair", a=P, b=Q, verdict="same", score=0.9, now=NOW)
    refresh_folders(env.conn, env.settings, before | affected(env.conn, row))
    assert lump_of(env.conn, x[0])["person_dir"] == lump_of(env.conn, q[0])["person_dir"]
    assert lump_of(env.conn, x[0])["why"] == "scene"


def test_scene_mates_are_the_paired_lone_pre_files(env):
    from pmm.lumps.scene import scene_mates

    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 3)
    pair(env, p[0], x[0], 0.97)
    pair(env, x[2], x[1], 0.92)  # the pair may be stored with the source in either column
    assemble(env.conn, env.settings)
    assert scene_mates(env.conn, env.settings, {p[0]}) == {x[0]}
    assert scene_mates(env.conn, env.settings, {x[1]}) == {x[2]}
    assert scene_mates(env.conn, env.settings, {x[2], x[1]}) == set()  # a file is not its own mate
    assert scene_mates(env.conn, env.settings, set()) == set()


def test_gather_adds_scene_mates_without_walking_on(env):
    from pmm.lumps.pre_fresh import gather

    x = env.folder("unsorted", "X", [None] * 3)
    pair(env, x[0], x[1], 0.97)
    pair(env, x[1], x[2], 0.97)
    assemble(env.conn, env.settings)
    got = gather(env.conn, env.settings, {x[0]})
    assert x[1] in got and x[2] not in got


def test_a_scene_lump_in_the_database_is_no_source_in_a_partial_pass(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 2)
    pair(env, p[0], x[0], 0.97)
    pair(env, x[0], x[1], 0.97)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("person", "P", "scene")
    assemble(env.conn, env.settings, None, pre_files={x[1]})
    assert where(env, x[1])[0] == "undecided"


def test_a_1b_join_gives_the_undecided_scene_file_the_joined_person(env):
    from pmm.web.lumps_fresh import affected, refresh_folders

    p = env.folder("person", "P", [1])
    q = env.folder("person", "Q", [2])
    x = env.folder("unsorted", "X", [None])
    pair(env, p[0], x[0], 0.96)
    pair(env, q[0], x[0], 0.91)
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")  # two people: split
    row = {"kind": "pair", "a_root": "person", "a_dir": "P", "b_root": "person", "b_dir": "Q", "file_id": 0}
    before = affected(env.conn, row)
    record(env.conn, kind="pair", a=P, b=Q, verdict="same", score=0.9, now=NOW)
    refresh_folders(env.conn, env.settings, before | affected(env.conn, row))
    got = lump_of(env.conn, x[0])
    assert got["why"] == "scene" and got["dest"] == "person"
    assert got["person_dir"] == lump_of(env.conn, p[0])["person_dir"]


def test_a_pre_links_no_blocks_where_that_pre_person_goes(env):  # F-I1: wherever that Pre person goes
    p = env.folder("person", "P", [1])
    a = env.folder("unsorted", "A", [None] * 2)
    x = env.folder("unsorted", "X", [None])
    record_pre(env.conn, [a[1]], [x[0]], a[0], NOW)  # x is not the Pre person of the anchor a[0]
    record_match(env.conn, a[1], "same", P, NOW)  # ... which goes to P
    pair(env, p[0], x[0], 0.96)  # a P person-root file, no member of that Pre person
    assemble(env.conn, env.settings)
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")
    assemble(env.conn, env.settings, pre_files={x[0]})  # a partial pass reads that Pre person from the lumps
    assert where(env, x[0]) == ("undecided", None, "pre_faceless")
