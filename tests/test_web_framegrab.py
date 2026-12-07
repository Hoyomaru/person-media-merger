from __future__ import annotations

import json
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from tests.test_move import Env


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    return e


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def mk_match(env, not_grab: bool, pts: float = 65.43):
    img = env.add("person", "g.jpg", b"i")
    vid = env.add("person", "v.mp4", b"v", kind="video")
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('framegrab','open')").lastrowid
    detail = {"pts": pts, "ncc": 0.9512, "inliers": 88, "scale": 1.4 if not_grab else 0.6, "not_grab": not_grab,
              "image_width": 1000, "image_height": 500, "video_width": 1920, "video_height": 1080}
    env.conn.execute("INSERT INTO dup_members(group_id,file_id,role,detail) VALUES (?,?,?,?)",
                     (gid, img, "undecided" if not_grab else "retreat", json.dumps(detail)))
    env.conn.execute("INSERT INTO dup_members(group_id,file_id,role,detail) VALUES (?,?,'keep',?)",
                     (gid, vid, json.dumps({})))
    mid = env.conn.execute(
        "INSERT INTO framegrab_matches(image_id,video_id,pts,ncc,inliers,scale,not_grab,frame_thumb,group_id) "
        "VALUES (?,?,?,?,?,?,?,?,?)", (img, vid, pts, 0.9512, 88, 1.4, int(not_grab), "x", gid)).lastrowid
    env.conn.commit()
    return gid, img, vid, mid


def test_framegrab_tab_shows_time_ncc_resolution(env, web):
    gid, img, vid, mid = mk_match(env, False)
    html = web.get("/dups?lane=attention").text
    assert "01:05.4" in html and "0.95" in html and "1000x500" in html and "1920x1080" in html
    assert f"/thumbs/framegrab/{mid}" in html and f"/thumbs/{img}" in html
    assert "切り抜きではない可能性" not in html


def test_framegrab_tab_not_grab_label(env, web):
    gid, img, vid, _ = mk_match(env, True)
    html = web.get("/dups?lane=attention").text
    assert "切り抜きではない可能性" in html
    assert f'data-file-id="{img}" data-role="undecided"' in html


def test_framegrab_decide_uses_existing_endpoint(env, web):
    gid, img, vid, _ = mk_match(env, False)
    assert web.post(f"/dups/{gid}/decide", {"keep": vid, "retreat": [img]}).status_code == 200


def test_thumbs_framegrab_route(env, web):
    d = env.settings.data_dir / "thumbs" / "framegrab"
    d.mkdir(parents=True)
    (d / "7.jpg").write_bytes(b"\xff\xd8frame")
    r = web.get("/thumbs/framegrab/7")
    assert r.status_code == 200 and r.content == b"\xff\xd8frame"
    assert web.get("/thumbs/framegrab/8").status_code == 404
    assert web.get("/thumbs/framegrab/-1").status_code == 404


@pytest.mark.parametrize("bad", ["..%2F..%2Fsecret", "..%5Csecret", "1.5", "%2e%2e", "7.jpg"])
def test_thumbs_framegrab_path_safety(env, web, bad):
    (env.settings.data_dir / "thumbs").mkdir(parents=True, exist_ok=True)
    (env.settings.data_dir / "thumbs" / "secret.jpg").write_bytes(b"TOPSECRETBYTES")
    r = web.get(f"/thumbs/framegrab/{bad}")
    assert r.status_code in (404, 422) and b"TOPSECRETBYTES" not in r.content


def test_framegrab_decide_explains_when_the_matched_video_is_already_retreated(env, web):
    from pmm.move.planner import plan_retreat

    gid, img, vid, _ = mk_match(env, False)
    other = env.add("person", "w.mp4", b"w", kind="video")
    g2 = env.group([vid], keep=[other])
    env.conn.commit()
    batch = plan_retreat(env.conn, env.settings, [g2], "dup_retreat")
    assert env.run(batch).done == 1  # the matched video has been retreated
    r = web.post(f"/dups/{gid}/decide", {"keep": vid, "retreat": [img]})
    assert r.status_code == 409
    assert "照合相手の動画はすでに退避済みです" in r.json()["message"]
