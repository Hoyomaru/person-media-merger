from __future__ import annotations

import os

import pytest

from pmm.move.person_plan import PlanBlocked, compute_person_plan, compute_single_plan, movable, plan_person_move
from pmm.structure.members import refresh
from pmm.structure.persons import assign_keys, set_memo
from pmm.structure.tree import create
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def setup_a(env):
    """A: one person folder of seed 1 (with one faceless file), in category A\\A-1, memo 佐藤."""
    ids = env.folder("person", "A", [1] * 4 + [None])
    env.build()
    top = create(env.conn, "A", None)
    sub = create(env.conn, "A-1", top)
    (pid,) = assign_keys(env.conn, [("person", "A")], sub, NOW)
    set_memo(env.conn, pid, "佐藤")
    refresh(env.conn, env.face_store, env.settings)
    return ids, top, sub, pid


def test_destination_paths(env):
    ids, top, sub, pid = setup_a(env)
    ops, renames = compute_person_plan(env.conn, env.settings, [sub])
    want = os.path.join(str(env.target), "A", "A-1", "P00001_佐藤")
    planned = {o.file_id: o for o in ops if o.state == "planned"}
    assert set(planned) == set(ids) and renames == []
    assert all(os.path.dirname(o.dst) == want for o in planned.values())
    assert os.path.basename(planned[ids[0]].dst) == "f0.jpg"


def test_subtree_included(env):
    ids, top, sub, pid = setup_a(env)
    ops, _ = compute_person_plan(env.conn, env.settings, [top])
    assert {o.file_id for o in ops if o.state == "planned"} == set(ids)


def test_blocked_reasons(env):
    ids, top, sub, pid = setup_a(env)
    empty = create(env.conn, "空", None)
    assert "人物" in movable(env.conn, env.settings, empty)
    with pytest.raises(PlanBlocked):
        plan_person_move(env.conn, env.settings, [empty])
    assert env.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
    env.conn.execute("INSERT INTO main_pending(file_id, persons) VALUES (?, ?)", (ids[0], str(pid)))
    env.conn.commit()
    assert "主な人物" in movable(env.conn, env.settings, sub)
    env.conn.execute("DELETE FROM main_pending")
    env.conn.commit()
    assert movable(env.conn, env.settings, sub) is None


def test_no_target_dir_blocks(env):
    from dataclasses import replace
    ids, top, sub, pid = setup_a(env)
    s = replace(env.settings, people=replace(env.settings.people, target_dir=""))
    assert "target_dir" in movable(env.conn, s, sub)


def test_plan_writes_batch(env):
    ids, top, sub, pid = setup_a(env)
    bid = plan_person_move(env.conn, env.settings, [sub])
    assert tuple(env.conn.execute("SELECT kind, state FROM batches WHERE id=?", (bid,)).fetchone()) == ("person_move", "planned")
    assert env.conn.execute("SELECT COUNT(*) FROM move_ops WHERE batch_id=? AND state='planned'", (bid,)).fetchone()[0] == 5


def test_held_files_skipped(env):
    ids, top, sub, pid = setup_a(env)
    env.group([ids[0]], keep=[ids[1]])
    env.plan([ids[2]])  # a 1a retreat batch holds ids[2]
    ops, _ = compute_person_plan(env.conn, env.settings, [sub])
    reasons = {o.file_id: o.reason for o in ops}
    assert reasons[ids[2]] == "already_planned"


def test_single_people_to_genre_unsorted(env):
    env.folder("person", "A", [1] * 4)
    s = env.folder("person", "S", [7])
    g = env.folder("genre", "ダンス", [8])
    env.build()
    ops = compute_single_plan(env.conn, env.settings)
    dst = {o.file_id: o.dst for o in ops}
    genre_root = next(r.path for r in env.settings.roots if r.kind == "genre")
    assert dst == {s[0]: os.path.join(genre_root, "未分類", "f0.jpg")}  # the genre file stays where it is
    assert g[0] not in dst


