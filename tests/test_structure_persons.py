from __future__ import annotations

import pytest

from pmm.people.decisions import Conflict, Persons, record, undo
from pmm.structure.persons import assign, assign_keys, candidates, fix, merge, person_of_folder, set_memo
from pmm.structure.tree import TreeError, create
from tests.structure_fixtures import NOW, StructureEnv

A, B, C, D, E = ("person", "A"), ("person", "B"), ("person", "C"), ("genre", "D"), ("person", "E")


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.world()
    yield e
    e.face_store.close()


def same(env, a, b):
    return record(env.conn, kind="pair", a=a, b=b, verdict="same", score=0.7, now=NOW)


def number(env, pid):
    return env.conn.execute("SELECT number FROM persons WHERE id=?", (pid,)).fetchone()[0]


def test_candidates_from_1b_people_and_lone_folders(env):
    same(env, A, B)
    got = {tuple(sorted(c["folders"])): c for c in candidates(env.conn)}
    assert set(got) == {(A, B), (C,), (E,)}  # D is a mix: not a person
    ab = got[(A, B)]
    assert ab["files"] == 11 and len(ab["faces"]) == 3 and ab["memo"] == "A"
    assert got[(C,)]["memo"] == "C"


def test_fixed_people_leave_the_candidates(env):
    fix(env.conn, C, NOW)
    assert (C,) not in {tuple(c["folders"]) for c in candidates(env.conn)}


def test_numbers_follow_assignment_order_and_never_change(env):
    cat = create(env.conn, "分類", None)
    other = create(env.conn, "別", None)
    pc, pa = assign_keys(env.conn, [C, A], cat, NOW)
    assert (number(env, pc), number(env, pa)) == (1, 2)
    assign(env.conn, [pc], other, NOW)
    assert number(env, pc) == 1
    assert env.conn.execute("SELECT category_id FROM persons WHERE id=?", (pc,)).fetchone()[0] == other
    assert fix(env.conn, C, NOW) == pc  # already fixed
    assign(env.conn, [pc], None, NOW)
    assert env.conn.execute("SELECT category_id FROM persons WHERE id=?", (pc,)).fetchone()[0] is None


def test_fix_takes_all_folders_of_the_1b_person_and_memo(env):
    same(env, A, B)
    pid = fix(env.conn, B, NOW)
    folders = {(r[0], r[1]) for r in env.conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=?", (pid,))}
    assert folders == {A, B}
    assert env.conn.execute("SELECT memo FROM persons WHERE id=?", (pid,)).fetchone()[0] == "A"


def test_memo_validation(env):
    pid = fix(env.conn, C, NOW)
    with pytest.raises(TreeError):
        set_memo(env.conn, pid, "a/b")
    with pytest.raises(TreeError):
        set_memo(env.conn, pid, "あ" * 85)
    set_memo(env.conn, pid, "金髪")
    assert env.conn.execute("SELECT memo FROM persons WHERE id=?", (pid,)).fetchone()[0] == "金髪"


def test_merge_keeps_smaller_number(env):
    p1 = fix(env.conn, C, NOW)
    p2 = fix(env.conn, E, NOW)
    assert merge(env.conn, p2, p1) == p1
    assert env.conn.execute("SELECT merged_into FROM persons WHERE id=?", (p2,)).fetchone()[0] == p1
    assert person_of_folder(env.conn, E) == p1


def test_same_between_fixed_people_merges(env):
    p1 = fix(env.conn, C, NOW)
    p2 = fix(env.conn, E, NOW)
    same(env, E, C)
    assert person_of_folder(env.conn, E) == p1 and person_of_folder(env.conn, C) == p1
    assert env.conn.execute("SELECT merged_into FROM persons WHERE id=?", (p2,)).fetchone()[0] == p1


def test_same_with_unfixed_folder_joins_person(env):
    pa = fix(env.conn, A, NOW)
    same(env, B, A)
    assert person_of_folder(env.conn, B) == pa


def test_undo_that_splits_fixed_person_is_refused(env):
    did = same(env, A, B)
    fix(env.conn, A, NOW)
    with pytest.raises(Conflict) as e:
        undo(env.conn, did)
    assert "番号" in str(e.value)
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0] == 1


def test_fixed_person_folders_stay_together_in_1b(env):
    pid = fix(env.conn, C, NOW)
    env.conn.execute("INSERT INTO person_folders(person_id, root, rel_dir) VALUES (?, '人物', 'X\\P00001')", (pid,))
    env.conn.commit()
    p = Persons.load(env.conn)
    assert p.person_of(("人物", "X\\P00001")) == p.person_of(C)


