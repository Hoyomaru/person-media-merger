"""Spec 2026-11-23-lookup-move 5.2, 5.3: the one-click move from the lookup window into a person folder, flat."""
from __future__ import annotations

import os

import pytest

from pmm.lookup.move import plan_lookup_move
from tests.test_move import Env


@pytest.fixture
def env(tmp_path) -> Env:
    return Env(tmp_path)


def dest(env: Env) -> str:
    return str(env.root("person") / "P")


def planned(plan) -> dict[int, str]:
    return {o.file_id: o.dst for o in plan.ops if o.state == "planned"}


def test_files_go_flat_into_the_person_folder(env):
    a = env.add("unsorted", "旅行\\a.jpg", b"aaa")
    b = env.add("unsorted", "旅行\\sub\\b.jpg", b"bbb")
    plan = plan_lookup_move(env.conn, env.settings, [a, b], dest(env))
    assert planned(plan) == {a: os.path.join(dest(env), "a.jpg"), b: os.path.join(dest(env), "b.jpg")}
    assert plan.dups == [] and plan.skipped == {}
    assert next(o for o in plan.ops if o.file_id == a).src == str(env.root("unsorted") / "旅行" / "a.jpg")


def test_names_collide_get_numbers(env):  # Review Focus 3
    env.add("person", "P\\a.jpg", b"there")
    x = env.add("unsorted", "t\\x\\a.jpg", b"one")
    y = env.add("unsorted", "t\\y\\A.JPG", b"two")
    z = env.add("unsorted", "t\\z\\a.jpg", b"three")
    plan = plan_lookup_move(env.conn, env.settings, [x, y, z], dest(env))
    got = {k: os.path.basename(v) for k, v in planned(plan).items()}
    assert got == {x: "a (2).jpg", y: "A (3).JPG", z: "a (4).jpg"}
    assert plan.dups == []


def test_same_content_is_a_duplicate(env):
    keep = env.add("person", "P\\a.jpg", b"same")
    pre = env.add("unsorted", "t\\a.jpg", b"same")
    plan = plan_lookup_move(env.conn, env.settings, [pre], dest(env))
    assert planned(plan) == {} and plan.dups == [(keep, pre)]


def test_same_content_within_the_click_is_a_duplicate(env):
    first = env.add("unsorted", "t\\x\\a.jpg", b"same")
    second = env.add("unsorted", "t\\y\\a.jpg", b"same")
    plan = plan_lookup_move(env.conn, env.settings, [first, second], dest(env))
    assert planned(plan) == {first: os.path.join(dest(env), "a.jpg")}
    assert plan.dups == [(first, second)]


def test_same_content_on_disk_but_not_in_the_db_gets_a_number(env):
    (env.root("person") / "P").mkdir()
    (env.root("person") / "P" / "a.jpg").write_bytes(b"same")
    pre = env.add("unsorted", "t\\a.jpg", b"same")
    plan = plan_lookup_move(env.conn, env.settings, [pre], dest(env))
    assert planned(plan) == {pre: os.path.join(dest(env), "a (2).jpg")} and plan.dups == []


def test_sidecar_moves_with_its_file(env):
    a = env.add("unsorted", "t\\a.jpg", b"aaa")
    x = env.add("unsorted", "t\\a.xmp", b"<xmp/>", kind="sidecar", parent=a)
    plan = plan_lookup_move(env.conn, env.settings, [a], dest(env))
    side = next(o for o in plan.ops if o.file_id == x)
    assert side.state == "planned" and side.sidecar_of == a and side.dst == os.path.join(dest(env), "a.xmp")
    assert planned(plan)[a] == os.path.join(dest(env), "a.jpg")


def test_held_files_are_skipped(env):  # Review Focus 5
    a = env.add("unsorted", "t\\a.jpg", b"aaa")
    b = env.add("unsorted", "t\\b.jpg", b"bbb")
    env.plan([a])  # a planned retreat batch holds a
    old = env.conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', 't', 'done')").lastrowid
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?, 1, ?, 's', 'd', 'done')",
                     (old, b))
    env.conn.commit()
    plan = plan_lookup_move(env.conn, env.settings, [a, b], dest(env))
    assert plan.skipped == {"already_planned": 1}
    assert set(planned(plan)) == {b}  # an earlier person move does not hold a file


def test_non_media_rows_are_skipped(env):
    a = env.add("unsorted", "t\\a.jpg", b"aaa")
    o = env.add("unsorted", "t\\memo.txt", b"memo", kind="other")
    plan = plan_lookup_move(env.conn, env.settings, [a, o], dest(env))
    assert plan.skipped == {"unsupported_kind": 1} and set(planned(plan)) == {a}


# ---- Task 4: run, clean up, undo


NOW = "2026-11-23T12:00:00"


def trip(env: Env, n: int = 3) -> tuple[list[int], str]:
    ids = [env.add("unsorted", f"旅行\\f{i}.jpg", f"photo-{i}".encode()) for i in range(n)]
    return ids, str(env.root("unsorted") / "旅行")


