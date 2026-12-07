from __future__ import annotations

import json
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.move.planner import plan_retreat
from tests.test_move import Env


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    return e


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def mk_group(env, kind, files, roles=None, status="open", detail_extra=None):
    """detail_extra: {file_id: {extra detail keys}} merged into that member's detail."""
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES (?, ?)", (kind, status)).lastrowid
    for i, fid in enumerate(files):
        role = (roles or {}).get(fid, "undecided")
        extra = (detail_extra or {}).get(fid, {})
        detail = json.dumps({"width": 1920, "height": 1080, "size": 2048 * (i + 1), "duration": 61.0, **extra})
        env.conn.execute(
            "INSERT INTO dup_members(group_id, file_id, role, detail) VALUES (?,?,?,?)", (gid, fid, role, detail)
        )
    env.conn.commit()
    return gid


def roles(env, gid):
    return {r[0]: r[1] for r in env.conn.execute("SELECT file_id, role FROM dup_members WHERE group_id=?", (gid,))}


def status(env, gid):
    return env.conn.execute("SELECT status FROM dup_groups WHERE id=?", (gid,)).fetchone()[0]


def test_decide_updates_roles(env, web):
    a, b, c = (env.add("person", f"{n}.jpg", n.encode()) for n in "abc")
    gid = mk_group(env, "exact", [a, b, c])
    r = web.post(f"/dups/{gid}/decide", {"keep": a, "retreat": [b], "dismiss": False})
    assert r.status_code == 200
    assert roles(env, gid) == {a: "keep", b: "retreat", c: "undecided"}
    assert status(env, gid) == "decided"
    assert r.json()["status"] == "decided"
    assert r.json()["roles"] == {str(a): "keep", str(b): "retreat", str(c): "undecided"}
    r = web.post(f"/dups/{gid}/decide", {"keep": None, "retreat": [], "dismiss": True})
    assert r.status_code == 200
    assert status(env, gid) == "dismissed"
    assert set(roles(env, gid).values()) == {"undecided"}


def test_decide_validation(env, web):
    a, b = env.add("person", "a.jpg", b"a"), env.add("person", "b.jpg", b"b")
    other = env.add("person", "o.jpg", b"o")
    gid = mk_group(env, "exact", [a, b])
    assert web.post(f"/dups/{gid}/decide", {"keep": other, "retreat": [b]}).status_code == 400
    assert web.post(f"/dups/{gid}/decide", {"keep": a, "retreat": [other]}).status_code == 400
    assert web.post(f"/dups/{gid}/decide", {"keep": a, "retreat": [a]}).status_code == 400
    assert web.post("/dups/9999/decide", {"keep": None, "retreat": []}).status_code == 404
    assert status(env, gid) == "open" and set(roles(env, gid).values()) == {"undecided"}


def test_decide_refused_after_planning(env, web):
    a, b = env.add("person", "a.jpg", b"a"), env.add("person", "b.jpg", b"b")
    gid = mk_group(env, "exact", [a, b], {a: "keep", b: "retreat"}, status="decided")
    plan_retreat(env.conn, env.settings, [gid], "dup_retreat")
    r = web.post(f"/dups/{gid}/decide", {"keep": b, "retreat": [a]})
    assert r.status_code == 409
    assert roles(env, gid) == {a: "keep", b: "retreat"}


def test_thumbs(env, web):
    from pmm.analysis.thumbs import thumb_path

    p = thumb_path(env.settings.data_dir, 1234)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"\xff\xd8jpegdata")
    r = web.get("/thumbs/1234")
    assert r.status_code == 200 and r.content == b"\xff\xd8jpegdata"
    assert web.get("/thumbs/99999").status_code == 404


@pytest.mark.parametrize("bad", ["..%2F..%2Fpmm.sqlite", "..%5C..%5Cpmm.sqlite", "-1", "1.5", "%2e%2e"])
def test_thumbs_path_safety(env, web, bad):
    (env.settings.data_dir / "secret.jpg").write_bytes(b"secret")
    r = web.get(f"/thumbs/{bad}")
    assert r.status_code in (404, 422) and b"secret" not in r.content


