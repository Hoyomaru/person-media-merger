from __future__ import annotations

import os

import pytest

from pmm.move.executor import execute_batch
from pmm.move.person_plan import plan_person_move
from pmm.move.undo import undo_batch
from pmm.structure.persons import set_memo
from tests.structure_fixtures import StructureEnv
from tests.test_move import FakeSnapshot
from tests.test_person_move import ready, row


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def moved(env):
    ids, cat, pid = ready(env)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    return ids, cat, pid


def test_rename_folder_and_rows(env):
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    bid = plan_person_move(env.conn, env.settings, [cat])
    assert env.conn.execute("SELECT COUNT(*) FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == 1
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert (env.target / "A" / "P00001_高橋" / "f0.jpg").is_file()
    assert not (env.target / "A" / "P00001_佐藤").exists()
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_高橋", "f0.jpg"))
    assert env.conn.execute("SELECT path FROM placed WHERE person_id=?", (pid,)).fetchone()[0] == \
        str(env.target / "A" / "P00001_高橋")
    dirs = {r[0] for r in env.conn.execute("SELECT rel_dir FROM person_folders WHERE person_id=? AND root='人物'", (pid,))}
    assert dirs == {os.path.join("A", "P00001_高橋")}


def test_dst_exists_is_skipped_not_overwritten(env):
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    (env.target / "A" / "P00001_高橋").mkdir()
    (env.target / "A" / "P00001_高橋" / "someone.jpg").write_bytes(b"x")
    bid = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    state, reason = env.conn.execute("SELECT state, reason FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()
    assert (state, reason) == ("skipped", "dst_exists")
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert (env.target / "A" / "P00001_高橋" / "someone.jpg").read_bytes() == b"x"
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))


def test_undo_rename(env):
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    bid = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    undo_batch(env.conn, env.settings, bid)
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "undone"
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "undone"


def test_resume_running_dir_op(env):
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    bid = plan_person_move(env.conn, env.settings, [cat])
    os.rename(env.target / "A" / "P00001_佐藤", env.target / "A" / "P00001_高橋")  # moved, then the run died
    env.conn.execute("UPDATE dir_ops SET state='running' WHERE batch_id=?", (bid,))
    env.conn.execute("UPDATE batches SET state='running' WHERE id=?", (bid,))
    env.conn.commit()
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "done"
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_高橋", "f0.jpg"))


def test_older_move_cannot_be_undone_while_a_later_rename_stands(env):
    from pmm.move.undo import UndoBlocked
    ids, cat, pid = moved(env)
    first = env.conn.execute("SELECT MAX(id) FROM batches").fetchone()[0]
    set_memo(env.conn, pid, "高橋")
    second = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, second, FakeSnapshot())
    with pytest.raises(UndoBlocked):
        undo_batch(env.conn, env.settings, first)
    undo_batch(env.conn, env.settings, second)
    undo_batch(env.conn, env.settings, first)
    assert row(env, ids[0]) == ("person", "A\\f0.jpg")


def plan_rename(env):
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    return ids, plan_person_move(env.conn, env.settings, [cat])


def test_failed_rename_is_checked_on_the_disk(env):
    from pmm.fs.winmove import MoveResult
    ids, bid = plan_rename(env)

    def renamed_but_reported_error(src, dst):
        os.rename(src, dst)
        return MoveResult.OTHER, 64  # e.g. the network dropped after the rename
    execute_batch(env.conn, env.settings, bid, FakeSnapshot(), renamed_but_reported_error)
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "done"
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_高橋", "f0.jpg"))


def test_ambiguous_dir_op_is_judged_again(env):
    ids, bid = plan_rename(env)
    os.rename(env.target / "A" / "P00001_佐藤", env.target / "A" / "P00001_高橋")
    env.conn.execute("UPDATE dir_ops SET state='ambiguous' WHERE batch_id=?", (bid,))
    env.conn.execute("UPDATE batches SET state='running' WHERE id=?", (bid,))
    env.conn.commit()
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "done"
    assert row(env, ids[0])[1] == os.path.join("A", "P00001_高橋", "f0.jpg")


def test_unreachable_folders_stop_and_batch_not_done(env, monkeypatch):
    ids, bid = plan_rename(env)
    env.conn.execute("UPDATE dir_ops SET state='running' WHERE batch_id=?", (bid,))
    env.conn.execute("UPDATE batches SET state='running' WHERE id=?", (bid,))
    env.conn.commit()
    monkeypatch.setattr("pmm.move.dirmove._isdir", lambda p: False)  # the NAS does not answer
    rep = execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    monkeypatch.undo()
    assert rep.errors and env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "running"
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "running"


def test_undo_with_unreachable_folder_stops(env, monkeypatch):
    ids, bid = plan_rename(env)
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    monkeypatch.setattr("pmm.move.dirmove._isdir", lambda p: False)
    rep = undo_batch(env.conn, env.settings, bid)
    monkeypatch.undo()
    assert rep.errors
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "done"
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "done"


def test_older_rename_blocked_by_newer_file_move_into_it(env):
    from pmm.move.undo import UndoBlocked
    from tests.test_person_move import realize
    ids, bid = plan_rename(env)
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    extra = env.add_media("person", "A\\late.jpg", faces=[env.vec(1)])
    realize(env, [extra])
    env.build()
    from pmm.structure.members import refresh
    refresh(env.conn, env.face_store, env.settings)
    cat = env.conn.execute("SELECT category_id FROM persons").fetchone()[0]
    later = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, later, FakeSnapshot())
    with pytest.raises(UndoBlocked):
        undo_batch(env.conn, env.settings, bid)


