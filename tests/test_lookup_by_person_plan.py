"""2026-11-29 予定制: the by-person page puts folders in a plan (bp_plans), and one run moves the plan person by
person through the same move as before (move_group), leaving what changed and what a stop left."""
from __future__ import annotations

import os

from pmm.lookup.by_person import Pick, add_to_plan, planned, remove_from_plan, run_plan
from pmm.move.snapshot import SnapshotRequired
from tests.test_lookup_by_person_move import P, Q, env, ix, picks, pre  # noqa: F401 (env is a fixture)
from tests.test_move import FakeSnapshot


def plan_all(env, person=P, whole=False):
    index = ix(env)
    ps = [Pick(p.folder, p.tier, p.mark, whole) for p in picks(index, person=person)]
    return add_to_plan(env.conn, index, person, ps)


def test_add_lists_and_removes(env):
    pre(env, r"a\1.jpg")
    pre(env, r"a\2.jpg")
    env.add("unsorted", r"a\bare.jpg", b"no face")
    assert plan_all(env) == (1, 0)
    (row,) = planned(env.conn).values()
    assert row.person == P and row.n == 2 and not row.whole
    assert plan_all(env, whole=True) == (1, 0)  # again: replaced, not doubled
    (row,) = planned(env.conn).values()
    assert row.whole and row.n == 3
    remove_from_plan(env.conn, [row.folder])
    assert planned(env.conn) == {}
    assert os.path.exists(env.root("unsorted") / "a" / "1.jpg")  # putting in a plan moves nothing


def test_changed_pick_is_not_planned(env):
    pre(env, r"a\1.jpg")
    pre(env, r"a\2.jpg")
    index = ix(env)
    (p,) = picks(index)
    assert add_to_plan(env.conn, index, P, [Pick(p.folder, p.tier, "0" * 16)]) == (0, 1)
    assert planned(env.conn) == {}


def test_run_moves_every_person_and_empties_the_plan(env):
    pre(env, r"a\1.jpg")
    pre(env, r"a\2.jpg")
    pre(env, r"q\1.jpg", person=Q)
    pre(env, r"q\2.jpg", person=Q)
    plan_all(env)
    plan_all(env, person=Q)
    seen = []
    rep = run_plan(env.conn, env.settings, ix(env), FakeSnapshot(), progress=seen.append)
    assert rep.moved == 4 and rep.changed == 0 and rep.stopped == [] and len(rep.batch_ids) == 2
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg"]
    assert sorted(os.listdir(env.root("person") / "Q")) == ["1.jpg", "2.jpg"]
    assert planned(env.conn) == {}
    assert [s.people_done for s in seen][-1] == 2


def test_run_keeps_one_copy_of_the_database(env):
    # one per batch would prune the copy from before the run away (db_backups_keep) when many people move
    pre(env, r"a\1.jpg")
    pre(env, r"q\1.jpg", person=Q)
    plan_all(env)
    plan_all(env, person=Q)
    rep = run_plan(env.conn, env.settings, ix(env), FakeSnapshot())
    copies = {env.conn.execute("SELECT db_backup FROM batches WHERE id=?", (b,)).fetchone()[0] for b in rep.batch_ids}
    assert len(rep.batch_ids) == 2 and len(copies) == 1 and None not in copies
    assert len(os.listdir(env.settings.data_dir / "backups")) == 1


def test_folder_changed_since_planned_stays_and_leaves_the_plan(env):
    pre(env, r"a\1.jpg")
    pre(env, r"a\2.jpg")
    plan_all(env)
    pre(env, r"a\3.jpg")  # a new file: the folder is not what the owner looked at
    rep = run_plan(env.conn, env.settings, ix(env), FakeSnapshot())
    assert rep.moved == 0 and rep.changed == 1 and planned(env.conn) == {}
    assert os.path.exists(env.root("unsorted") / "a" / "1.jpg")


def test_old_snapshot_keeps_the_plan(env):
    pre(env, r"a\1.jpg")
    pre(env, r"a\2.jpg")
    plan_all(env)
    try:
        run_plan(env.conn, env.settings, ix(env), FakeSnapshot(ok=False, message="古い"))
        raise AssertionError("no stop")
    except SnapshotRequired:
        pass
    assert len(planned(env.conn)) == 1


def test_skip_hides_until_the_folder_changes(env):  # 2026-11-29 見送る
    from pmm.lookup.by_person import group_by_person, hidden, skip_folders, skipped, unskip_folders

    pre(env, "a/1.jpg".replace("/", "\\"))
    pre(env, "a/2.jpg".replace("/", "\\"))
    index = ix(env)
    (p,) = picks(index)
    assert skip_folders(env.conn, index, P, [(p.folder, p.mark)]) == (1, 0)
    assert group_by_person(index, hidden(env.conn)) == []
    assert list(skipped(env.conn)) == [p.folder]
    pre(env, "a/3.jpg".replace("/", "\\"))  # the folder changed: the owner should look again
    index = ix(env)
    assert [len(g.rows) for g in group_by_person(index, hidden(env.conn))] == [1]
    unskip_folders(env.conn, [p.folder])
    assert skipped(env.conn) == {}


def test_skip_of_a_changed_folder_is_refused(env):
    from pmm.lookup.by_person import skip_folders, skipped

    pre(env, "a/1.jpg".replace("/", "\\"))
    index = ix(env)
    (p,) = picks(index)
    assert skip_folders(env.conn, index, P, [(p.folder, "0" * 16)]) == (0, 1)
    assert skipped(env.conn) == {}