def test_decide_refused_when_new_retreat_or_keep_already_retreated(env, web):
    a, b, c = (env.add("person", f"{n}.jpg", n.encode()) for n in "abc")
    g1 = mk_group(env, "exact", [a, b], {a: "keep", b: "retreat"}, status="decided")
    plan_retreat(env.conn, env.settings, [g1], "dup_retreat")
    g2 = mk_group(env, "exact", [b, c])  # b is already planned in another group
    assert web.post(f"/dups/{g2}/decide", {"keep": c, "retreat": [b]}).status_code == 409
    assert web.post(f"/dups/{g2}/decide", {"keep": b, "retreat": [c]}).status_code == 409
    assert status(env, g2) == "open" and set(roles(env, g2).values()) == {"undecided"}
    assert web.post(f"/dups/{g2}/decide", {"keep": c, "retreat": []}).status_code == 200


def test_shared_facts_once_and_differences_named(env, web):
    from pmm.web.nav import compare

    a = {"width": 1920, "height": 1080, "size": 2048, "duration": None, "codec": None, "root": "person", "folder": "a"}
    b = dict(a, size=4096, folder="b")
    cmp = compare([a, b])
    assert cmp["same"] == [("解像度", "1920×1080")]
    assert a["diff"] == [("サイズ", "2.0 KB")] and b["diff"] == [("サイズ", "4.0 KB")]
    assert cmp["summary"] == "違うのは サイズ・置き場所 です。"
    assert compare([dict(a), dict(a)])["summary"] == "大きさも置き場所も同じです。"


def test_bulk_accept_confirms_suggestions_oldest_first_up_to_the_limit(env, web):
    gids = []
    for n in range(5):
        a, b = env.add("person", f"k{n}.jpg", f"k{n}".encode()), env.add("person", f"r{n}.jpg", f"r{n}".encode())
        gids.append(mk_group(env, "exact", [a, b], {a: "keep", b: "retreat"}))
    r = web.post("/dups/bulk-accept", {"kind": "exact", "limit": 3})
    assert r.status_code == 200
    assert {k: r.json()[k] for k in ("decided", "skipped", "left")} == {"decided": 3, "skipped": 0, "left": 2}
    assert [status(env, g) for g in gids] == ["decided"] * 3 + ["open"] * 2
    assert set(roles(env, gids[0]).values()) == {"keep", "retreat"}  # the suggestion itself is kept as it was


def test_bulk_accept_skips_groups_without_a_clean_suggestion(env, web):
    f = {n: env.add("person", f"{n}.jpg", n.encode()) for n in "abcdefghij"}
    no_keep = mk_group(env, "exact", [f["a"], f["b"]], {f["a"]: "retreat", f["b"]: "retreat"})
    two_keeps = mk_group(env, "exact", [f["c"], f["d"]], {f["c"]: "keep", f["d"]: "keep"})
    undecided = mk_group(env, "exact", [f["e"], f["f"]], {f["e"]: "keep"})
    done = mk_group(env, "exact", [f["g"], f["h"]], {f["g"]: "keep", f["h"]: "retreat"}, status="decided")
    good = mk_group(env, "exact", [f["i"], f["j"]], {f["i"]: "keep", f["j"]: "retreat"})
    r = web.post("/dups/bulk-accept", {"kind": "exact", "limit": 100})
    assert {k: r.json()[k] for k in ("decided", "skipped", "left")} == {"decided": 1, "skipped": 3, "left": 3}
    assert status(env, good) == "decided"
    assert [status(env, g) for g in (no_keep, two_keeps, undecided)] == ["open"] * 3
    assert status(env, done) == "decided"


