from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.people.build import build
from pmm.people.decisions import record
from pmm.web.people_lanes import open_proposals, people_counts
from tests.conftest import WEB_BASE, WEB_GET, WEB_TOKEN
from tests.people_fixtures import PeopleEnv

NOW = "2026-11-14T10:00:00"


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def run(env):
    return build(env.conn, env.settings, env.face_store, use_gpu=False, note=lambda s: None, now=lambda: NOW)


def world(env):
    env.folder("person", "A", [1] * 8)
    env.folder("person", "B", [1] * 5 + [None] * 2)
    env.folder("person", "C", [1] * 4)
    env.folder("genre", "M", [1, 2, 3, 4])
    run(env)


def latest_run(env):
    return env.conn.execute("SELECT MAX(id) FROM people_runs").fetchone()[0]


def first(env, lane="pairs", sub="normal"):
    return open_proposals(env.conn, lane, sub)[0]


def test_lane_page_shows_pair_and_counts(env, web):
    world(env)
    r = web.get("/people?lane=pairs")
    assert r.status_code == 200
    assert "フォルダの組" in r.text and "1 件目" in r.text and "一致度" in r.text
    assert people_counts(env.conn)["pairs"]["normal"] == 3
    assert 'data-people-count="pairs">3<' in r.text
    assert "/people/face/" in r.text and "顔なし" in r.text
    assert any("顔なし 2" in web.get(f"/people?lane=pairs&item={i}").text
               for i in open_proposals(env.conn, "pairs", "normal"))  # B's card counts its 2 faceless files


def test_decide_same_hides_pair_and_returns_next(env, web):
    world(env)
    pid = first(env)
    r = web.post("/people/decide", {"proposal_id": pid, "run_id": latest_run(env), "verdict": "same"})
    assert r.status_code == 200
    body = r.json()
    assert body["decision_id"] > 0 and body["next"] in open_proposals(env.conn, "pairs", "normal")
    assert pid not in open_proposals(env.conn, "pairs", "normal")


def test_decide_different_hides_only_that_pair(env, web):
    world(env)
    before = open_proposals(env.conn, "pairs", "normal")
    r = web.post("/people/decide", {"proposal_id": before[0], "run_id": latest_run(env), "verdict": "different"})
    assert r.status_code == 200
    assert open_proposals(env.conn, "pairs", "normal") == before[1:]


def test_stale_proposal_is_409(env, web):
    world(env)
    pid, old = first(env), latest_run(env)
    run(env)
    r = web.post("/people/decide", {"proposal_id": pid, "run_id": old, "verdict": "same"})
    assert r.status_code == 409 and "作り直されました" in r.json()["message"]
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0] == 0


def test_conflict_is_409_with_message(env, web):
    world(env)
    pid = env.conn.execute(
        "SELECT p.id FROM people_proposals p JOIN people_folders a ON a.id=p.a_folder_id"
        " JOIN people_folders b ON b.id=p.b_folder_id WHERE p.lane='pairs' AND a.rel_dir || b.rel_dir IN ('AC','CA')"
    ).fetchone()[0]
    record(env.conn, kind="pair", a=("person", "A"), b=("person", "B"), verdict="same", score=0.7, now=NOW)
    record(env.conn, kind="pair", a=("person", "B"), b=("person", "C"), verdict="different", score=0.7, now=NOW)
    r = web.post("/people/decide", {"proposal_id": pid, "run_id": latest_run(env), "verdict": "same"})
    assert r.status_code == 409 and "別の人" in r.json()["message"]
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0] == 2


def test_wrong_verdict_for_lane_is_400(env, web):
    world(env)
    r = web.post("/people/decide", {"proposal_id": first(env), "run_id": latest_run(env), "verdict": "member"})
    assert r.status_code == 400


def test_file_and_mix_and_kind_decisions(env, web):
    ids = env.folder("person", "A", [1] * 8 + [3])
    env.folder("person", "Z", [3] * 5)
    env.folder("genre", "M", [1, 2, 3, 4])
    env.folder("person", "K", [1] * 7 + [2, 3, 4])
    run(env)
    rid = latest_run(env)
    mix = env.conn.execute("SELECT id FROM people_proposals WHERE lane='mix' AND file_id=?", (ids[8],)).fetchone()[0]
    assert mix in open_proposals(env.conn, "mix")
    assert web.post("/people/decide", {"proposal_id": mix, "run_id": rid, "verdict": "outsider"}).status_code == 200
    f = open_proposals(env.conn, "files")[0]
    assert web.post("/people/decide", {"proposal_id": f, "run_id": rid, "verdict": "same"}).status_code == 200
    kinds = open_proposals(env.conn, "kinds")
    assert kinds
    r = web.post("/people/decide", {"proposal_id": kinds[0], "run_id": rid, "verdict": "single"})
    assert r.status_code == 200
    got = {row[0]: row[1] for row in env.conn.execute("SELECT kind, verdict FROM people_decisions")}
    assert got == {"mix": "outsider", "file": "same", "kind": "single"}
    fp = env.conn.execute("SELECT file_fp FROM people_decisions WHERE kind='file'").fetchone()[0]
    assert fp and fp.startswith("fp")
    assert ids[8] in [row[0] for row in env.conn.execute("SELECT file_id FROM people_decisions WHERE kind='mix'")]


