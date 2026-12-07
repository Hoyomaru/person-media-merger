from __future__ import annotations

from tests.test_web_dups import env, mk_group, web  # noqa: F401  (fixtures)


def _groups(env):
    a = env.add("person", "a/one.jpg", b"1")
    b = env.add("person", "b/two.jpg", b"2")
    kr = {a: "keep", b: "retreat"}
    mk_group(env, "exact", [a, b], kr)
    mk_group(env, "visual", [a, b], kr)
    mk_group(env, "partial", [a, b])


def test_sidebar_shows_lane_counts(env, web):
    _groups(env)
    body = web.get("/").text
    for lane in ("sure", "normal", "attention"):
        assert f'href="/dups?lane={lane}"' in body
    assert 'data-lane-count="sure">1<' in body and 'data-lane-count="normal">1<' in body
    assert 'data-lane-count="attention">1<' in body


def test_no_theme_switch_and_only_local_assets(env, web):
    body = web.get("/").text
    assert "data-theme-set" not in body and "pmm-theme" not in body
    assert "https://" not in body and "http://" not in body


def test_parts_notice_is_served(web):
    r = web.get("/static/PARTS-NOTICE.txt")
    assert r.status_code == 200 and "MIT" in r.text and "shadcn" in r.text


def test_shared_scripts_are_served(web):
    for name in ("parts.js", "keys.js", "app.js", "pmm.css"):
        assert web.get(f"/static/{name}").status_code == 200
