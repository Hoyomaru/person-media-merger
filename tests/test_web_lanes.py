from __future__ import annotations

from pmm.dup.groups import OVERSIZE_GROUP
from pmm.web.lanes import lane_counts, lane_of, open_groups
from tests.test_web_dups import env, mk_group  # noqa: F401  (fixture)


def m(role, **detail):
    return {"role": role, "detail": detail}


def test_exact_with_suggestion_is_sure():
    assert lane_of("exact", [m("keep"), m("retreat")]) == "sure"


def test_plain_visual_and_video_are_normal():
    assert lane_of("visual", [m("keep"), m("retreat")]) == "normal"
    assert lane_of("video", [m("keep"), m("retreat")]) == "normal"


def test_partial_and_framegrab_are_attention():
    assert lane_of("partial", [m("undecided"), m("undecided")]) == "attention"
    assert lane_of("framegrab", [m("keep"), m("retreat")]) == "attention"


def test_enlarged_or_bitrate_outlier_is_attention():
    assert lane_of("visual", [m("keep"), m("retreat", effective_pixels=1920000)]) == "attention"
    assert lane_of("video", [m("keep", bitrate_ratio=4.2), m("retreat")]) == "attention"


def test_oversize_visual_is_attention():
    assert lane_of("visual", [m("keep")] + [m("retreat")] * OVERSIZE_GROUP) == "attention"


def test_no_suggestion_is_attention():
    assert lane_of("visual", [m("undecided"), m("undecided")]) == "attention"
    assert lane_of("exact", [m("retreat"), m("retreat")]) == "attention"


def test_open_groups_and_counts_skip_decided(env):
    a = env.add("person", "a/1.jpg", b"1")
    b = env.add("person", "b/2.jpg", b"2")
    kr = {a: "keep", b: "retreat"}
    g1 = mk_group(env, "exact", [a, b], kr)
    g2 = mk_group(env, "exact", [a, b], kr)
    g3 = mk_group(env, "visual", [a, b], kr)
    g4 = mk_group(env, "partial", [a, b])
    mk_group(env, "exact", [a, b], kr, status="decided")
    assert open_groups(env.conn) == {"sure": [g1, g2], "normal": [g3], "attention": [g4]}
    assert lane_counts(env.conn) == {"sure": 2, "normal": 1, "attention": 1}


def test_broken_detail_json_counts_as_empty(env):
    a = env.add("person", "a/1.jpg", b"1")
    b = env.add("person", "b/2.jpg", b"2")
    g = mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    env.conn.execute("UPDATE dup_members SET detail='{' WHERE group_id=?", (g,))
    env.conn.commit()
    assert open_groups(env.conn)["normal"] == [g]
