from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.fs.winmove import MoveResult, move_no_replace
from tests.test_move import Env, FakeSnapshot


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    return e


def client(env, make_web_client, snap=None, mover=None):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", snap or FakeSnapshot(), mover)


def state(env, batch):
    return env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0]


def test_preview_lists_sidecars(env, make_web_client):
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    img = env.add("person", "a/pic.jpg", b"img")
    nofp = env.add("person", "a/nofp.jpg", b"zz")
    env.conn.execute("UPDATE files SET fp=NULL WHERE id=?", (nofp,))
    env.conn.commit()
    env.group([x, img, nofp])
    web = client(env, make_web_client)
    r = web.get("/moves/preview?kind=dup_retreat")
    assert r.status_code == 200
    body = r.text
    assert "x.mp4" in body and "x.srt" in body and "pic.jpg" in body
    assert "_重複退避" in body
    assert body.count('class="op sidecar"') == 1
    assert "no_fingerprint" in body
    assert 'data-planned="3"' in body and 'data-skipped="1"' in body
    assert 'data-snapshot="ok"' in body
    # preview wrote nothing
    assert env.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
    assert env.conn.execute("SELECT COUNT(*) FROM move_ops").fetchone()[0] == 0
    assert web.get("/moves/preview?kind=bogus").status_code == 400


def test_preview_excludes_groups_already_in_a_batch(env, make_web_client):
    a = env.add("person", "first.jpg", b"a")
    b = env.add("person", "second.jpg", b"b")
    env.plan([a])
    env.group([b])
    body = client(env, make_web_client).get("/moves/preview?kind=dup_retreat").text
    assert "second.jpg" in body and "first.jpg" not in body
    assert 'data-planned="1"' in body