def go(env: Env, ids, folder, snap=None):
    from pmm.lookup.move import run_lookup_move
    from tests.test_move import FakeSnapshot

    return run_lookup_move(env.conn, env.settings, ids, dest(env), [folder], snap or FakeSnapshot(), now=lambda: NOW)


def place(env: Env, fid: int) -> tuple[str, str]:
    return tuple(env.conn.execute("SELECT root, rel_path FROM files WHERE id=?", (fid,)).fetchone())


def counts(env: Env) -> tuple[int, int, int]:
    return tuple(env.conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                 for t in ("batches", "move_ops", "dup_groups"))


def test_move_moves_and_removes_the_folder(env):
    ids, folder = trip(env)
    r = go(env, ids, folder)
    assert sorted(os.listdir(dest(env))) == ["f0.jpg", "f1.jpg", "f2.jpg"]
    assert all(place(env, f) == ("person", f"P\\f{i}.jpg") for i, f in enumerate(ids))
    assert not os.path.exists(folder) and folder in r.removed
    assert len(r.batch_ids) == 1 and r.moved == 3 and r.dups == 0 and r.folders_left == [] and not r.stopped
    assert env.conn.execute("SELECT kind, state FROM batches WHERE id=?", (r.batch_ids[0],)).fetchone()[:] == (
        "person_move", "done")


def test_old_snapshot_writes_nothing(env):  # Review Focus 1
    from pmm.move.snapshot import SnapshotRequired
    from tests.test_move import FakeSnapshot

    ids, folder = trip(env)
    env.add("person", "P\\f0.jpg", b"photo-0")  # would make a duplicate group
    with pytest.raises(SnapshotRequired):
        go(env, ids, folder, FakeSnapshot(ok=False, message="old"))
    assert counts(env) == (0, 0, 0)
    assert sorted(os.listdir(folder)) == ["f0.jpg", "f1.jpg", "f2.jpg"]


def test_duplicate_is_retreated_in_its_own_batch(env):
    ids, folder = trip(env, 2)
    keep = env.add("person", "P\\f0.jpg", b"photo-0")
    r = go(env, ids, folder)
    kinds = [env.conn.execute("SELECT kind FROM batches WHERE id=?", (b,)).fetchone()[0] for b in r.batch_ids]
    assert kinds == ["dup_retreat", "person_move"] and r.dups == 1 and r.moved == 1
    assert (env.root("unsorted") / "_重複退避" / "旅行" / "f0.jpg").read_bytes() == b"photo-0"
    assert (env.root("person") / "P" / "f0.jpg").read_bytes() == b"photo-0" and place(env, keep) == ("person", "P\\f0.jpg")
    assert (env.root("person") / "P" / "f1.jpg").exists() and not os.path.exists(folder)


def test_a_click_keeps_one_copy_of_the_database(env):
    ids, folder = trip(env, 2)
    env.add("person", "P\\f0.jpg", b"photo-0")  # a duplicates' batch, then the move
    r = go(env, ids, folder)
    copies = {env.conn.execute("SELECT db_backup FROM batches WHERE id=?", (b,)).fetchone()[0] for b in r.batch_ids}
    assert len(r.batch_ids) == 2 and len(copies) == 1 and None not in copies
    assert len(os.listdir(env.settings.data_dir / "backups")) == 1


def test_other_files_keep_the_folder(env):  # Review Focus 2
    ids, folder = trip(env)
    (env.root("unsorted") / "旅行" / "memo.txt").write_bytes(b"not in the db")
    r = go(env, ids, folder)
    assert r.moved == 3 and r.folders_left == [folder] and r.removed == []
    assert os.listdir(folder) == ["memo.txt"]


def test_junk_only_folder_is_removed(env):
    ids, folder = trip(env)
    (env.root("unsorted") / "旅行" / "Thumbs.db").write_bytes(b"junk")
    r = go(env, ids, folder)
    assert not os.path.exists(folder) and r.folders_left == []


def test_only_the_opened_folder_is_cleaned(env):
    other = env.add("unsorted", "old\\x.jpg", b"x")
    env.conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', 't', 'done')")
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (1, 1, ?, ?, 'd', 'done')",
                     (other, str(env.root("unsorted") / "old" / "gone.jpg")))
    env.conn.commit()
    os.remove(env.root("unsorted") / "old" / "x.jpg")  # "old" is now an emptied folder of an earlier move
    ids, folder = trip(env)
    go(env, ids, folder)
    assert (env.root("unsorted") / "old").is_dir() and not os.path.exists(folder)


def test_subfolders_of_the_opened_folder_go_too(env):
    a = env.add("unsorted", "旅行\\a.jpg", b"a")
    b = env.add("unsorted", "旅行\\day2\\b.jpg", b"b")
    r = go(env, [a, b], str(env.root("unsorted") / "旅行"))
    assert r.moved == 2 and not (env.root("unsorted") / "旅行").exists() and env.root("unsorted").is_dir()