def test_undo_endpoint(env, web):
    world(env)
    pid = first(env)
    did = web.post("/people/decide", {"proposal_id": pid, "run_id": latest_run(env), "verdict": "same"}).json()["decision_id"]
    assert web.post(f"/people/decisions/{did}/undo").json() == {"undone": True}
    assert pid in open_proposals(env.conn, "pairs", "normal")
    assert web.post(f"/people/decisions/{did}/undo").status_code == 404


def test_people_post_requires_token_and_origin(env, web):
    world(env)
    body = {"proposal_id": first(env), "run_id": latest_run(env), "verdict": "same"}
    c = web.client
    assert c.post("/people/decide", json=body, headers={**WEB_GET, "Origin": WEB_BASE}).status_code == 403
    assert c.post("/people/decide", json=body,
                  headers={**WEB_GET, "Origin": "http://evil.example", "X-PMM-Token": WEB_TOKEN}).status_code == 403
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0] == 0


def test_empty_lane_says_no_proposals(env, web):
    run(env)
    for lane in ("pairs", "files", "mix", "kinds"):
        r = web.get(f"/people?lane={lane}")
        assert r.status_code == 200 and "提案はありません" in r.text


def test_before_first_run_the_page_says_how_to_start(env, web):
    r = web.get("/people?lane=pairs")
    assert r.status_code == 200 and "pmm people" in r.text


def test_home_mentions_people(env, web):
    assert "メニュー（menu.cmd）で" in web.get("/").text  # nothing read yet: a command, by its menu number
    world(env)
    t = web.get("/").text
    assert 'href="/people?lane=pairs"><b>統合</b>' in t and "提案 " in t  # its progress row (spec 2026-11-27-current-flow)


def test_face_crop_without_thumbnail_is_grey_square(env, web):
    fid = env.add_media("person", "x\\a.jpg", faces=[env.vec(1)])
    face = env.conn.execute("SELECT id FROM faces WHERE file_id=?", (fid,)).fetchone()[0]
    r = web.get(f"/people/face/{face}")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert web.get("/people/face/999999").status_code == 404


