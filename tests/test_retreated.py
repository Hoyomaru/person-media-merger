"""B4 (spec 2026-11-27-retreated): the retreated files page, its check and its open-folder button."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.move.planner import plan_retreat
from pmm.move.retreated import check_batch, retreated_batches
from pmm.move.undo import undo_batch
from tests.test_move import Env


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    return e


def three(env):
    ids = [env.add("person", os.path.join("a", f"{n}.jpg"), n.encode() * 10) for n in ("x", "y", "z")]
    groups = [env.group([i]) for i in ids]
    bid = plan_retreat(env.conn, env.settings, groups, "dup_retreat")
    env.run(bid)
    return bid, ids


def test_lists_done_retreat_batches_only(env):
    bid, _ = three(env)
    rows = retreated_batches(env.conn, env.settings)
    assert [r["id"] for r in rows] == [bid]
    r = rows[0]
    assert r["files"] == 3 and r["bytes"] == 30 and r["kind"] == "dup_retreat"
    assert r["folders"] == [str(env.root("person") / "_重複退避")]
    undo_batch(env.conn, env.settings, bid)
    assert retreated_batches(env.conn, env.settings) == []


def test_check_sorts_ok_missing_keep_and_gone(env):
    bid, ids = three(env)
    ops = {o["file_id"]: o for o in env.ops(bid)}
    os.remove(ops[ids[1]]["dst"])  # the owner deleted it already
    keep = env.conn.execute("SELECT f.rel_path FROM files f WHERE f.id=?", (ops[ids[2]]["keep_file_id"],)).fetchone()[0]
    os.remove(env.root("person") / keep)  # the kept copy is gone: look before deleting
    out = check_batch(env.conn, env.settings, bid)
    assert (out["ok"], out["gone"], out["no_keep"], out["unreachable"]) == (1, 1, 1, 0)
    assert out["no_keep_paths"] == [ops[ids[2]]["dst"]]


def test_check_counts_a_keep_of_another_size_as_missing(env):
    bid, ids = three(env)
    op = env.ops(bid)[0]
    keep = env.conn.execute("SELECT rel_path FROM files WHERE id=?", (op["keep_file_id"],)).fetchone()[0]
    (env.root("person") / keep).write_bytes(b"changed and longer")
    out = check_batch(env.conn, env.settings, bid)
    assert out["no_keep"] == 1 and out["ok"] == 2


def test_check_does_not_call_files_gone_when_the_share_does_not_answer(env, monkeypatch):
    """The NAS not answering is not "deleted already": those files are counted apart, to check again later."""
    import pmm.move.retreated as rt

    bid, _ = three(env)
    real = rt.os.stat

    def offline(path, *a, **kw):
        if str(path).startswith(str(env.root("person"))):
            raise FileNotFoundError(2, "The network path was not found")
        return real(path, *a, **kw)

    monkeypatch.setattr(rt.os, "stat", offline)
    monkeypatch.setattr(rt.os.path, "isdir", lambda p: False)
    out = check_batch(env.conn, env.settings, bid)
    assert (out["ok"], out["gone"], out["no_keep"], out["unreachable"]) == (0, 0, 0, 3)


def test_check_counts_a_kept_copy_it_cannot_reach_apart(env, monkeypatch):
    import pmm.move.retreated as rt

    bid, ids = three(env)
    op = env.ops(bid)[0]
    keep = env.conn.execute("SELECT rel_path FROM files WHERE id=?", (op["keep_file_id"],)).fetchone()[0]
    keep_path = str(env.root("person") / keep)
    real = rt.os.stat

    def flaky(path, *a, **kw):
        if os.path.normcase(os.path.normpath(str(path))) == os.path.normcase(os.path.normpath(keep_path)):
            raise PermissionError(13, "denied")
        return real(path, *a, **kw)

    monkeypatch.setattr(rt.os, "stat", flaky)
    out = check_batch(env.conn, env.settings, bid)
    assert (out["ok"], out["no_keep"], out["unreachable"]) == (2, 0, 1)


def test_a_deleted_retreat_folder_still_counts_as_gone(env):
    import shutil

    bid, _ = three(env)
    shutil.rmtree(env.root("person") / "_重複退避")  # the owner deleted the whole folder: the root still answers
    out = check_batch(env.conn, env.settings, bid)
    assert (out["gone"], out["unreachable"]) == (3, 0)


def test_check_refuses_other_batches(env):
    assert check_batch(env.conn, env.settings, 999) is None


def client(env, make_web_client):
    from tests.test_move import FakeSnapshot

    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", FakeSnapshot())


def test_page_check_and_open(env, make_web_client, monkeypatch):
    import pmm.move.retreated as rt

    bid, _ = three(env)
    web = client(env, make_web_client)
    body = web.get("/moves/retreated").text
    assert "退避したもの" in body and f'data-batch="{bid}"' in body and "_重複退避" in body
    assert 'href="/moves/retreated"' in web.get("/moves").text
    r = web.post(f"/moves/retreated/{bid}/check")
    assert r.status_code == 200 and r.json()["ok"] == 3
    opened = []
    monkeypatch.setattr(rt, "open_folder", lambda p: opened.append(p))
    assert web.post(f"/moves/retreated/{bid}/open").status_code == 200
    assert opened == [str(env.root("person") / "_重複退避")]
    assert web.post("/moves/retreated/999/check").status_code == 404
    assert web.post("/moves/retreated/999/open").status_code == 404


def test_page_without_retreats(env, make_web_client):
    assert "退避したものはありません" in client(env, make_web_client).get("/moves/retreated").text


def test_a_file_named_like_the_retreat_folder_is_never_taken_for_it(env, make_web_client, monkeypatch):
    """The retreat folder is a folder above the file: a file that happens to be called 「_重複退避」 is not it, so
    「開く」 never hands that file to Explorer (which would launch it)."""
    import pmm.move.retreated as rt

    fid = env.add("person", os.path.join("a", "_重複退避"), b"q" * 10)
    bid = plan_retreat(env.conn, env.settings, [env.group([fid])], "dup_retreat")
    env.run(bid)
    folder = str(env.root("person") / "_重複退避")
    assert retreated_batches(env.conn, env.settings)[0]["folders"] == [folder]
    opened = []
    monkeypatch.setattr(rt, "open_folder", lambda p: opened.append(p))
    assert client(env, make_web_client).post(f"/moves/retreated/{bid}/open").status_code == 200
    assert opened == [folder]


def test_open_folder_refuses_a_file(tmp_path):
    from pmm.move.retreated import open_folder

    f = tmp_path / "x.bat"
    f.write_text("echo")
    with pytest.raises(OSError):
        open_folder(str(f))


def test_a_file_the_undo_could_not_bring_back_stays_listed_and_is_never_ok(env):
    """An undo that skipped a file (here: changed since it was retreated) leaves it in the retreat folder: the list
    still shows it, and the check puts it apart (the owner wanted it back), never with the ones to delete."""
    bid, ids = three(env)
    ops = {o["file_id"]: o for o in env.ops(bid)}
    with open(ops[ids[0]]["dst"], "wb") as f:
        f.write(b"edited in the retreat folder")
    undo_batch(env.conn, env.settings, bid)
    assert {o["file_id"]: o["state"] for o in env.ops(bid)} == {ids[0]: "undo_skipped", ids[1]: "undone",
                                                                 ids[2]: "undone"}
    rows = retreated_batches(env.conn, env.settings)
    assert [(r["id"], r["files"], r["not_back"]) for r in rows] == [(bid, 1, 1)]
    assert rows[0]["folders"] == [str(env.root("person") / "_重複退避")]
    out = check_batch(env.conn, env.settings, bid)
    assert (out["ok"], out["no_keep"], out["not_back"], out["gone"]) == (0, 0, 1, 0)
    assert out["not_back_paths"] == [ops[ids[0]]["dst"]]
    os.remove(ops[ids[0]]["dst"])  # the owner looked and deleted it
    out = check_batch(env.conn, env.settings, bid)
    assert (out["not_back"], out["gone"]) == (0, 1)


def test_a_file_the_undo_found_missing_is_not_listed(env):
    bid, ids = three(env)
    os.remove(env.ops(bid)[0]["dst"])  # deleted before the undo: dst_missing, nothing left in the retreat folder
    undo_batch(env.conn, env.settings, bid)
    assert sorted(o["reason"] or "" for o in env.ops(bid) if o["state"] == "undo_skipped") == ["dst_missing"]
    assert retreated_batches(env.conn, env.settings) == []


def test_page_says_how_many_the_undo_could_not_bring_back(env, make_web_client):
    bid, ids = three(env)
    with open(env.ops(bid)[0]["dst"], "wb") as f:
        f.write(b"edited in the retreat folder")
    undo_batch(env.conn, env.settings, bid)
    web = client(env, make_web_client)
    assert "うち取り消しで戻せなかった 1 件" in web.get("/moves/retreated").text
    assert web.post(f"/moves/retreated/{bid}/check").json()["not_back"] == 1