def test_undo_brings_files_and_folder_back(env):  # Review Focus 4
    from pmm.lookup.move import undo_lookup_move

    ids, folder = trip(env, 2)
    env.add("person", "P\\f0.jpg", b"photo-0")
    (env.root("unsorted") / "旅行" / "Thumbs.db").write_bytes(b"junk")
    r = go(env, ids, folder)
    assert not os.path.exists(folder)
    undo_lookup_move(env.conn, env.settings, r.batch_ids)
    assert sorted(os.listdir(folder)) == ["f0.jpg", "f1.jpg"]  # the junk file does not come back
    assert all(place(env, f) == ("unsorted", f"旅行\\f{i}.jpg") for i, f in enumerate(ids))
    assert os.listdir(dest(env)) == ["f0.jpg"]
    assert {r[0] for r in env.conn.execute("SELECT state FROM batches")} == {"undone"}


def test_busy_move_writes_nothing(env):  # Review Focus 5
    from pmm.move.claim import BatchBusy, claim_batch

    other = env.plan([env.add("person", "d\\o.jpg", b"o")])
    ids, folder = trip(env)
    before = counts(env)
    with claim_batch(env.conn, env.settings, other, "execute"):
        with pytest.raises(BatchBusy):
            go(env, ids, folder)
    assert counts(env) == before
    assert sorted(os.listdir(folder)) == ["f0.jpg", "f1.jpg", "f2.jpg"]


def test_nothing_to_move_is_blocked(env):
    from pmm.move.person_plan import PlanBlocked

    o = env.add("unsorted", "t\\memo.txt", b"memo", kind="other")
    with pytest.raises(PlanBlocked):
        go(env, [o], str(env.root("unsorted") / "t"))
    assert counts(env) == (0, 0, 0)


# ---- final review


class FlakySnap:
    """Answers ok `good` times, then says the snapshot is too old (the RPC fails closed on any hiccup)."""

    def __init__(self, good: int):
        self.good = good

    def check(self, now=None):
        from pmm.move.snapshot import SnapshotStatus

        self.good -= 1
        ok = self.good >= 0
        return SnapshotStatus(ok, "auto-1" if ok else None, None, "ok" if ok else "old")


def test_snapshot_failing_between_the_batches_is_a_stop_not_nothing(env):  # final review, Important 1
    ids, folder = trip(env, 2)
    env.add("person", "P\\f0.jpg", b"photo-0")
    r = go(env, ids, folder, FlakySnap(2))  # the first check and the duplicates' batch pass, the move's fails
    assert r.stopped and len(r.batch_ids) == 2 and r.dups == 1 and r.moved == 0
    states = [env.conn.execute("SELECT kind, state FROM batches WHERE id=?", (b,)).fetchone()[:] for b in r.batch_ids]
    assert states == [("dup_retreat", "done"), ("person_move", "planned")]


def test_a_file_no_longer_in_pre_is_not_moved(env):  # final review, Important 2
    a = env.add("unsorted", "t\\a.jpg", b"aaa")
    elsewhere = env.add("person", "Q\\x.jpg", b"moved to Q since the window read its index")
    plan = plan_lookup_move(env.conn, env.settings, [a, elsewhere], dest(env))
    assert set(planned(plan)) == {a} and plan.skipped == {"not_in_pre": 1}


def test_undo_drops_the_duplicate_groups_the_click_made(env):
    from pmm.lookup.move import undo_lookup_move
    from pmm.move.planner import unmoved_retreats

    ids, folder = trip(env, 2)
    env.add("person", "P\\f0.jpg", b"photo-0")
    r = go(env, ids, folder)
    assert r.dups == 1 and env.conn.execute("SELECT count(*) FROM dup_groups").fetchone()[0] == 1
    assert undo_lookup_move(env.conn, env.settings, r.batch_ids) == 0
    assert place(env, ids[0]) == ("unsorted", "旅行\\f0.jpg")
    assert env.conn.execute("SELECT count(*) FROM dup_groups").fetchone()[0] == 0
    assert unmoved_retreats(env.conn)["files"] == 0  # the next duplicate retreat does not take it again


def test_undo_of_a_click_is_all_or_nothing(env):
    """Its duplicates' batch was undone from the move history: undoing the click checks every batch first and
    takes back nothing, instead of undoing the move and then stopping (2026-12-03)."""
    import pytest

    from pmm.lookup.move import undo_lookup_move
    from pmm.move.undo import undo_batch

    ids, folder = trip(env, 2)
    env.add("person", "P\\f0.jpg", b"photo-0")
    r = go(env, ids, folder)
    dup_batch, move_batch = r.batch_ids
    undo_batch(env.conn, env.settings, dup_batch)
    with pytest.raises(ValueError, match="not undoable"):
        undo_lookup_move(env.conn, env.settings, r.batch_ids)
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (move_batch,)).fetchone()[0] == "done"
