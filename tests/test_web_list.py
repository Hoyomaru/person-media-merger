"""The list view: a page of groups, the view switch, and POST /dups/decide-page."""
from __future__ import annotations

from pmm.move.planner import plan_retreat
from tests.test_web_dups import env, mk_group, roles, status, web  # noqa: F401  (fixtures)


def _files(env, n, tag, video=False):
    return [env.add("person", f"{tag}/f{i}.{'mp4' if video else 'jpg'}", f"{tag}{i}".encode() * 32,
                    kind="video" if video else "image") for i in range(n)]


def _suggested(env, n=2, tag="g", kind="visual", status="open"):
    fs = _files(env, n, tag)
    gid = mk_group(env, kind, fs, {fs[0]: "keep", **{f: "retreat" for f in fs[1:]}}, status=status)
    return gid, fs


def _page(web, *items):
    return web.post("/dups/decide-page", {"groups": [{"id": g, "keep": k, "retreat": r} for g, k, r in items]})


# ---------- decide-page ----------

def test_decide_page_writes_what_decide_writes(env, web):
    g1, a = _suggested(env, 3, "a")
    g2, b = _suggested(env, 3, "b")
    assert web.post(f"/dups/{g1}/decide", {"keep": a[1], "retreat": [a[0], a[2]]}).status_code == 200
    r = _page(web, (g2, b[1], [b[0], b[2]]))
    assert r.status_code == 200 and r.json()["failed"] == []
    assert status(env, g1) == status(env, g2) == "decided"
    assert [roles(env, g1)[f] for f in a] == [roles(env, g2)[f] for f in b] == ["retreat", "keep", "retreat"]


def test_decide_page_leaves_unsent_groups_alone(env, web):
    g1, a = _suggested(env, 2, "a")
    g2, b = _suggested(env, 2, "b")
    before = roles(env, g2)
    _page(web, (g1, a[0], [a[1]]))
    assert status(env, g2) == "open" and roles(env, g2) == before


def test_decide_page_returns_roles_before_for_undo(env, web):
    g, f = _suggested(env, 2, "a")
    r = _page(web, (g, f[1], [f[0]])).json()
    assert r["decided"] == [{"id": g, "keep": [f[0]], "retreat": [f[1]]}]
    assert web.post(f"/dups/{g}/reopen", {"keep": f[0], "retreat": [f[1]]}).status_code == 200
    assert status(env, g) == "open" and roles(env, g) == {f[0]: "keep", f[1]: "retreat"}


def test_decide_page_keeps_one_copy_of_each_photo_in_a_mixed_group(env, web):
    g, f = _suggested(env, 4, "a")
    r = _page(web, (g, [f[0], f[2]], [f[1], f[3]])).json()
    assert r["failed"] == [] and r["decided"] == [{"id": g, "keep": [f[0]], "retreat": f[1:]}]
    assert roles(env, g) == {f[0]: "keep", f[1]: "retreat", f[2]: "keep", f[3]: "retreat"}


def test_decide_page_with_several_keeps_needs_every_member_and_no_overlap(env, web):
    g1, a = _suggested(env, 4, "a")
    g2, b = _suggested(env, 4, "b")
    r = _page(web, (g1, [a[0], a[2]], [a[1]]), (g2, [b[0], b[1]], [b[1], b[2], b[3]])).json()
    assert r["decided"] == [] and sorted(x["id"] for x in r["failed"]) == sorted([g1, g2])
    assert status(env, g1) == status(env, g2) == "open"


def test_decide_page_refuses_groups_that_are_not_open(env, web):
    g, f = _suggested(env, 2, "a", status="decided")
    before = roles(env, g)
    r = _page(web, (g, f[1], [f[0]])).json()
    assert r["decided"] == [] and [x["id"] for x in r["failed"]] == [g]
    assert "もう決まっています" in r["failed"][0]["message"]
    assert roles(env, g) == before


def test_decide_page_twice_decides_once(env, web):
    g, f = _suggested(env, 2, "a")
    assert len(_page(web, (g, f[0], [f[1]])).json()["decided"]) == 1
    r = _page(web, (g, f[1], [f[0]])).json()
    assert r["decided"] == [] and [x["id"] for x in r["failed"]] == [g]
    assert roles(env, g) == {f[0]: "keep", f[1]: "retreat"}


