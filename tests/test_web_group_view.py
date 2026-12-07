from __future__ import annotations

from pmm.web.group_view import load_group
from tests.test_web_dups import env, mk_group  # noqa: F401  (fixture)


def _two(env):
    a = env.add("person", "a/one.jpg", b"1")
    b = env.add("person", "b/two.jpg", b"2")
    return a, b


def test_load_group_has_members_compare_reason_and_lane(env):
    a, b = _two(env)
    gid = mk_group(env, "exact", [a, b], {a: "keep", b: "retreat"})
    g = load_group(env.conn, env.settings, gid)
    assert g["id"] == gid and g["kind"] == "exact" and g["status"] == "open"
    assert g["lane"] == "sure" and g["suggested_keep"] == a
    assert [m["file_id"] for m in g["members"]] == [a, b]
    assert g["cmp"]["summary"] and g["oversize"] is False


def test_load_group_without_suggestion(env):
    a, b = _two(env)
    gid = mk_group(env, "partial", [a, b])
    g = load_group(env.conn, env.settings, gid)
    assert g["lane"] == "attention" and g["suggested_keep"] is None


def test_load_group_missing_returns_none(env):
    assert load_group(env.conn, env.settings, 9999) is None


def test_load_group_survives_broken_detail_json(env):
    a, b = _two(env)
    gid = mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    env.conn.execute("UPDATE dup_members SET detail='{' WHERE group_id=?", (gid,))
    env.conn.commit()
    g = load_group(env.conn, env.settings, gid)
    assert all(m["detail"] == {} for m in g["members"])