def test_plan_then_execute(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    env.group([a])
    web = client(env, make_web_client)
    assert web.post("/moves/plan", {"kind": "framegrab_retreat"}).status_code == 409  # nothing to plan
    r = web.post("/moves/plan", {"kind": "dup_retreat"})
    assert r.status_code == 200
    bid = r.json()["batch_id"]
    assert f"/moves/{bid}/execute" in web.get(f"/moves/{bid}").text
    assert (env.root("person") / "a.jpg").exists()  # planning moved nothing
    r = web.post(f"/moves/{bid}/execute")
    assert r.status_code == 200
    j = r.json()
    assert j["done"] == 1 and j["skipped"] == [] and j["ambiguous"] == [] and j["errors"] == []
    assert (env.root("person") / "_重複退避" / "a.jpg").exists() and not (env.root("person") / "a.jpg").exists()
    assert state(env, bid) == "done"
    assert f"/moves/{bid}/execute" not in web.get(f"/moves/{bid}").text


def test_execute_hidden_when_snapshot_not_ok(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    bid = env.plan([a])
    web = client(env, make_web_client, FakeSnapshot(False, "古いスナップショット"))
    page = web.get(f"/moves/{bid}").text
    assert f"/moves/{bid}/execute" not in page
    assert "古いスナップショット" in page
    assert 'data-snapshot="missing"' in web.get("/moves/preview?kind=dup_retreat").text
    r = web.post(f"/moves/{bid}/execute")
    assert r.status_code == 409 and "古いスナップショット" in r.json()["message"]
    assert (env.root("person") / "a.jpg").exists() and state(env, bid) == "planned"


def test_unknown_batch_404(env, make_web_client):
    web = client(env, make_web_client)
    assert web.post("/moves/999/execute").status_code == 404
    assert web.get("/moves/999").status_code == 404


def test_history_shows_skip_reasons(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    b = env.add("person", "b.jpg", b"b")
    c = env.add("person", "c.jpg", b"c")
    bid = env.plan([a, b, c])
    (env.root("person") / "b.jpg").write_bytes(b"changed!")  # -> changed

    def mover(src, dst):
        if src.endswith("a.jpg"):
            return MoveResult.CROSS_DEVICE, 17
        return move_no_replace(src, dst)

    env.run(bid, mover)
    amb_batch = env.conn.execute(
        "INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat','2099-01-01T00:00:00','running')"  # the newest batch
    ).lastrowid
    amb_op = env.conn.execute(
        "INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state, reason) VALUES (?,1,?,?,?,'ambiguous','recovered')",
        (amb_batch, c, "S", "D"),
    ).lastrowid
    env.conn.commit()
    body = client(env, make_web_client).get("/moves").text
    assert "cross_device" in body and "changed" in body
    assert "手動で確認が必要" in body
    assert f"pmm resolve-op --op {amb_op} --as done・planned・missing" in body  # how to settle it (2026-12-03)
    assert f"#{bid}" in body and f"#{amb_batch}" in body
    assert body.index(f"#{amb_batch}") < body.index(f"#{bid}")  # newest first


def test_undo_blocked_message_lists_batches(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    b1 = env.plan([a])
    env.run(b1)
    b2 = env.conn.execute(
        "INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat','2026-11-06T00:00:00','done')"
    ).lastrowid
    env.conn.execute(
        "INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?,1,?,'s','d','done')", (b2, a)
    )
    env.conn.commit()
    web = client(env, make_web_client)
    r = web.post(f"/moves/{b1}/undo")
    assert r.status_code == 409
    j = r.json()
    assert j["blockers"] == [b2]
    assert f"先にバッチ {b2} を元に戻してください" in j["message"]
    assert f"先にバッチ {b2} を元に戻してください" in web.get(f"/moves/{b1}").text
    assert web.post("/moves/9999/undo").status_code == 404


def test_undo_happy_path_through_api(env, make_web_client):
    a = env.add("person", "d/a.jpg", b"a")
    bid = env.plan([a])
    env.run(bid)
    retreated = env.root("person") / "_重複退避" / "d" / "a.jpg"
    assert retreated.exists()
    web = client(env, make_web_client)
    r = web.post(f"/moves/{bid}/undo")
    assert r.status_code == 200
    j = r.json()
    assert j["undone"] == 1 and j["skipped"] == [] and j["ambiguous"] == []
    assert any(d.endswith("_重複退避") for d in j["removed_dirs"])
    assert (env.root("person") / "d" / "a.jpg").exists() and not retreated.exists()
    assert state(env, bid) == "undone"
    assert web.post(f"/moves/{bid}/undo").status_code == 400  # already undone


def test_undone_batch_shows_undo_skipped_reason(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    bid = env.plan([a])
    env.run(bid)
    (env.root("person") / "_重複退避" / "a.jpg").unlink()  # user moved it away
    web = client(env, make_web_client)
    web.post(f"/moves/{bid}/undo")
    assert "undo_skipped" in web.get("/moves").text


def test_a_batch_with_files_left_out_still_offers_the_undo(env, make_web_client):
    """Also one an earlier version marked undone although a file could not go back."""
    a = env.add("person", "d/a.jpg", b"a")
    bid = env.plan([a])
    env.run(bid)
    (env.root("person") / "d").rmdir()
    web = client(env, make_web_client)
    j = web.post(f"/moves/{bid}/undo").json()
    assert [s["reason"] for s in j["skipped"]] == ["src_dir_missing"]
    env.conn.execute("UPDATE batches SET state='undone' WHERE id=?", (bid,))
    env.conn.commit()
    assert f'data-url="/moves/{bid}/undo"' in web.get(f"/moves/{bid}").text
    (env.root("person") / "d").mkdir()
    assert web.post(f"/moves/{bid}/undo").json()["undone"] == 1
    assert state(env, bid) == "undone"
    assert f'data-url="/moves/{bid}/undo"' not in web.get(f"/moves/{bid}").text


def test_already_retreated_file_is_not_planned_again(env, make_web_client):
    from pmm.move.planner import plan_retreat, select_groups

    a = env.add("person", "a.jpg", b"a")
    b1 = env.plan([a])
    env.run(b1)  # a is now retreated (op done)
    g2 = env.group([a])
    assert select_groups(env.conn, "dup_retreat") == []
    b2 = plan_retreat(env.conn, env.settings, [g2], "dup_retreat")
    ops = env.ops(b2)
    assert ops == []  # done is done: not listed again as a skip
    assert client(env, make_web_client).post("/moves/plan", {"kind": "dup_retreat"}).status_code == 409


def test_second_plan_on_other_connection_cannot_plan_same_file(env):
    from pmm.db import open_db
    from pmm.move.planner import plan_retreat

    a = env.add("person", "a.jpg", b"a")
    g = env.group([a])
    other = open_db(env.settings.data_dir / "pmm.sqlite")
    b1 = plan_retreat(env.conn, env.settings, [g], "dup_retreat")
    b2 = plan_retreat(other, env.settings, [g], "dup_retreat")
    planned = [o for b in (b1, b2) for o in env.ops(b) if o["state"] == "planned"]
    assert len(planned) == 1 and env.ops(b2)[0]["reason"] == "already_planned"
    other.close()


def test_plan_takes_write_lock_before_reading(env, monkeypatch):
    import pmm.move.planner as planner

    a = env.add("person", "a.jpg", b"a")
    g = env.group([a])
    seen = []
    real = planner.compute_plan

    def spy(conn, *args):
        seen.append(conn.in_transaction)
        return real(conn, *args)

    monkeypatch.setattr(planner, "compute_plan", spy)
    planner.plan_retreat(env.conn, env.settings, [g], "dup_retreat")
    assert seen == [True]


def test_execute_stop_reason_is_recorded_and_shown(env, make_web_client, monkeypatch):
    import os

    import pmm.move.executor as ex

    a = env.add("person", "a.jpg", b"a")
    bid = env.plan([a])
    real = os.stat

    def flaky(path, *args, **kw):
        if str(path).endswith("a.jpg"):
            raise OSError(121, "semaphore timeout")
        return real(path, *args, **kw)

    monkeypatch.setattr(ex.os, "stat", flaky)
    web = client(env, make_web_client)
    j = web.post(f"/moves/{bid}/execute").json()
    assert j["errors"] and j["errors"][0]["reason"] == "error:121"
    monkeypatch.undo()
    op = env.ops(bid)[0]
    assert op["state"] == "planned" and op["reason"] == "error:121"
    assert "error:121" in web.get("/moves").text


class OldSnapshot(FakeSnapshot):
    """A snapshot exists but is older than allowed."""

    def check(self, now=None):
        from pmm.move.snapshot import SnapshotStatus
        self.calls += 1
        return SnapshotStatus(False, "auto-old", None, "スナップショットが古い（24時間より前）")


def test_snapshot_state_classification():
    from pmm.web.routes_moves import snapshot_state
    cases = ({"ok": True, "name": "a"}, {"ok": False, "name": "a"}, {"ok": False, "name": None})
    assert [snapshot_state(x) for x in cases] == ["ok", "old", "missing"]


def test_preview_shows_steps_rule_and_breakdown_that_sums(env, make_web_client):
    a = env.add("person", "d1/a.jpg", b"a")
    b = env.add("person", "d1/b.jpg", b"bb")
    c = env.add("unsorted", "d2/c.jpg", b"ccc")
    env.group([a, b, c])
    web = client(env, make_web_client)
    body = web.get("/moves/preview?kind=dup_retreat").text
    assert 'data-step="1"' in body and "_重複退避" in body
    counts = [int(x) for x in __import__("re").findall(r'data-source-files="(\d+)"', body)]
    planned = int(__import__("re").search(r'data-planned="(\d+)"', body).group(1))
    assert counts and sum(counts) == planned


def test_batch_page_old_snapshot_disables_move(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    bid = env.plan([a])
    page = client(env, make_web_client, OldSnapshot()).get(f"/moves/{bid}").text
    assert 'data-snapshot="old"' in page and f"/moves/{bid}/execute" not in page
    assert 'data-step="2"' in page and "auto-old" in page


def test_running_batch_says_where_it_stopped_and_offers_resume(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    b = env.add("person", "b.jpg", b"b")
    bid = env.plan([a, b])
    first = env.conn.execute("SELECT id FROM move_ops WHERE batch_id=? ORDER BY seq LIMIT 1", (bid,)).fetchone()[0]
    env.conn.execute("UPDATE move_ops SET state='done' WHERE id=?", (first,))
    env.conn.execute("UPDATE batches SET state='running' WHERE id=?", (bid,))
    env.conn.commit()
    page = client(env, make_web_client).get(f"/moves/{bid}").text
    assert "1 / 2 ファイルで止まりました" in page and "続きから移動する" in page
    assert f"/moves/{bid}/execute" in page and 'data-step="3"' in page


def test_one_name_for_a_stopped_batch_on_home_and_history(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    b = env.add("person", "b.jpg", b"b")
    bid = env.plan([a, b])
    env.conn.execute("UPDATE batches SET state='running', created_at='2026-11-11T22:15:00' WHERE id=?", (bid,))
    env.conn.commit()
    web = client(env, make_web_client)
    history = web.get("/moves").text
    assert "途中で停止" in history and "実行中" not in history and "2026-11-11T22:15:00" not in history
    assert "11月11日 22:15" in history and f'href="/moves/{bid}">続ける' in history
    assert "途中で停止" in web.get("/").text


def test_preview_lists_skipped_files_with_reasons_and_snapshot_as_next_step(env, make_web_client):
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    pic = env.add("person", "b/pic.jpg", b"p")
    env.conn.execute("UPDATE files SET fp=NULL WHERE id=?", (pic,))
    env.conn.commit()
    env.group([x, pic])
    body = client(env, make_web_client, FakeSnapshot(False, "なし")).get("/moves/preview?kind=dup_retreat").text
    assert 'class="skipped-list"' in body and "no_fingerprint" in body.split('class="skipped-list"')[1]
    assert 'data-source-files="0"' not in body
    rail = body.split('aria-label="事前確認"')[1]
    assert "次の手順で必要です" in rail and 'class="icon err"' not in rail


# --- the folders moves emptied (spec 2026-11-23-empty-folders-design) ---

def emptied(env):
    """person\\a emptied by a retreat, person\\b emptied but holding a Thumbs.db."""
    a = env.add("person", "a/x.jpg", b"x")
    b = env.add("person", "b/y.jpg", b"y")
    batch = env.plan([a, b])
    env.run(batch)
    (env.root("person") / "b" / "Thumbs.db").write_bytes(b"t")
    return batch


def test_the_emptied_folders_page_lists_both_groups(env, make_web_client):
    emptied(env)
    body = client(env, make_web_client).get("/moves/empty-folders").text
    assert "完全に空" in body and "Thumbs.db などだけが残る" in body
    assert f'data-path="{env.root("person") / "a"}"' in body and 'data-junk="1"' in body
    assert "Thumbs.db" in body
    assert 'href="/moves/empty-folders"' in client(env, make_web_client).get("/moves").text


def test_removing_from_the_page_shows_in_the_history(env, make_web_client):
    emptied(env)
    web = client(env, make_web_client)
    r = web.post("/moves/empty-folders", json={"picks": [{"path": str(env.root("person") / "a"), "junk": False}]})
    assert r.status_code == 200 and r.json()["skipped"] == [] and len(r.json()["removed"]) == 1
    assert not (env.root("person") / "a").exists() and (env.root("person") / "b").exists()
    assert "空のフォルダの片付け: 1 か所" in web.get("/moves").text


def test_a_folder_changed_since_the_page_is_reported(env, make_web_client):
    emptied(env)
    (env.root("person") / "a" / "new.jpg").write_bytes(b"n")
    r = client(env, make_web_client).post(
        "/moves/empty-folders", json={"picks": [{"path": str(env.root("person") / "a"), "junk": False}]})
    assert r.status_code == 200 and r.json()["removed"] == []
    assert [s["reason"] for s in r.json()["skipped"]] == ["not_candidate"]


def test_cleanup_is_refused_while_a_move_runs(env, make_web_client):
    from pmm.move.claim import claim_batch

    emptied(env)
    running = env.conn.execute(
        "INSERT INTO batches(kind, created_at, state) VALUES ('person_move', 'x', 'running')").lastrowid
    env.conn.commit()
    with claim_batch(env.conn, env.settings, running, "execute"):
        r = client(env, make_web_client).post(
            "/moves/empty-folders", json={"picks": [{"path": str(env.root("person") / "a"), "junk": False}]})
    assert r.status_code == 409 and "実行中" in r.json()["message"]
    assert (env.root("person") / "a").exists()


def test_an_error_opened_in_the_browser_is_a_page_of_the_app(env, make_web_client):
    from tests.conftest import WEB_GET

    web = client(env, make_web_client)
    html = {**WEB_GET, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    r = web.client.get("/moves/999999", headers=html)
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert "バッチ 999999" in r.text and 'class="sidebar"' in r.text and 'href="/"' in r.text
    r = web.client.get("/no/such/page", headers=html)
    assert r.status_code == 404 and "このアドレスのページはありません" in r.text
    # the pages' own scripts still get the JSON
    r = web.client.get("/moves/999999", headers={**WEB_GET, "Accept": "application/json"})
    assert r.status_code == 404 and r.json()["message"].startswith("バッチ")


def test_progress_counts_the_ops_by_state(env, make_web_client):
    a = env.add("person", "a.jpg", b"a")
    env.group([a])
    web = client(env, make_web_client)
    bid = web.post("/moves/plan", {"kind": "dup_retreat"}).json()["batch_id"]
    assert web.get(f"/moves/{bid}/progress").json() == {"states": {"planned": 1}}
    web.post(f"/moves/{bid}/execute")
    assert web.get(f"/moves/{bid}/progress").json() == {"states": {"done": 1}}
    assert web.get("/moves/999/progress").status_code == 404


def test_a_category_number_that_is_not_0_to_9_is_not_a_server_error(env, make_web_client):
    """"²" passes str.isdigit() but int() refuses it: these pages answered 500."""
    web = client(env, make_web_client)
    assert web.get("/moves/preview?kind=person_move&cats=%C2%B2").status_code != 500
    assert web.get("/structure?cat=%C2%B2").status_code == 400