def test_decide_page_needs_every_member(env, web):
    g, f = _suggested(env, 3, "a")
    many = _files(env, 22, "m")
    big = mk_group(env, "visual", many)  # oversize, no suggestion
    r = _page(web, (g, f[0], [f[1]]), (big, many[0], [])).json()
    assert r["decided"] == [] and sorted(x["id"] for x in r["failed"]) == sorted([g, big])
    assert all("すべてのファイル" in x["message"] for x in r["failed"])
    assert status(env, g) == status(env, big) == "open"


def test_decide_page_rejects_strays_overlap_missing_and_held(env, web):
    good, gf = _suggested(env, 2, "good")
    stray, sf = _suggested(env, 2, "stray")
    other = _files(env, 1, "other")[0]
    overlap, of = _suggested(env, 2, "overlap")
    gone, mf = _suggested(env, 2, "gone")
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (mf[1],))
    held, hf = _suggested(env, 2, "held", status="decided")
    plan_retreat(env.conn, env.settings, [held], "dup_retreat")
    env.conn.execute("UPDATE dup_groups SET status='open' WHERE id=?", (held,))
    env.conn.commit()
    r = _page(web, (good, gf[0], [gf[1]]), (stray, sf[0], [sf[1], other]), (overlap, of[0], [of[0], of[1]]),
              (gone, mf[0], [mf[1]]), (held, hf[0], [hf[1]])).json()
    assert [x["id"] for x in r["decided"]] == [good]
    assert sorted(x["id"] for x in r["failed"]) == sorted([stray, overlap, gone, held])
    assert status(env, good) == "decided"
    assert {status(env, g) for g in (stray, overlap, gone, held)} == {"open"}


def test_decide_page_size_limits(env, web):
    assert web.post("/dups/decide-page", {"groups": []}).status_code == 400
    items = [{"id": i, "keep": 1, "retreat": [2]} for i in range(101)]
    assert web.post("/dups/decide-page", {"groups": items[:31]}).status_code == 200  # up to the largest page
    assert web.post("/dups/decide-page", {"groups": items}).status_code == 400


def test_decide_still_works_after_sharing(env, web):
    g, f = _suggested(env, 2, "a")
    r = web.post(f"/dups/{g}/decide", {"dismiss": True})
    assert r.status_code == 200 and status(env, g) == "dismissed"


# ---------- views ----------

def test_view_param_sets_a_cookie_per_lane(env, web):
    _suggested(env, 2, "a")
    r = web.get("/dups?lane=normal&view=single")
    assert r.status_code == 200 and "pmm_view_normal=single" in r.headers["set-cookie"]


def test_cookie_chooses_the_view(env, web):
    _suggested(env, 2, "a", kind="exact")
    web.client.cookies.set("pmm_view_sure", "single")
    assert 'class="review' in web.get("/dups?lane=sure").text
    web.client.cookies.set("pmm_view_sure", "nonsense")  # a bad cookie falls back to the default
    assert "bulk-table" in web.get("/dups?lane=sure").text


def test_default_views(env, web):
    _suggested(env, 2, "a", kind="exact")
    _suggested(env, 2, "b")
    assert "bulk-table" in web.get("/dups?lane=sure").text
    assert 'class="review' in web.get("/dups?lane=normal").text


def test_group_always_opens_single(env, web):
    g, _ = _suggested(env, 2, "a", kind="exact")
    web.client.cookies.set("pmm_view_sure", "bulk")
    assert f'data-group-id="{g}"' in web.get(f"/dups?lane=sure&group={g}").text


def test_bulk_view_only_in_the_certain_lane(env, web):
    assert web.get("/dups?lane=normal&view=bulk").status_code == 400
    assert web.get("/dups?lane=sure&view=nope").status_code == 400


def test_certain_lane_offers_three_views(env, web):
    _suggested(env, 2, "a", kind="exact")
    body = web.get("/dups?lane=sure&view=single").text
    assert 'class="review' in body
    for v, label in (("single", "1件ずつ"), ("list", "一覧"), ("bulk", "まとめて")):
        assert f'href="/dups?lane=sure&amp;view={v}"' in body and label in body
    assert 'aria-current="page">1件ずつ' in body


