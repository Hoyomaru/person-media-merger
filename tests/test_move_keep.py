from __future__ import annotations

import os

from tests.test_move import Env, env  # noqa: F401  (env is a fixture)


def _reasons(env: Env, batch: int) -> dict[int, tuple[str, str | None]]:
    return {o["file_id"]: (o["state"], o["reason"]) for o in env.ops(batch)}


def _plan(env: Env, *groups: int) -> int:
    from pmm.move.planner import plan_retreat

    return plan_retreat(env.conn, env.settings, list(groups), "dup_retreat")


def test_group_without_any_keep_member_is_skipped(env: Env):
    a = env.add("person", "a.jpg", b"same")
    b = env.add("person", "b.jpg", b"same")
    batch = _plan(env, env.group([a, b], keep=[]))
    assert _reasons(env, batch) == {a: ("skipped", "keep_unavailable"), b: ("skipped", "keep_unavailable")}
    assert env.run(batch).done == 0


def test_group_whose_keep_is_not_present_or_held_is_skipped(env: Env):
    a = env.add("person", "a.jpg", b"same")
    k_gone = env.add("person", "k1.jpg", b"same")
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (k_gone,))
    env.conn.commit()
    batch = _plan(env, env.group([a], keep=[k_gone]))
    assert _reasons(env, batch) == {a: ("skipped", "keep_unavailable")}

    b = env.add("person", "b.jpg", b"same")
    k_held = env.add("person", "k2.jpg", b"same")
    env.plan([k_held])  # the keep file is itself taken by a planned batch
    batch = _plan(env, env.group([b], keep=[k_held]))
    assert _reasons(env, batch) == {b: ("skipped", "keep_unavailable")}


def test_member_that_is_keep_of_another_decided_group_is_not_retreated(env: Env):
    # exact group {a,b,c}: keep a. visual cluster {a,b,d}: keep d, retreat a,b (roles conflict on a)
    a, b, c, d = (env.add("person", f"{n}.jpg", b"same") for n in "abcd")
    g_exact = env.group([b, c], keep=[a])
    g_visual = env.group([a, b], keep=[d])
    batch = _plan(env, g_exact, g_visual)
    r = _reasons(env, batch)
    assert a not in r  # a is the exact group's keep: left out of the plan, not listed as refused
    # a stays, so the exact group's keep is safe and its copies move
    assert r[c] == ("planned", None) and r[b] == ("planned", None)
    assert env.run(batch).done == 2
    still_home = [n for n in "abcd" if (env.root("person") / f"{n}.jpg").exists()]
    assert still_home == ["a", "d"]  # at least one copy always remains


def test_keep_whose_other_retreat_is_refused_still_counts_as_staying(env: Env):
    # roles conflict on x: g2 would retreat it, but it is g1's keep, so it stays and g1 can go ahead
    x, y, z = (env.add("person", f"{n}.jpg", b"same") for n in "xyz")
    g1 = env.group([y], keep=[x])
    g2 = env.group([x], keep=[z])
    batch = _plan(env, g1, g2)
    r = _reasons(env, batch)
    assert r[y] == ("planned", None)
    assert x not in r
    assert env.run(batch).done == 1 and (env.root("person") / "x.jpg").exists()


def test_group_whose_only_member_is_kept_elsewhere_is_not_offered(env: Env):
    from pmm.move.planner import select_groups, unmoved_retreats
    x, y = (env.add("person", f"{n}.jpg", b"same") for n in "xy")
    g1 = env.group([y], keep=[x])
    env.group([x])  # x would retreat here, but g1 keeps it
    assert select_groups(env.conn, "dup_retreat") == [g1]
    assert unmoved_retreats(env.conn)["groups"] == 1


def test_keep_missing_at_execute_skips_and_moves_nothing(env: Env):
    a = env.add("person", "a.jpg", b"same")
    b = env.add("person", "b.jpg", b"same")
    k = env.add("person", "k.jpg", b"same")
    batch = _plan(env, env.group([a, b], keep=[k]))
    assert {o["keep_file_id"] for o in env.ops(batch)} == {k}
    os.remove(env.root("person") / "k.jpg")  # the keep copy vanishes after planning
    rep = env.run(batch)
    assert rep.done == 0 and sorted(r for _, r in rep.skipped) == ["keep_missing", "keep_missing"]
    assert (env.root("person") / "a.jpg").exists() and (env.root("person") / "b.jpg").exists()


def test_keep_changed_at_execute_counts_as_missing(env: Env):
    a = env.add("person", "a.jpg", b"same")
    k = env.add("person", "k.jpg", b"same")
    batch = _plan(env, env.group([a], keep=[k]))
    (env.root("person") / "k.jpg").write_bytes(b"something else entirely")
    rep = env.run(batch)
    assert rep.done == 0 and rep.skipped and rep.skipped[0][1] == "keep_missing"
    assert (env.root("person") / "a.jpg").exists()


