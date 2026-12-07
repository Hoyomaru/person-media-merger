from __future__ import annotations

from tests.test_web_dups import env, mk_group, status, web  # noqa: F401  (fixtures)


def _exact(env, keep_root, tag, retreat_root="unsorted", size=10):
    k = env.add(keep_root, f"k{tag}/IMG_{tag}.jpg", b"k" * size)
    r = env.add(retreat_root, f"r{tag}/IMG_{tag}.jpg", b"r" * size)
    return mk_group(env, "exact", [k, r], {k: "keep", r: "retreat"}), k, r


def test_sure_lane_groups_rows_by_keep_root(env, web):
    _exact(env, "person", 1)
    _exact(env, "person", 2)
    _exact(env, "unsorted", 3, retreat_root="genre")
    body = web.get("/dups?lane=sure").text
    assert 'data-root="person"' in body and 'data-root="unsorted"' in body
    assert body.count('<tr class="row"') == 3 and 'data-section-count="person">2<' in body


def test_summary_counts_match_what_bulk_accept_decides(env, web):
    g1, _, _ = _exact(env, "person", 1)
    g2, _, _ = _exact(env, "person", 2)
    g3, _, _ = _exact(env, "person", 3)
    s = web.get(f"/dups/bulk-summary?exclude={g2}").json()
    r = web.post("/dups/bulk-accept", {"kind": "exact", "limit": 1000, "exclude": [g2]}).json()
    assert s["groups"] == r["decided"] == 2 and s["excluded"] == 1
    assert status(env, g1) == status(env, g3) == "decided" and status(env, g2) == "open"


def test_exclude_roots_skips_a_whole_section(env, web):
    g1, _, _ = _exact(env, "person", 1)
    g2, _, _ = _exact(env, "unsorted", 2, retreat_root="genre")
    assert web.get("/dups/bulk-summary?exclude_roots=unsorted").json()["groups"] == 1
    web.post("/dups/bulk-accept", {"kind": "exact", "limit": 1000, "exclude_roots": ["unsorted"]})
    assert status(env, g1) == "decided" and status(env, g2) == "open"


def test_exclude_ignores_ids_that_are_not_open_exact(env, web):
    g1, _, _ = _exact(env, "person", 1)
    done, _, _ = _exact(env, "person", 2)
    env.conn.execute("UPDATE dup_groups SET status='decided' WHERE id=?", (done,))
    env.conn.commit()
    a = env.add("person", "v/a.jpg", b"va")
    b = env.add("person", "v/b.jpg", b"vb")
    visual = mk_group(env, "visual", [a, b], {a: "keep", b: "retreat"})
    s = web.get(f"/dups/bulk-summary?exclude={done},{visual}").json()
    r = web.post("/dups/bulk-accept", {"kind": "exact", "limit": 1000, "exclude": [done, visual]}).json()
    assert s["groups"] == r["decided"] == 1 and s["excluded"] == 0
    assert status(env, g1) == "decided" and status(env, visual) == "open"


def test_summary_files_and_bytes(env, web):
    _exact(env, "person", 1, size=100)
    _exact(env, "person", 2, size=300)
    s = web.get("/dups/bulk-summary").json()
    assert s == {"groups": 2, "files": 2, "bytes": 400, "excluded": 0}


def test_summary_rejects_a_bad_exclude_list(env, web):
    assert web.get("/dups/bulk-summary?exclude=1,x").status_code == 400


def test_sure_lane_with_a_group_shows_the_single_review(env, web):
    g1, _, _ = _exact(env, "person", 1)
    body = web.get(f"/dups?lane=sure&group={g1}").text
    assert f'data-group-id="{g1}"' in body and 'class="frame ' in body


def test_bulk_accept_returns_the_decided_groups_for_undo(env, web):
    g1, k, r = _exact(env, "person", 1)
    out = web.post("/dups/bulk-accept", {"kind": "exact", "limit": 1000}).json()
    assert out["groups"] == [{"id": g1, "keep": k, "retreat": [r]}]


def test_bulk_never_decides_exact_groups_outside_the_certain_lane(env, web):
    g1, _, _ = _exact(env, "person", 1)
    k = env.add("person", "up/IMG_9.jpg", b"u" * 10)
    r = env.add("unsorted", "up/IMG_9.jpg", b"u" * 10)
    flagged = mk_group(env, "exact", [k, r], {k: "keep", r: "retreat"},
                       detail_extra={k: {"effective_pixels": 100}, r: {"effective_pixels": 100}})
    assert web.get("/dups/bulk-summary").json()["groups"] == 1
    web.post("/dups/bulk-accept", {"kind": "exact", "limit": 1000})
    assert status(env, g1) == "decided" and status(env, flagged) == "open"


def test_bulk_rows_link_to_the_single_review(env, web):
    g1, _, _ = _exact(env, "person", 1)
    assert f'href="/dups?lane=sure&amp;group={g1}"' in web.get("/dups?lane=sure").text