def test_switch_is_on_single_and_bulk(env, web):
    _suggested(env, 2, "a", kind="exact")
    _suggested(env, 2, "b")
    assert "view-switch" in web.get("/dups?lane=sure").text
    normal = web.get("/dups?lane=normal").text
    assert "view-switch" in normal and "まとめて" not in normal.split("view-switch", 1)[1].split("</nav>", 1)[0]


# ---------- pages ----------

from pmm.web.routes_dups import page_ids


def test_page_ids_takes_thirty_oldest_first():
    assert page_ids(list(range(1, 41)), None, None, None) == list(range(1, 31))


def test_page_ids_after_and_wrap_stop_at_lap():
    assert page_ids(list(range(1, 41)), 30, 1, None) == list(range(31, 41))
    assert page_ids([1, 2, 3, 9], 3, 2, None, size=3) == [9, 1]  # wraps, stops before the lap start


def test_page_ids_lap_group_gone():
    assert page_ids([2, 3, 5], 3, 4, None) == []  # 4 was decided; 5 comes after it: the lap is over
    assert page_ids([2, 3, 5], None, 4, 5) == [5, 2, 3]


def test_page_ids_from_a_decided_group():
    assert page_ids([2, 5, 9], None, None, 4) == [5, 9, 2]
    assert page_ids([2, 5, 9], None, None, 10) == [2, 5, 9]
    assert page_ids([], None, None, None) == []


def _list(web, q=""):
    return web.get("/dups?lane=normal&view=list" + q).text


def test_list_page_rows_and_marks(env, web):
    g1, _ = _suggested(env, 2, "a")
    g2, _ = _suggested(env, 3, "b")
    body = _list(web)
    assert body.count('<tbody class="grp') == 2 and body.count('aria-checked="true"') == 2
    assert f'data-group-id="{g1}"' in body and f'data-group-id="{g2}"' in body
    assert body.count('data-state="suggested"') == 2
    assert "2枚のうち1枚を残す" in body and "3枚のうち1枚を残す" in body
    assert 'class="list"' in body and f'data-from="{g1}"' in body and f'data-last="{g2}"' in body


def test_list_rows_without_a_suggestion_are_unchosen(env, web):
    fs = _files(env, 2, "p", video=True)
    mk_group(env, "partial", fs)
    body = web.get("/dups?lane=attention&view=list").text
    assert 'data-state="none"' in body and 'aria-checked="true"' not in body
    assert "残す1本を選んでください" in body


def test_list_rows_with_a_missing_file(env, web):
    g, fs = _suggested(env, 2, "m")
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (fs[1],))
    env.conn.commit()
    body = _list(web)
    assert 'data-state="missing"' in body and "2枚目のファイルが見つかりません" in body
    assert 'aria-disabled="true"' in body and 'aria-checked="true"' not in body


def test_list_video_rows_show_three_cells(env, web):
    fs = _files(env, 2, "v", video=True)
    mk_group(env, "video", fs, {fs[0]: "keep", fs[1]: "retreat"})
    body = _list(web)
    assert body.count('class="cell"') == 6 and "同じ動画が2本" in body and "1:01" in body


def test_list_shows_place_and_name_per_file(env, web):
    fs = [env.add("person", f"folder{i}/name{i}.jpg", bytes([i + 1]) * 40) for i in range(2)]
    mk_group(env, "visual", fs, {fs[0]: "keep", fs[1]: "retreat"})
    body = _list(web)
    assert "folder0" in body and "name0.jpg" in body and "folder1" in body and "name1.jpg" in body


def test_list_is_one_line_per_file_with_values_that_differ_marked(env, web):
    fs = _files(env, 3, "d")
    mk_group(env, "visual", fs, {fs[0]: "keep", fs[1]: "retreat", fs[2]: "retreat"},
             detail_extra={fs[2]: {"width": 1280, "height": 720}})
    body = _list(web)
    assert body.count('<tr class="f ') == 3 and body.count('role="radio"') == 3
    assert body.count('<td class="v diff">') == 6  # resolution and size differ; three lines each
    assert '<tr class="f keep"' in body and body.count('<tr class="f retreat"') == 2