def test_combo_destination(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.folder("genre", "M", [3, 4, 5, 6])
    fid = env.add_media("genre", "M\\two.jpg")
    env.add_face(fid, env.vec(1), idx=0, px=100.0)
    env.add_face(fid, env.vec(2), idx=0, px=97.5)
    env.build()
    cat = create(env.conn, "C", None)
    assign_keys(env.conn, [("person", "A"), ("person", "B")], cat, NOW)
    refresh(env.conn, env.face_store, env.settings)
    ops, _ = compute_person_plan(env.conn, env.settings, [cat])
    dst = {o.file_id: o.dst for o in ops}
    assert os.path.dirname(dst[fid]) == os.path.join(str(env.target), "C", "P00001+P00002")


def test_rename_planned_after_memo_change(env):
    ids, top, sub, pid = setup_a(env)
    old = os.path.join(str(env.target), "A", "A-1", "P00001_佐藤")
    env.conn.execute("INSERT INTO batches(id, kind, state) VALUES (90, 'person_move', 'done')")
    env.conn.execute("INSERT INTO placed(person_id, path, batch_id) VALUES (?, ?, 90)", (pid, old))
    for f in ids:  # the files are already there
        env.conn.execute("UPDATE files SET root='人物', rel_path=? WHERE id=?",
                         (os.path.join("A", "A-1", "P00001_佐藤", f"f{ids.index(f)}.jpg"), f))
    env.conn.execute("INSERT INTO person_folders(person_id, root, rel_dir) VALUES (?, '人物', ?)",
                     (pid, os.path.join("A", "A-1", "P00001_佐藤")))
    env.conn.commit()
    set_memo(env.conn, pid, "高橋")
    ops, renames = compute_person_plan(env.conn, env.settings, [sub])
    assert renames == [(old, os.path.join(str(env.target), "A", "A-1", "P00001_高橋"))]
    assert [o for o in ops if o.state == "planned"] == []


def _tag_run(env, pid):
    env.conn.execute("INSERT INTO unit_tags(person_id, tag_id, kind, value, in_name, name) VALUES (?, 'blond', 'look',"
                     " 0.9, 1, '金髪')", (pid,))
    env.conn.execute("INSERT INTO tag_runs(created_at, model, vocab_fp) VALUES (?, 'siglip2', 'x')", (NOW,))
    env.conn.commit()


def _name_tags(env, pid):
    return env.conn.execute("SELECT name_tags FROM persons WHERE id=?", (pid,)).fetchone()[0]


def test_blocked_plan_rolls_back_freeze(env):
    ids, top, sub, pid = setup_a(env)
    _tag_run(env, pid)
    env.conn.execute("INSERT INTO main_pending(file_id, persons) VALUES (?, ?)", (ids[0], str(pid)))
    env.conn.commit()
    with pytest.raises(PlanBlocked):
        plan_person_move(env.conn, env.settings, [sub])
    assert _name_tags(env, pid) is None
    assert not env.conn.in_transaction
    env.conn.execute("DELETE FROM main_pending")
    env.conn.commit()
    for f in ids:  # nothing to move: blocked after the freeze
        env.conn.execute("UPDATE files SET present=0 WHERE id=?", (f,))
    env.conn.commit()
    with pytest.raises(PlanBlocked):
        plan_person_move(env.conn, env.settings, [sub])
    assert _name_tags(env, pid) is None


def test_additions_and_single_entries_do_not_freeze(env):
    from tests.test_person_additions import placed_with_addition
    ids, new, cat, pid = placed_with_addition(env)  # placed while no tag run existed: still NULL
    assert _name_tags(env, pid) is None
    env.folder("person", "S", [7])
    env.build()
    refresh(env.conn, env.face_store, env.settings)
    _tag_run(env, pid)
    bid = plan_person_move(env.conn, env.settings, None, additions=True)
    assert _name_tags(env, pid) is None
    assert env.conn.execute("SELECT COUNT(*) FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == 0
    want = str(env.target / "A" / "P00001_佐藤")  # the placed folder, not a tagged name
    assert {os.path.dirname(r[0]) for r in env.conn.execute(
        "SELECT dst FROM move_ops WHERE batch_id=? AND state='planned'", (bid,))} == {want}
    plan_person_move(env.conn, env.settings, None, single=True)
    assert _name_tags(env, pid) is None
    assert [r[0] for r in env.conn.execute("SELECT name_tags FROM persons WHERE single=1")] == [None]
