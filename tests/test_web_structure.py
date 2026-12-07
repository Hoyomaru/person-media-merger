from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.structure.persons import fix
from pmm.structure.tree import create
from tests.conftest import WEB_BASE, WEB_GET
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    e.world()
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def persons(env):
    return {r[0]: (r[1], r[2]) for r in env.conn.execute("SELECT id, number, category_id FROM persons")}


def test_page_lists_unassigned_candidates(env, web):
    r = web.get("/structure")
    assert r.status_code == 200 and "まだ分類のない人物" in r.text
    assert r.text.count('data-key="') == 4  # A, B, C and E (D is a mix); A and B are not joined yet
    assert "/people/face/" in r.text and 'class="tag-filter"' in r.text


def test_create_rename_delete_category(env, web):
    r = web.post("/structure/categories", {"name": "分類", "parent_id": None})
    cid = r.json()["id"]
    assert web.post("/structure/categories", {"name": "分類", "parent_id": None}).status_code == 400
    bad = web.post("/structure/categories", {"name": "a/b", "parent_id": None})
    assert bad.status_code == 400 and "使えない文字" in bad.json()["message"]
    assert web.post(f"/structure/categories/{cid}/rename", {"name": "新しい名前"}).status_code == 200
    assert "新しい名前" in web.get("/structure").text
    sub = web.post("/structure/categories", {"name": "下", "parent_id": cid}).json()["id"]
    assert web.post(f"/structure/categories/{sub}/move", {"parent_id": None}).status_code == 200
    assert web.post(f"/structure/categories/{sub}/delete").status_code == 200


def test_assign_fixes_and_numbers(env, web):
    cid = create(env.conn, "分類", None)
    r = web.post("/structure/assign", {"keys": [["person", "C"], ["person", "E"]], "person_ids": [], "category_id": cid})
    assert r.status_code == 200
    ids = r.json()["assigned"]
    assert [persons(env)[i] for i in ids] == [(1, cid), (2, cid)]
    page = web.get(f"/structure?cat={cid}").text
    assert "P00001" in page and "P00002" in page


def test_unassign_for_undo(env, web):
    cid = create(env.conn, "分類", None)
    ids = web.post("/structure/assign", {"keys": [["person", "C"]], "person_ids": [], "category_id": cid}).json()["assigned"]
    assert web.post("/structure/unassign", {"items": [{"person_id": ids[0], "category_id": None}]}).status_code == 200
    assert persons(env)[ids[0]] == (1, None)