def test_bulk_accept_skips_files_already_in_a_move_plan(env, web):
    a, b, c = (env.add("person", f"{n}.jpg", n.encode()) for n in "abc")
    planned = mk_group(env, "exact", [a, b], {a: "keep", b: "retreat"}, status="decided")
    plan_retreat(env.conn, env.settings, [planned], "dup_retreat")
    held = mk_group(env, "exact", [c, b], {c: "keep", b: "retreat"})  # b is already planned to move
    r = web.post("/dups/bulk-accept", {"kind": "exact", "limit": 10})
    assert {k: r.json()[k] for k in ("decided", "skipped", "left")} == {"decided": 0, "skipped": 1, "left": 1}
    assert status(env, held) == "open"


def test_bulk_accept_only_for_exact_groups_and_a_sane_limit(env, web):
    a, b = env.add("person", "a.jpg", b"a"), env.add("person", "b.jpg", b"b")
    gid = mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    for body in ({"kind": "visual", "limit": 10}, {"kind": "video", "limit": 10}, {"kind": "exact", "limit": 0},
                 {"kind": "exact", "limit": -5}):
        assert web.post("/dups/bulk-accept", body).status_code in (400, 422)
    assert status(env, gid) == "open"


def _decided_pair(env, status="decided"):
    a, b = env.add("person", "ra.jpg", b"ra"), env.add("person", "rb.jpg", b"rb")
    roles_now = {a: "retreat", b: "keep"} if status == "decided" else {a: "undecided", b: "undecided"}
    return a, b, mk_group(env, "visual", [a, b], roles_now, status=status)


def test_reopen_restores_roles_and_opens(env, web):
    a, b, gid = _decided_pair(env)
    r = web.post(f"/dups/{gid}/reopen", {"keep": a, "retreat": [b]})
    assert r.status_code == 200 and r.json()["status"] == "open"
    assert status(env, gid) == "open" and roles(env, gid) == {a: "keep", b: "retreat"}


def test_reopen_dismissed_group(env, web):
    a, b, gid = _decided_pair(env, status="dismissed")
    assert web.post(f"/dups/{gid}/reopen", {"keep": a, "retreat": [b]}).status_code == 200
    assert status(env, gid) == "open" and roles(env, gid) == {a: "keep", b: "retreat"}


def test_reopen_without_keep_leaves_others_undecided(env, web):
    a, b, gid = _decided_pair(env)
    assert web.post(f"/dups/{gid}/reopen", {"keep": None, "retreat": []}).status_code == 200
    assert roles(env, gid) == {a: "undecided", b: "undecided"}


def test_reopen_refused_when_a_file_is_in_a_move_plan(env, web):
    a, b, gid = _decided_pair(env)
    plan_retreat(env.conn, env.settings, [gid], "dup_retreat")
    r = web.post(f"/dups/{gid}/reopen", {"keep": a, "retreat": [b]})
    assert r.status_code == 409 and status(env, gid) == "decided"
    assert roles(env, gid) == {a: "retreat", b: "keep"}


def test_reopen_many_reopens_in_order_and_stops_at_the_first_refusal(env, web):
    gids = []
    for n in range(3):
        a, b = env.add("person", f"m{n}a.jpg", f"m{n}a".encode()), env.add("person", f"m{n}b.jpg", f"m{n}b".encode())
        gids.append((a, b, mk_group(env, "visual", [a, b], {a: "retreat", b: "keep"}, status="decided")))
    plan_retreat(env.conn, env.settings, [gids[1][2]], "dup_retreat")  # the second is in a move plan
    body = {"groups": [{"id": g, "keep": a, "retreat": [b]} for a, b, g in gids]}
    r = web.post("/dups/reopen-many", body)
    assert r.status_code == 409
    assert r.json()["reopened"] == 1 and r.json()["failed"]["id"] == gids[1][2]
    assert [status(env, g) for _, _, g in gids] == ["open", "decided", "decided"]  # the third is not tried
    assert roles(env, gids[0][2]) == {gids[0][0]: "keep", gids[0][1]: "retreat"}


def test_reopen_many_all(env, web):
    a, b, gid = _decided_pair(env)
    r = web.post("/dups/reopen-many", {"groups": [{"id": gid, "keep": a, "retreat": [b]}]})
    assert r.status_code == 200 and r.json() == {"reopened": 1, "failed": None}
    assert status(env, gid) == "open"