def test_batch_page_lists_folder_renames(env, make_web_client):
    from dataclasses import replace

    from pmm.config import WebSettings
    ids, bid = plan_rename(env)
    env.settings = replace(env.settings, web=WebSettings(port=8765))
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    t = web.get(f"/moves/{bid}").text
    assert "フォルダの付け替え" in t and "P00001_高橋" in t


def test_file_of_another_person_in_a_renamed_folder_is_left_out_not_carried(env):
    """A file in a placed folder this plan renames: carried along only when it is that folder's own person's;
    a file decided for someone else is shown as left out, not taken along to the wrong person."""
    from pmm.fs.naming import name_key
    from pmm.move.person_plan import _file_ops

    ids, cat, pid = moved(env)
    old, new = str(env.target / "A" / "P00001_佐藤"), str(env.target / "A" / "P00001_高橋")
    carried = {name_key(old): name_key(new)}
    assert _file_ops(env.conn, env.settings, {}, ids[0], new, carried) == []  # its own person: the rename takes it
    other = str(env.target / "A" / "P00002_田中")
    ops = _file_ops(env.conn, env.settings, {}, ids[0], other, carried)
    assert [(o.state, o.reason) for o in ops] == [("skipped", "in_renamed_folder")]
    assert ops[0].src == os.path.join(old, "f0.jpg") and ops[0].dst == os.path.join(other, "f0.jpg")
    planned = _file_ops(env.conn, env.settings, {}, ids[0], other, {})  # no rename: moved as usual
    assert [o.state for o in planned] == ["planned"]


def test_rename_skips_are_reported_apart_from_file_ops(env):
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    (env.target / "A" / "P00001_高橋").mkdir()
    bid = plan_person_move(env.conn, env.settings, [cat])
    rep = execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    did = env.conn.execute("SELECT id FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0]
    assert rep.dir_skipped == [(did, "dst_exists")]
    assert all(i != did or r != "dst_exists" for i, r in rep.skipped)


def test_rename_mover_oserror_stops_the_batch(env):
    ids, bid = plan_rename(env)

    def broken(src, dst):
        raise OSError(5, "share dropped")
    rep = execute_batch(env.conn, env.settings, bid, FakeSnapshot(), broken)
    assert rep.errors == [(0, "error:5")]
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "running"
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "running"


def test_rename_parent_made_is_recorded_and_removed_by_undo(env):
    ids, bid = plan_rename(env)
    new = env.target / "B" / "P00001_高橋"
    env.conn.execute("UPDATE dir_ops SET dst=? WHERE batch_id=?", (str(new), bid))
    env.conn.commit()
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert (new / "f0.jpg").is_file()
    made = [r[0] for r in env.conn.execute("SELECT path FROM created_dirs WHERE batch_id=?", (bid,))]
    assert made == [str(env.target / "B")]
    undo_batch(env.conn, env.settings, bid)
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert not (env.target / "B").exists()


def test_rename_parent_that_cannot_be_made_stops_the_batch(env, monkeypatch):
    ids, bid = plan_rename(env)
    env.conn.execute("UPDATE dir_ops SET dst=? WHERE batch_id=?", (str(env.target / "B" / "P00001_高橋"), bid))
    env.conn.commit()

    def no_mkdir(p, *a, **k):
        raise PermissionError(13, "denied")
    monkeypatch.setattr("pmm.move.executor.os.mkdir", no_mkdir)
    rep = execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    monkeypatch.undo()
    assert rep.errors == [(0, "error:13")]
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "planned"


def test_a_rename_that_cannot_go_back_now_is_tried_again(env):
    """Explorer holds the renamed folder open (access denied): the rename stays 'done' for the next undo instead
    of being recorded as undo_skipped for good (2026-12-03)."""
    from pmm.fs.winmove import MoveResult, move_no_replace

    ids, bid = plan_rename(env)
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())

    def folder_held(src, dst):
        if os.path.isdir(src):
            return MoveResult.OTHER, 5
        return move_no_replace(src, dst)

    rep = undo_batch(env.conn, env.settings, bid, folder_held)
    assert rep.dir_skipped == [] and [r for _, r in rep.errors] == ["error:5"]
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "done"
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "done"
    undo_batch(env.conn, env.settings, bid)
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "undone"


def test_an_undo_that_died_right_after_the_rename_is_settled_by_the_next_one(env):
    """The folder went back, then the run died before it was recorded. The next undo used to see dst missing and
    skip it for good (dst_missing), leaving the files' rows at a path that no longer exists."""
    from pmm.fs.winmove import move_no_replace

    ids, bid = plan_rename(env)
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())

    class Crash(BaseException):
        pass

    def rename_then_die(src, dst):
        result = move_no_replace(src, dst)
        if os.path.isdir(dst):
            raise Crash
        return result

    with pytest.raises(Crash):
        undo_batch(env.conn, env.settings, bid, rename_then_die)
    rep = undo_batch(env.conn, env.settings, bid)
    assert rep.dir_skipped == []
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "undone"


def test_a_rename_the_undo_skipped_is_tried_again(env):
    """The old name was taken when the undo ran; once the owner has cleared it, the next undo puts the folder back."""
    ids, cat, pid = moved(env)
    set_memo(env.conn, pid, "高橋")
    bid = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    (env.target / "A" / "P00001_佐藤").mkdir()  # something else took the old name
    rep = undo_batch(env.conn, env.settings, bid)
    assert rep.dir_skipped and rep.dir_skipped[0][1] == "src_taken"
    state = lambda: env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0]
    assert state() != "undone"

    (env.target / "A" / "P00001_佐藤").rmdir()
    rep = undo_batch(env.conn, env.settings, bid)
    assert rep.dir_skipped == []
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))
    assert env.conn.execute("SELECT state FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == "undone"
    assert state() == "undone"