def test_memo_edit_and_bad_memo(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    assert web.post(f"/structure/person/{pid}/memo", {"memo": "金髪"}).status_code == 200
    assert web.post(f"/structure/person/{pid}/memo", {"memo": "a:b"}).status_code == 400
    page = web.get(f"/structure/person/{pid}")
    assert page.status_code == 200 and "P00001_金髪" in page.text


def test_merge_endpoint(env, web):
    a = fix(env.conn, ("person", "C"), NOW)
    b = fix(env.conn, ("person", "E"), NOW)
    r = web.post("/structure/merge", {"a": b, "b": a})
    assert r.status_code == 200 and r.json()["kept"] == a


def test_main_lane_choose(env, web):
    a = fix(env.conn, ("person", "A"), NOW)
    c = fix(env.conn, ("person", "C"), NOW)
    fid = env.add_media("unsorted", "D\\two.jpg")
    env.conn.execute("INSERT INTO main_pending(file_id, persons, ratios, suggested) VALUES (?, ?, ?, ?)",
                     (fid, f"{a},{c}", f'{{"{a}": 1.0, "{c}": 0.55}}', f"{a},{c}"))
    env.conn.commit()
    page = web.get("/structure/main")
    assert page.status_code == 200 and "主な人物" in page.text and "0.55" in page.text
    assert web.post("/structure/main", {"file_id": fid, "person_ids": [a]}).status_code == 200
    assert env.conn.execute("SELECT persons FROM main_choices WHERE file_id=?", (fid,)).fetchone()[0] == str(a)
    assert env.conn.execute("SELECT COUNT(*) FROM main_pending").fetchone()[0] == 0


def test_refresh_endpoint(env, web):
    fix(env.conn, ("person", "C"), NOW)
    r = web.post("/structure/refresh")
    assert r.status_code == 200 and r.json()["files"] == 6  # C's 5 files and the seed-2 photo of the mix D


def test_post_requires_token(env, web):
    c = web.client
    r = c.post("/structure/categories", json={"name": "x", "parent_id": None}, headers={**WEB_GET, "Origin": WEB_BASE})
    assert r.status_code == 403


def test_single_candidates_not_listed(env, web):
    env.folder("unsorted", "S", [7])
    env.build()
    assert 'data-key="unsorted|S"' not in web.get("/structure").text


# ---------- stage 1c-2: tags on the screens ----------

import json
import re

from tests.conftest import WEB_POST


def tag_run(env):
    env.conn.execute("INSERT INTO tag_runs(created_at, model, vocab_fp) VALUES (?,?,?)", (NOW, "fake", "fp"))
    env.conn.commit()


def put_tag(env, tag_id, name, kind="look", value=0.8, in_name=1, person=None, key=("", "")):
    env.conn.execute("INSERT INTO unit_tags(person_id, root, rel_dir, tag_id, kind, value, in_name, name)"
                     " VALUES (?,?,?,?,?,?,?,?)", (person, key[0], key[1], tag_id, kind, value, in_name, name))
    env.conn.commit()


def three_people(env):
    """C, E and A made numbered people; blonde+outdoor, blonde+glasses, glasses only."""
    c, e, a = (fix(env.conn, ("person", k), NOW) for k in ("C", "E", "A"))
    tag_run(env)
    put_tag(env, "hair_blonde", "金髪", person=c)
    put_tag(env, "place_outdoor", "屋外", "scene", 0.6, 0, person=c)
    put_tag(env, "hair_blonde", "金髪", person=e)
    put_tag(env, "face_glasses", "眼鏡", person=e, value=0.7)
    put_tag(env, "face_glasses", "眼鏡", person=a)
    return c, e, a


def test_rows_show_look_and_scene_tags(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    tag_run(env)
    for i in range(8):
        put_tag(env, f"look_{i}", f"見た目{i}", value=0.9 - i * 0.05, person=pid)
    for i in range(6):
        put_tag(env, f"scene_{i}", f"場面{i}", "scene", 0.65 - i * 0.05, 0, person=pid)
    page = web.get("/structure").text
    assert all(f"見た目{i}" in page for i in range(6)) and "見た目6" not in page and "見た目7" not in page
    assert all(f"場面{i}" in page for i in range(4)) and "場面4" not in page and "場面5" not in page
    assert "6割" in page and "5割" in page  # 0.65 and 0.60 round half up
    assert 'class="tagline"' in page and 'data-tag="look_0"' in page


def test_candidate_rows_show_tags_by_folder(env, web):
    tag_run(env)
    put_tag(env, "own_tag", "独自の見た目", key=("person", "B"))
    page = web.get("/structure").text
    assert page.count('data-tag="own_tag"') == 1 and page.count('class="tagline"') == 1


def test_no_tag_run_shows_notice_and_no_second_line(env, web):
    page = web.get("/structure").text
    assert "タグをまだ計算していません" in page and "pmm tags" in page
    assert 'class="tagline"' not in page
    tag_run(env)  # after a run the notice goes, and a row without tags still has no second line
    page = web.get("/structure").text
    assert "タグをまだ計算していません" not in page and 'class="tagline"' not in page


def test_filter_and_counts(env, web, monkeypatch):
    c, e, a = three_people(env)
    both = web.get("/structure?tags=hair_blonde,face_glasses").text
    assert "該当 1人" in both and f'/structure/person/{e}"' in both
    assert f'/structure/person/{c}"' not in both and f'/structure/person/{a}"' not in both
    one = web.get("/structure?tags=face_glasses").text
    assert "該当 2人" in one
    # the add-tag list counts the people left in the current list; a tag nobody has is dimmed
    assert re.search(r'tags=face_glasses,hair_blonde"[^>]*>金髪 <span class="num">1<', one)
    assert 'class="tag-zero"' in one
    # an unknown tag id is ignored, not an error
    unknown = web.get("/structure?tags=nope,hair_blonde")
    assert unknown.status_code == 200 and "該当 2人" in unknown.text and "nope" not in unknown.text
    # the tags stay in the links of sorting and paging
    monkeypatch.setattr("pmm.web.routes_structure.PAGE", 1)
    page = web.get("/structure?tags=face_glasses").text
    assert 'href="/structure?cat=none&amp;sort=files&amp;start=1&amp;tags=face_glasses"' in page
    assert 'href="/structure?cat=none&amp;sort=number&amp;tags=face_glasses"' in page


def test_hide_and_unhide_for_person_and_candidate(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    tag_run(env)
    put_tag(env, "hair_blonde", "金髪", person=pid)
    put_tag(env, "hair_long", "ロング", key=("person", "B"))
    n = lambda: env.conn.execute("SELECT COUNT(*) FROM unit_tags").fetchone()[0]
    assert web.post("/structure/tags/hide", {"person_id": pid, "key": None, "tag_id": "hair_blonde"}).status_code == 200
    assert [tuple(r) for r in env.conn.execute("SELECT root, rel_dir, tag_id FROM tag_hidden")] == [("person", "C", "hair_blonde")]
    assert n() == 1 and 'data-tag="hair_blonde"' not in web.get("/structure").text
    assert web.post("/structure/tags/unhide", {"person_id": pid, "key": None, "tag_id": "hair_blonde"}).status_code == 200
    assert env.conn.execute("SELECT COUNT(*) FROM tag_hidden").fetchone()[0] == 0
    r = web.post("/structure/tags/hide", {"person_id": None, "key": "person|B", "tag_id": "hair_long"})
    assert r.status_code == 200 and n() == 0
    assert [tuple(r) for r in env.conn.execute("SELECT root, rel_dir, tag_id FROM tag_hidden")] == [("person", "B", "hair_long")]
    assert web.post("/structure/tags/unhide", {"person_id": None, "key": "person|B", "tag_id": "hair_long"}).status_code == 200
    assert env.conn.execute("SELECT COUNT(*) FROM tag_hidden").fetchone()[0] == 0
    # neither a person nor a folder, or both, or a broken key, or no tag
    for body in ({"person_id": None, "key": None, "tag_id": "x"}, {"person_id": pid, "key": "a|b", "tag_id": "x"},
                 {"person_id": None, "key": "nobar", "tag_id": "x"}, {"person_id": pid, "key": None, "tag_id": ""}):
        assert web.post("/structure/tags/hide", body).status_code == 400, body


def test_name_tags_align_and_drop_endpoints(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    tag_run(env)
    put_tag(env, "hair_blonde", "金髪", person=pid, value=0.9)
    put_tag(env, "face_glasses", "眼鏡", person=pid, value=0.8)
    stored = lambda: env.conn.execute("SELECT name_tags FROM persons WHERE id=?", (pid,)).fetchone()[0]
    assert stored() is None
    assert web.post(f"/structure/person/{pid}/name-tags", {"action": "align"}).status_code == 200
    assert [t["id"] for t in json.loads(stored())] == ["hair_blonde", "face_glasses"]
    assert web.post(f"/structure/person/{pid}/name-tags", {"action": "drop", "tag_id": "hair_blonde"}).status_code == 200
    assert [t["id"] for t in json.loads(stored())] == ["face_glasses"]
    assert web.post(f"/structure/person/{pid}/name-tags", {"action": "drop"}).status_code == 400  # which tag?
    assert web.post(f"/structure/person/{pid}/name-tags", {"action": "bogus"}).status_code == 400
    assert web.post("/structure/person/9999/name-tags", {"action": "align"}).status_code == 404
    # on a selection of people
    other = fix(env.conn, ("person", "E"), NOW)
    put_tag(env, "hair_long", "ロング", person=other)
    r = web.post("/structure/name-tags/align", {"person_ids": [pid, other]})
    assert r.status_code == 200 and r.json()["aligned"] == 2
    assert [t["id"] for t in json.loads(stored())] == ["hair_blonde", "face_glasses"]
    # a person without a number (not there, or only a one-file person) is refused with the reason
    r = web.post("/structure/name-tags/align", {"person_ids": [pid, 9999]})
    assert r.status_code == 400 and "番号" in r.json()["message"]
    single = fix(env.conn, ("unsorted", "D"), NOW, single=True)
    r = web.post("/structure/name-tags/align", {"person_ids": [single]})
    assert r.status_code == 400 and "1件だけ" in r.json()["message"]
    assert web.post("/structure/name-tags/align", {"person_ids": []}).status_code == 400


def test_name_tags_align_needs_a_tag_run(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    r = web.post(f"/structure/person/{pid}/name-tags", {"action": "align"})
    assert r.status_code == 400 and "pmm tags" in r.json()["message"]
    assert env.conn.execute("SELECT name_tags FROM persons WHERE id=?", (pid,)).fetchone()[0] is None


def test_person_page_tags_and_name_tags_differ_notice(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    tag_run(env)
    put_tag(env, "hair_blonde", "金髪", person=pid, value=0.9)
    put_tag(env, "place_outdoor", "屋外", "scene", 0.6, 0, person=pid)
    page = web.get(f"/structure/person/{pid}").text
    assert "金髪" in page and "90%" in page and "屋外" in page and "6割" in page
    assert "今のタグとちがいます" not in page  # not decided yet: the name follows the live tags
    env.conn.execute("UPDATE persons SET name_tags=? WHERE id=?",
                     (json.dumps([{"id": "hair_black", "name": "黒髪"}], ensure_ascii=False), pid))
    env.conn.commit()
    page = web.get(f"/structure/person/{pid}").text
    assert "今のタグとちがいます" in page and "P00001_C_黒髪" in page and "今のタグに合わせる" in page
    assert 'data-drop="hair_black"' in page
    web.post(f"/structure/person/{pid}/name-tags", {"action": "align"})
    assert "今のタグとちがいます" not in web.get(f"/structure/person/{pid}").text


def test_person_page_lists_hidden_tags(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    tag_run(env)
    put_tag(env, "hair_blonde", "金髪", person=pid)
    web.post("/structure/tags/hide", {"person_id": pid, "key": None, "tag_id": "hair_blonde"})
    page = web.get(f"/structure/person/{pid}").text
    assert 'data-unhide="hair_blonde"' in page and "消したタグ" in page


def test_write_endpoints_need_token(env, web):
    pid = fix(env.conn, ("person", "C"), NOW)
    for url, body in (("/structure/tags/hide", {"person_id": pid, "key": None, "tag_id": "x"}),
                      ("/structure/tags/unhide", {"person_id": pid, "key": None, "tag_id": "x"}),
                      (f"/structure/person/{pid}/name-tags", {"action": "align"}),
                      ("/structure/name-tags/align", {"person_ids": [pid]})):
        no_token = {k: v for k, v in WEB_POST.items() if k != "X-PMM-Token"}
        no_origin = {k: v for k, v in WEB_POST.items() if k != "Origin"}
        assert web.client.post(url, json=body, headers=no_token).status_code == 403, url
        assert web.client.post(url, json=body, headers=no_origin).status_code == 403, url
    assert env.conn.execute("SELECT COUNT(*) FROM tag_hidden").fetchone()[0] == 0


def test_new_pre_person_is_a_candidate_and_can_be_assigned(env, web):
    from pmm.people.pre_people import record_match
    from pmm.structure.members import refresh
    from tests.test_pre_people import join

    a = env.folder("unsorted", "X", [5, 5])
    env.build()
    join(env, a)
    record_match(env.conn, a[0], "new", None, NOW)
    refresh(env.conn, env.face_store, env.settings)
    r = web.get("/structure")
    assert f'data-key="|pre:{a[0]}"' in r.text and f"Pre の新しい人物 #{a[0]}" in r.text
    cid = create(env.conn, "分類", None)
    ids = web.post("/structure/assign", {"keys": [["", f"pre:{a[0]}"]], "person_ids": [], "category_id": cid}).json()["assigned"]
    page = web.get(f"/structure/person/{ids[0]}")
    assert page.status_code == 200 and f"Pre の新しい人物 #{a[0]}" in page.text


def test_bad_inputs_are_400_or_404_not_500(env, web):
    assert web.get("/structure?cat=abc").status_code == 400
    assert web.get("/structure?cat=99999").status_code == 404
    r = web.post("/structure/assign", {"keys": [], "person_ids": [99999], "category_id": None})
    assert r.status_code == 404
    assert web.post("/lumps/undo", {"unknown": [["person"]]}).status_code == 400


def test_new_structure_links_follow_the_target_dir(env, web, make_web_client):  # spec 2026-11-27-current-flow 4
    home = web.get("/").text
    assert 'href="/structure/main"' in home and "人物不明へ移す・残りの未定" in web.get("/moves").text
    bare = replace(env.settings, people=replace(env.settings.people, target_dir=""))
    other = make_web_client(bare, env.settings.data_dir / "pmm.sqlite")
    assert 'href="/structure/main"' not in other.get("/").text
    assert "人物不明へ移す・残りの未定" not in other.get("/moves").text