def test_face_crop_from_image_thumbnail(env, web):
    import cv2
    import numpy as np

    from pmm.analysis.thumbs import write_thumb

    fid = env.add_media("person", "x\\a.jpg", faces=[env.vec(1)])
    env.conn.execute("UPDATE files SET width=1000, height=800 WHERE id=?", (fid,))
    env.conn.commit()
    img = np.full((205, 256, 3), 40, np.uint8)
    img[3:30, 3:30] = 250  # the face box (10..110 at 1000 px wide) lands at about 2..28 in a 256 px thumbnail
    write_thumb(env.settings.data_dir, fid, cv2.imencode(".jpg", img)[1].tobytes())
    face = env.conn.execute("SELECT id FROM faces WHERE file_id=?", (fid,)).fetchone()[0]
    r = web.get(f"/people/face/{face}")
    crop = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    assert crop.shape[0] == crop.shape[1] and crop[crop.shape[0] // 2, crop.shape[1] // 2].mean() > 200


def test_kind_page_shows_other_people_too(env, web):
    ids = env.folder("person", "K", [1] * 7 + [2, 3, 4])
    run(env)
    t = web.get("/people?lane=kinds").text
    assert f"/thumbs/{ids[0]}\"" in t and any(f"/thumbs/{i}\"" in t for i in ids[7:])


def test_redecide_returns_replaced_and_restore_puts_it_back(env, web):
    world(env)
    pid, rid = first(env), latest_run(env)
    d1 = web.post("/people/decide", {"proposal_id": pid, "run_id": rid, "verdict": "different"}).json()
    assert d1["replaced"] == []
    d2 = web.post("/people/decide", {"proposal_id": pid, "run_id": rid, "verdict": "same"}).json()
    assert d2["decision_id"] == d1["decision_id"] and [r["verdict"] for r in d2["replaced"]] == ["different"]
    assert web.post(f"/people/decisions/{d2['decision_id']}/undo").status_code == 200
    r = web.post("/people/decisions/restore", {"rows": d2["replaced"]})
    assert r.status_code == 200
    assert [row[0] for row in env.conn.execute("SELECT verdict FROM people_decisions")] == ["different"]


def test_restore_rejects_bad_rows(env, web):
    r = web.post("/people/decisions/restore", {"rows": [{"kind": "pair", "a_root": "person", "a_dir": "A",
                                                          "b_root": "person", "b_dir": "B", "verdict": "member",
                                                          "decided_at": NOW}]})
    assert r.status_code == 400


def test_people_page_works_out_open_proposals_once(env, web, monkeypatch):
    import pmm.web.people_lanes as pl
    world(env)
    calls = []
    real = pl._open
    monkeypatch.setattr(pl, "_open", lambda conn, lane: calls.append(lane) or real(conn, lane))
    assert web.get("/people?lane=pairs").status_code == 200
    assert len(calls) == 1
    calls.clear()
    assert web.get("/").status_code == 200 and len(calls) == 1


def test_locked_database_gives_a_friendly_message(env, web, monkeypatch):
    import sqlite3

    import pmm.web.routes_people as rp
    world(env)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(rp, "record", locked)
    r = web.post("/people/decide", {"proposal_id": first(env), "run_id": latest_run(env), "verdict": "same"})
    assert r.status_code == 503 and "計算中" in r.json()["message"]


# --- lumps plan 1-2: approve moving a person-root file to the person it shows ---

def mix_world(env):
    """a[6] in person folder A shows person B: a mix proposal naming B. a[5] is unlike everyone."""
    a = env.folder("person", "A", [1] * 5 + [9, 2])
    env.folder("person", "B", [2] * 6)
    run(env)
    rows = {r[0]: (r[1], r[2]) for r in env.conn.execute(
        "SELECT file_id, id, b_folder_id FROM people_proposals WHERE lane='mix'")}
    return a, rows


def test_move_records_the_files_same_to_the_target(env, web):
    a, rows = mix_world(env)
    pid, target = rows[a[6]]
    assert target is not None
    r = web.post("/people/decide", {"proposal_id": pid, "run_id": latest_run(env), "verdict": "move"})
    assert r.status_code == 200
    row = env.conn.execute("SELECT kind, a_root, a_dir, verdict FROM people_decisions WHERE file_id=?", (a[6],)).fetchone()
    assert tuple(row) == ("file", "person", "B", "same")
    assert pid not in open_proposals(env.conn, "mix")


def test_move_needs_a_target(env, web):
    a, rows = mix_world(env)
    pid, target = rows[a[5]]
    assert target is None
    assert web.post("/people/decide", {"proposal_id": pid, "run_id": latest_run(env), "verdict": "move"}).status_code == 400


def test_rebuild_after_move_keeps_it_closed_and_the_lump_approved(env, web):
    from pmm.lumps.assemble import assemble, lump_of

    a, rows = mix_world(env)
    web.post("/people/decide", {"proposal_id": rows[a[6]][0], "run_id": latest_run(env), "verdict": "move"})
    run(env)
    assemble(env.conn, env.settings)
    again = [r[0] for r in env.conn.execute("SELECT id FROM people_proposals WHERE lane IN ('mix','files') AND file_id=?",
                                            (a[6],))]
    assert not set(again) & set(open_proposals(env.conn, "mix") + open_proposals(env.conn, "files"))
    assert lump_of(env.conn, a[6])["why"] == "approved"


def test_undo_move_reopens_and_the_lump_goes_back(env, web):
    from pmm.lumps.assemble import assemble, lump_of

    a, rows = mix_world(env)
    r = web.post("/people/decide", {"proposal_id": rows[a[6]][0], "run_id": latest_run(env), "verdict": "move"})
    assert web.post(f"/people/decisions/{r.json()['decision_id']}/undo").status_code == 200
    assemble(env.conn, env.settings)
    assert rows[a[6]][0] in open_proposals(env.conn, "mix")
    assert lump_of(env.conn, a[6])["why"] == "folder"


def test_mix_page_with_a_target_shows_three_choices(env, web):
    a, rows = mix_world(env)
    html = web.get(f"/people?lane=mix&item={rows[a[6]][0]}").text
    assert 'data-verdict="move"' in html and 'data-verdict="member"' in html and 'data-verdict="outsider"' in html
    assert "このファイルは、右の人物では？" in html
    plain = web.get(f"/people?lane=mix&item={rows[a[5]][0]}").text
    assert 'data-verdict="move"' not in plain and 'data-verdict="member"' in plain


def test_neither_also_rules_out_the_named_person(env, web):  # final review, Important 1
    a, rows = mix_world(env)
    r = web.post("/people/decide", {"proposal_id": rows[a[6]][0], "run_id": latest_run(env), "verdict": "outsider"})
    assert r.status_code == 200 and len(r.json()["also"]) == 1
    got = {(row[0], row[1]) for row in env.conn.execute(
        "SELECT kind, verdict FROM people_decisions WHERE file_id=?", (a[6],))}
    assert got == {("mix", "outsider"), ("file", "different")}
    run(env)
    again = [row[0] for row in env.conn.execute(
        "SELECT fb.rel_dir FROM people_proposals p JOIN people_folders fb ON fb.id=p.b_folder_id"
        " WHERE p.file_id=? AND p.lane IN ('mix','files')", (a[6],))]
    assert "B" not in again
    for extra in r.json()["also"]:
        assert web.post(f"/people/decisions/{extra['id']}/undo").status_code == 200
    assert web.post(f"/people/decisions/{r.json()['decision_id']}/undo").status_code == 200
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions WHERE file_id=?", (a[6],)).fetchone()[0] == 0