def test_list_folds_long_groups(env, web):
    fs = _files(env, 22, "o")
    mk_group(env, "visual", fs)
    body = web.get("/dups?lane=attention&view=list").text
    assert body.count('<tr class="f ') == 22 and body.count("hidden data-more") == 14 and "ほか 14 枚も表示する" in body


def test_list_paging_and_lap_done(env, web):
    ids = [_suggested(env, 2, f"g{i}")[0] for i in range(35)]
    first = _list(web)
    assert first.count('<tbody class="grp') == 30 and "1〜30 件目" in first
    second = _list(web, f"&after={ids[29]}&lap={ids[0]}")
    assert second.count('<tbody class="grp') == 5 and "31〜35 件目" in second
    done = _list(web, f"&after={ids[34]}&lap={ids[0]}")
    assert "一周しました" in done and '<tbody class="grp' not in done


def test_list_from_starts_at_that_group(env, web):
    ids = [_suggested(env, 2, f"g{i}")[0] for i in range(3)]
    body = _list(web, f"&from={ids[1]}")
    assert f'data-from="{ids[1]}"' in body and body.index(f'data-group-id="{ids[1]}"') < body.index(f'data-group-id="{ids[0]}"')


def test_list_view_in_every_lane(env, web):
    _suggested(env, 2, "e", kind="exact")
    body = web.get("/dups?lane=sure&view=list").text
    assert '<tbody class="grp' in body and 'aria-current="page">一覧' in body


def test_list_row_with_a_keep_but_no_suggestion_is_unchosen(env, web):
    # e.g. a frame grab that may not be a grab: the video is keep, the image undecided
    fs = _files(env, 2, "k", video=True)
    mk_group(env, "partial", fs, {fs[1]: "keep"})
    body = web.get("/dups?lane=attention&view=list").text
    assert 'data-state="none"' in body and 'aria-checked="true"' not in body


def test_list_photos_have_their_shape_before_loading(env, web):
    _suggested(env, 2, "s")
    body = _list(web)
    assert body.count("aspect-ratio: 1920 / 1080") == 2


# ---------- static files carry a version, so a browser never keeps an old stylesheet or script ----------

def test_static_links_carry_a_version(env, web):
    import re
    _suggested(env, 2, "a")
    for url in ("/dups?lane=normal", "/dups?lane=normal&view=list"):
        body = web.get(url).text
        links = re.findall(r'(?:href|src)="(/static/[^"]+)"', body)
        assert links and all(re.search(r"\?v=[0-9a-f]{8,}$", u) for u in links), links


# ---------- page size ----------

def test_page_size_is_chosen_from_the_choices_and_remembered(env, web):
    [_suggested(env, 2, f"s{i}") for i in range(35)]
    r = web.get("/dups?lane=normal&view=list&size=10")
    assert r.status_code == 200 and r.text.count('<tbody class="grp') == 10 and "1〜10 件目" in r.text
    assert "pmm_page_normal=10" in r.headers["set-cookie"]
    again = web.get("/dups?lane=normal&view=list").text
    assert again.count('<tbody class="grp') == 10 and 'aria-current="page">10</a>' in again
    assert web.get("/dups?lane=normal&view=list&size=50").text.count('<tbody class="grp') == 35


def test_page_size_outside_the_choices_is_refused(env, web):
    assert web.get("/dups?lane=normal&view=list&size=7").status_code == 400
    web.client.cookies.set("pmm_page_normal", "999")  # a bad cookie falls back to 30
    [_suggested(env, 2, f"t{i}") for i in range(31)]
    assert web.get("/dups?lane=normal&view=list").text.count('<tbody class="grp') == 30


def test_page_size_switch_lists_every_choice(env, web):
    _suggested(env, 2, "u")
    body = web.get("/dups?lane=normal&view=list").text
    for n in (10, 20, 30, 50, 100):
        assert f'href="/dups?lane=normal&amp;view=list&amp;size={n}"' in body
    assert 'aria-current="page">30</a>' in body
