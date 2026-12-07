from __future__ import annotations

import threading
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.db import open_db
from pmm.fs.winmove import move_no_replace
from pmm.move.claim import BatchBusy, batch_is_busy, claim_batch
from pmm.move.executor import execute_batch
from pmm.move.journal import Journal, StateConflict
from pmm.move.undo import undo_batch
from tests.test_move import Env, FakeSnapshot, env  # noqa: F401  (env is a fixture)


def _three(env: Env):
    ids = [env.add("person", f"d/f{i}.jpg", f"data{i}".encode()) for i in range(3)]
    return ids, env.plan(ids)


def _in_thread(fn):
    box = {}

    def run():
        try:
            box["result"] = fn()
        except BaseException as e:  # noqa: BLE001 - reported to the test
            box["error"] = e

    t = threading.Thread(target=run)
    t.start()
    return t, box


def _all_files_home(env: Env, ids) -> bool:
    return all((env.root("person") / f"d/f{i}.jpg").read_bytes() == f"data{i}".encode() for i in range(len(ids)))


def test_set_state_requires_the_expected_prior_state(env: Env, tmp_path):
    f = env.add("person", "x.jpg", b"i")
    batch = env.plan([f])
    env.run(batch)
    op = env.ops(batch)[0]
    assert op["state"] == "done"
    j = Journal(env.conn, tmp_path / "j" / "b.jsonl")
    with pytest.raises(StateConflict):
        j.set_state(op["id"], "skipped", "src_missing", expect="running")  # a stale run
    assert env.ops(batch)[0]["state"] == "done"
    assert not (tmp_path / "j" / "b.jsonl").exists()  # nothing journaled for the refused change
    j.set_state(op["id"], "undone", expect=("done",))
    assert env.ops(batch)[0]["state"] == "undone"


def test_second_execute_of_a_running_batch_is_refused_and_records_stay_consistent(env: Env):
    ids, batch = _three(env)
    started, release = threading.Event(), threading.Event()
    calls = {"n": 0}

    def slow_mover(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            started.set()
            assert release.wait(30)
        return move_no_replace(src, dst)

    def run_a():
        conn = open_db(env.settings.data_dir / "pmm.sqlite")
        try:
            return execute_batch(conn, env.settings, batch, FakeSnapshot(), slow_mover)
        finally:
            conn.close()

    t, box = _in_thread(run_a)
    try:
        assert started.wait(30)
        with pytest.raises(BatchBusy):
            env.run(batch)
        assert batch_is_busy(env.conn, env.settings, batch)
    finally:
        release.set()
        t.join(30)
    assert "error" not in box and box["result"].done == 3
    assert [o["state"] for o in env.ops(batch)] == ["done"] * 3
    assert env.conn.execute("SELECT state, runner FROM batches WHERE id=?", (batch,)).fetchone()[:] == ("done", None)
    rep = undo_batch(env.conn, env.settings, batch)
    assert rep.undone == 3 and rep.skipped == []
    assert _all_files_home(env, ids)


def test_second_undo_of_a_running_undo_is_refused(env: Env):
    ids, batch = _three(env)
    env.run(batch)
    started, release = threading.Event(), threading.Event()
    calls = {"n": 0}

    def slow_mover(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            started.set()
            assert release.wait(30)
        return move_no_replace(src, dst)

    def run_a():
        conn = open_db(env.settings.data_dir / "pmm.sqlite")
        try:
            return undo_batch(conn, env.settings, batch, slow_mover)
        finally:
            conn.close()

    t, box = _in_thread(run_a)
    try:
        assert started.wait(30)
        with pytest.raises(BatchBusy):
            undo_batch(env.conn, env.settings, batch)
        with pytest.raises(BatchBusy):  # execute is refused too while an undo holds the batch
            env.run(batch)
    finally:
        release.set()
        t.join(30)
    assert "error" not in box and box["result"].undone == 3
    assert [o["state"] for o in env.ops(batch)] == ["undone"] * 3
    assert _all_files_home(env, ids)


def test_stale_runner_of_a_dead_process_is_taken_over(env: Env):
    ids, batch = _three(env)
    env.conn.execute("UPDATE batches SET runner='execute:99999:dead', runner_since='2026-01-01' WHERE id=?", (batch,))
    env.conn.commit()
    assert not batch_is_busy(env.conn, env.settings, batch)  # nobody holds the lock file
    assert env.run(batch).done == 3
    assert env.conn.execute("SELECT runner FROM batches WHERE id=?", (batch,)).fetchone()[0] is None


def test_claim_is_released_after_an_exception(env: Env):
    _, batch = _three(env)
    with pytest.raises(RuntimeError):
        with claim_batch(env.conn, env.settings, batch, "execute"):
            raise RuntimeError("boom")
    assert env.conn.execute("SELECT runner FROM batches WHERE id=?", (batch,)).fetchone()[0] is None
    with claim_batch(env.conn, env.settings, batch, "execute"):
        pass


@pytest.fixture
def web_env(env: Env):
    env.settings = replace(env.settings, web=WebSettings(port=8765))
    return env


def test_web_execute_and_undo_return_409_while_the_batch_is_busy(web_env: Env, make_web_client):
    env = web_env
    ids, batch = _three(env)
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", FakeSnapshot())
    with claim_batch(env.conn, env.settings, batch, "execute"):
        r = web.post(f"/moves/{batch}/execute")
        assert r.status_code == 409 and "このバッチは実行中です" in r.json()["message"]
        r = web.post(f"/moves/{batch}/undo")
        assert r.status_code == 409 and "このバッチは実行中です" in r.json()["message"]
        page = web.get(f"/moves/{batch}").text
        assert 'id="exec"' not in page and 'id="undo"' not in page and "実行中" in page
    assert 'id="exec"' in web.get(f"/moves/{batch}").text
    assert web.post(f"/moves/{batch}/execute").status_code == 200