def test_reopen_validation(env, web):
    a, b, gid = _decided_pair(env)
    other = env.add("person", "other.jpg", b"o")
    assert web.post("/dups/9999/reopen", {"keep": a, "retreat": [b]}).status_code == 404
    assert web.post(f"/dups/{gid}/reopen", {"keep": other, "retreat": [b]}).status_code == 400
    assert web.post(f"/dups/{gid}/reopen", {"keep": a, "retreat": [a, b]}).status_code == 400
    assert status(env, gid) == "decided"


def test_reopen_needs_token(env, web):
    a, b, gid = _decided_pair(env)
    h = {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}
    assert web.client.post(f"/dups/{gid}/reopen", json={"keep": a, "retreat": [b]}, headers=h).status_code == 403
    assert status(env, gid) == "decided"


def test_old_kind_urls_redirect_to_lanes(env, web):
    for kind, lane in (("exact", "sure"), ("visual", "normal"), ("video", "normal"), ("partial", "attention"),
                       ("framegrab", "attention")):
        r = web.get(f"/dups?kind={kind}")
        assert r.status_code == 303 and r.headers["location"] == f"/dups?lane={lane}"
    r = web.get("/dups")
    assert r.status_code == 303 and r.headers["location"] == "/dups?lane=normal"
    assert web.get("/dups?kind=nope").status_code == 400


def test_group_page_shows_paths_sizes_and_the_suggested_keep(env, web):
    a = env.add("person", "a/one.jpg", b"1")
    b = env.add("person", "b/two.jpg", b"2")
    gid = mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    body = web.get(f"/dups?lane=normal&group={gid}").text
    assert "one.jpg" in body and "two.jpg" in body and f"/thumbs/{a}" in body
    assert "1920 × 1080" in body and "2.0 KB" in body and "4.0 KB" in body
    assert f'data-file-id="{a}" data-role="keep"' in body and f'data-file-id="{b}" data-role="retreat"' in body


def test_partial_defaults_undecided(env, web):
    a = env.add("person", "v1.mp4", b"1", kind="video")
    b = env.add("person", "v2.mp4", b"2", kind="video")
    mk_group(env, "partial", [a, b])
    body = web.get("/dups?lane=attention").text
    assert f'data-file-id="{a}" data-role="undecided"' in body and f'data-file-id="{b}" data-role="undecided"' in body
    assert 'data-role="keep"' not in body and 'data-role="retreat"' not in body


def test_bulk_list_only_on_the_certain_lane(env, web):
    a, b = env.add("person", "a.jpg", b"a"), env.add("person", "b.jpg", b"b")
    mk_group(env, "exact", [a, b], {a: "keep", b: "retreat"})
    mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    assert 'class="table bulk-table"' in web.get("/dups?lane=sure").text
    assert "bulk-table" not in web.get("/dups?lane=normal").text



def test_decide_refused_when_a_member_file_is_missing(env, web):
    a, b = env.add("person", "ma.jpg", b"ma"), env.add("person", "mb.jpg", b"mb")
    gid = mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (b,))
    env.conn.commit()
    r = web.post(f"/dups/{gid}/decide", {"keep": a, "retreat": [b]})
    assert r.status_code == 409 and "見つかりません" in r.json()["message"] and status(env, gid) == "open"
    assert web.post(f"/dups/{gid}/decide", {"dismiss": True}).status_code == 200  # "not duplicates" stays possible