def test_web_undo_of_a_fixed_same_is_409(env, make_web_client):
    from dataclasses import replace

    from pmm.config import WebSettings
    env.settings = replace(env.settings, web=WebSettings(port=8765))
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    did = same(env, A, B)
    fix(env.conn, A, NOW)
    r = web.post(f"/people/decisions/{did}/undo")
    assert r.status_code == 409 and "番号" in r.json()["message"]


def test_person_root_faceless_folder_is_a_candidate(env):  # lumps plan 1-3, spec 5.2
    from pmm.lumps.assemble import assemble

    env.folder("person", "N", [None] * 3)
    env.build()
    assemble(env.conn, env.settings)
    got = {c["key"]: c for c in candidates(env.conn)}
    assert ("person", "N") in got and got[("person", "N")]["files"] == 3


def test_person_root_mixed_folder_is_a_candidate(env):  # lumps plan 1-2, spec 5.2
    env.folder("person", "M", [1, 1, 1, 2, 2, 3])
    env.build()
    est = env.conn.execute("SELECT est_kind FROM people_folders WHERE root='person' AND rel_dir='M'").fetchone()[0]
    assert est in ("multi", "mixed")
    assert ("person", "M") in {c["key"] for c in candidates(env.conn)}


# --- stage 4: a new person from Pre gets a number like any other -------------------------------------------------

def _pre_person(env, rel="X", n=3):
    from tests.test_pre_people import join

    a = env.folder("unsorted", rel, [5] * n)
    env.build()
    join(env, a)
    return a


def test_new_pre_person_can_be_numbered_and_moved(env):
    from pmm.move.person_plan import compute_person_plan
    from pmm.people.pre_people import record_match
    from pmm.structure.members import refresh

    a = _pre_person(env, "dl\\X")
    record_match(env.conn, a[0], "new", None, NOW)
    refresh(env.conn, env.face_store, env.settings)
    c = next(c for c in candidates(env.conn) if c["key"] == ("", f"pre:{a[0]}"))
    assert c["files"] == 3 and c["memo"] == f"Pre の新しい人物 #{a[0]}" and c["folders"] == [c["key"]]
    assert len(c["faces"]) == 1 and c["where"] == ["unsorted / dl / X"]
    cat = create(env.conn, "分類", None)
    pid, = assign_keys(env.conn, [c["key"]], cat, NOW)
    assert env.conn.execute("SELECT memo FROM persons WHERE id=?", (pid,)).fetchone()[0] == "X"
    assert all(c["key"] != ("", f"pre:{a[0]}") for c in candidates(env.conn))
    refresh(env.conn, env.face_store, env.settings)
    assert sorted(r[0] for r in env.conn.execute("SELECT file_id FROM person_files WHERE person_id=?", (pid,))) == sorted(a)
    ops, _ = compute_person_plan(env.conn, env.settings, [cat])
    assert sorted(o.file_id for o in ops if o.state == "planned") == sorted(a)


def test_numbered_new_person_later_matched_to_p(env):  # Review Focus 5
    from pmm.move.person_plan import PlanBlocked, plan_person_move
    from pmm.people.pre_people import record_match
    from pmm.structure.members import refresh

    a = _pre_person(env)
    record_match(env.conn, a[0], "new", None, NOW)
    refresh(env.conn, env.face_store, env.settings)
    cat, other = create(env.conn, "新", None), create(env.conn, "人物", None)
    new_pid, p = assign_keys(env.conn, [("", f"pre:{a[0]}")], cat, NOW)[0], assign_keys(env.conn, [A], other, NOW)[0]
    record_match(env.conn, a[1], "same", A, "2026-11-15T11:00:00")  # later: the Pre person is A's
    refresh(env.conn, env.face_store, env.settings)
    owners = {r[0] for r in env.conn.execute(
        f"SELECT person_id FROM person_files WHERE file_id IN ({','.join('?' * len(a))})", a)}
    assert owners == {p}
    assert env.conn.execute("SELECT COUNT(*) FROM person_files WHERE person_id=?", (new_pid,)).fetchone()[0] == 0
    with pytest.raises(PlanBlocked, match="動かすものがありません"):
        plan_person_move(env.conn, env.settings, [cat])
    assert plan_person_move(env.conn, env.settings, [other]) > 0