def test_keep_present_at_execute_moves_as_before(env: Env):
    a = env.add("person", "a.jpg", b"same")
    batch = _plan(env, env.group([a]))
    assert env.run(batch).done == 1


def test_retreat_member_that_is_gone_is_left_out(env: Env):
    # a file deleted (or moved away) since the scan has nothing left to move: not listed, group not offered
    from pmm.move.planner import select_groups, unmoved_retreats
    a = env.add("person", "a.jpg", b"x")
    b = env.add("person", "b.jpg", b"x")
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (a,))
    env.conn.commit()
    g = env.group([a])
    assert select_groups(env.conn, "dup_retreat") == []
    assert unmoved_retreats(env.conn)["groups"] == 0
    assert _reasons(env, _plan(env, g)) == {}
    g2 = env.group([a, b])
    assert select_groups(env.conn, "dup_retreat") == [g2]
    assert _reasons(env, _plan(env, g2)) == {b: ("planned", None)}


def test_already_retreated_member_is_not_listed_again(env: Env):
    from pmm.move.planner import compute_plan, select_groups
    a = env.add("person", "a.jpg", b"x")
    b = env.add("person", "b.jpg", b"x")
    assert env.run(env.plan([a])).done == 1  # a moved by an earlier batch; the rescan would mark it gone
    g = env.group([a, b])
    assert select_groups(env.conn, "dup_retreat") == [g]
    assert [(o.file_id, o.state) for o in compute_plan(env.conn, env.settings, [g], "dup_retreat")] == [(b, "planned")]


def _phash(env: Env, file_id: int, value: int) -> None:
    env.conn.execute("INSERT INTO frames(file_id, idx, phash) VALUES (?, 0, ?)", (file_id, value))
    env.conn.commit()


def test_group_with_several_keeps_checks_each_copy_against_its_own_original(env: Env):
    # one group mixing two photos: A (keep) with copy a2, B (keep) with copy b2
    a, a2 = env.add("person", "A.jpg", b"photo-a"), env.add("person", "a2.jpg", b"photo-a2")
    b, b2 = env.add("person", "B.jpg", b"photo-b"), env.add("person", "b2.jpg", b"photo-b2")
    for fid, h in ((a, 0x0F), (a2, 0x0E), (b, 0x7FF0_0000_0000_0000), (b2, 0x7FF0_0000_0000_0001)):
        _phash(env, fid, h)
    batch = _plan(env, env.group([a2, b2], keep=[a, b]))
    keep_of = {o["file_id"]: o["keep_file_id"] for o in env.ops(batch)}
    assert keep_of == {a2: a, b2: b}
    assert env.run(batch).done == 2


def test_group_with_several_keeps_is_skipped_when_one_keep_is_gone(env: Env):
    # B is gone: its copy b2 must not retreat against A, which is a different photo
    a, a2 = env.add("person", "A.jpg", b"photo-a"), env.add("person", "a2.jpg", b"photo-a2")
    b, b2 = env.add("person", "B.jpg", b"photo-b"), env.add("person", "b2.jpg", b"photo-b2")
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (b,))
    env.conn.commit()
    batch = _plan(env, env.group([a2, b2], keep=[a, b]))
    assert _reasons(env, batch) == {a2: ("skipped", "keep_unavailable"), b2: ("skipped", "keep_unavailable")}


def test_new_file_at_a_retreated_path_gets_a_row_of_its_own(env: Env):
    # a moved away by a done batch; later a different file lands at the same path. The scan must not reuse
    # a's row for it: that row is held by the done op, so the new file could never be decided or moved.
    from pmm.move.planner import held_files
    from pmm.scan.scanner import scan_roots
    a = env.add("person", "a.jpg", b"old")
    assert env.run(env.plan([a])).done == 1
    (env.root("person") / "a.jpg").write_bytes(b"a different photo")
    scan_roots(env.conn, env.settings)
    old = env.conn.execute("SELECT rel_path, present FROM files WHERE id=?", (a,)).fetchone()
    assert old["present"] == 0 and old["rel_path"] != "a.jpg"  # kept, out of the way, for the batch's record
    new = env.conn.execute("SELECT id FROM files WHERE root='person' AND rel_path='a.jpg' AND present=1").fetchone()
    assert new is not None and new["id"] != a and new["id"] not in held_files(env.conn)
    scan_roots(env.conn, env.settings)  # a second scan leaves both rows as they are
    assert env.conn.execute("SELECT id FROM files WHERE root='person' AND rel_path='a.jpg'").fetchone()["id"] == new["id"]