def test_decide_keeps_one_copy_of_each_photo_in_a_mixed_group(env, web):
    # A, A' and B, B' in one group: keep A and B, retreat the other copies
    a, a2, b, b2 = (env.add("person", f"{n}.jpg", n.encode()) for n in ("a", "a2", "b", "b2"))
    gid = mk_group(env, "visual", [a, a2, b, b2], {a: "keep", a2: "retreat", b: "retreat", b2: "retreat"})
    r = web.post(f"/dups/{gid}/decide", {"keep": [a, b], "retreat": [a2, b2]})
    assert r.status_code == 200
    assert roles(env, gid) == {a: "keep", a2: "retreat", b: "keep", b2: "retreat"}
    assert status(env, gid) == "decided"
    # undo puts the suggestion back, and a reopen may carry several keeps as well
    assert web.post(f"/dups/{gid}/reopen", {"keep": [a], "retreat": [a2, b, b2]}).status_code == 200
    assert roles(env, gid) == {a: "keep", a2: "retreat", b: "retreat", b2: "retreat"}
    assert web.post(f"/dups/{gid}/reopen", {"keep": [a, b], "retreat": [a2, b2]}).status_code == 200
    assert roles(env, gid) == {a: "keep", a2: "retreat", b: "keep", b2: "retreat"}


def test_decide_with_several_keeps_validation(env, web):
    a, b, c = (env.add("person", f"{n}.jpg", n.encode()) for n in "abc")
    other = env.add("person", "o.jpg", b"o")
    gid = mk_group(env, "visual", [a, b, c])
    assert web.post(f"/dups/{gid}/decide", {"keep": [a, b], "retreat": [b, c]}).status_code == 400  # keep and retreat
    assert web.post(f"/dups/{gid}/decide", {"keep": [a, a], "retreat": [c]}).status_code == 400  # twice
    assert web.post(f"/dups/{gid}/decide", {"keep": [a, other], "retreat": [c]}).status_code == 400  # not a member
    assert web.post(f"/dups/{gid}/decide", {"keep": [], "retreat": [a, b, c]}).status_code == 400  # nothing kept
    assert web.post(f"/dups/{gid}/decide", {"keep": None, "retreat": [a]}).status_code == 400
    assert status(env, gid) == "open" and set(roles(env, gid).values()) == {"undecided"}


def place_groups(env):
    """Two visual groups with a suggestion (normal lane): one in a single folder, one across two folders."""
    a = [env.add("unsorted", rel, f"x {rel}".encode()) for rel in (r"trip\a1.jpg", r"trip\a2.jpg")]
    b = [env.add("unsorted", rel, f"x {rel}".encode()) for rel in (r"trip\b1.jpg", r"home\b2.jpg")]
    same = mk_group(env, "visual", a, {a[0]: "keep", a[1]: "retreat"})
    apart = mk_group(env, "visual", b, {b[0]: "keep", b[1]: "retreat"})
    return same, apart


def test_dups_mark_same_or_other_folder(env, web):  # 2026-12-01
    same, apart = place_groups(env)
    assert "同じフォルダ</span>" in web.get(f"/dups?lane=normal&group={same}").text
    assert "別のフォルダ</span>" in web.get(f"/dups?lane=normal&group={apart}").text
    page = web.get("/dups?lane=normal&view=list").text
    assert "同じフォルダ</span>" in page and "別のフォルダ</span>" in page


def test_dups_filter_by_place_and_remember_it(env, web):  # 2026-12-01
    same, apart = place_groups(env)
    r = web.get("/dups?lane=normal&view=list&place=apart")
    assert f'data-group-id="{apart}"' in r.text and f'data-group-id="{same}"' not in r.text
    assert "同じフォルダ 1" in r.text and "別のフォルダ 1" in r.text and "すべて 2" in r.text
    r = web.get("/dups?lane=normal&view=list")  # the cookie keeps the choice
    assert f'data-group-id="{same}"' not in r.text
    r = web.get("/dups?lane=normal&view=list&place=all")
    assert f'data-group-id="{same}"' in r.text and f'data-group-id="{apart}"' in r.text
    assert web.get("/dups?lane=normal&place=x").status_code == 400


def test_same_folder_list_offers_confirming_the_whole_page(env, web):  # 2026-12-01
    place_groups(env)
    assert 'id="confirm-same"' in web.get("/dups?lane=normal&view=list&place=same").text
    assert 'id="confirm-same"' not in web.get("/dups?lane=normal&view=list&place=apart").text
    assert 'id="confirm-same"' not in web.get("/dups?lane=normal&view=list&place=all").text
