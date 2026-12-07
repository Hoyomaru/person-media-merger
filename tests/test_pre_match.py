"""Stage 3: pmm pre lists the people each Pre person may be (spec 2026-11-21-lumps-design 5.5)."""
from __future__ import annotations

import numpy as np
import pytest

from pmm.people.pre import build_pre
from pmm.people.pre_match import match_pre
from pmm.people.pre_people import record_match
from pmm.people.score import Unit
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def build(env):
    return build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)


def answer_group(env, files):
    """One Pre person: files[1:] answered "same" to files[0], and the anchor's own answer too."""
    for f in files:
        env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at)"
                         " VALUES (?,?,?,?)", (f, files[0], "same", NOW))
    env.conn.commit()


def decided_dup(env, keep: int, retreat: int) -> None:
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'decided')").lastrowid
    env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'keep')", (gid, keep))
    env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'retreat')", (gid, retreat))
    env.conn.commit()


def test_pre_person_gets_the_most_alike_person_first(env):
    env.folder("person", "P", [1] * 4); env.folder("person", "Q", [2] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a)
    st = build(env)
    first = env.conn.execute("SELECT person_dir FROM pre_match_candidates WHERE rank=0").fetchone()[0]
    assert first == "P"
    assert st["match_heads"] == 1 and st["match_dup"] == 0


def test_answered_and_rejected_are_not_offered(env):
    env.folder("person", "P", [1] * 4); env.folder("person", "Q", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a)
    record_match(env.conn, a[0], "different", ("person", "P"), NOW)
    build(env)
    assert "P" not in {r[0] for r in env.conn.execute("SELECT person_dir FROM pre_match_candidates")}
    record_match(env.conn, a[0], "same", ("person", "Q"), NOW)
    build(env)
    assert env.conn.execute("SELECT COUNT(*) FROM pre_match_candidates").fetchone()[0] == 0


def test_dup_person_comes_first_even_if_unlike(env):
    p = env.folder("person", "P", [7] * 4); env.folder("person", "Q", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a)
    decided_dup(env, keep=a[1], retreat=p[0])
    st = build(env)
    assert tuple(env.conn.execute("SELECT person_dir, via_dup FROM pre_match_candidates WHERE rank=0").fetchone()) == ("P", 1)
    assert st["match_dup"] == 1


def test_new_pre_person_is_a_match_target(env):
    a = env.folder("unsorted", "X", [1] * 3); b = env.folder("unsorted", "Y", [1] * 3)
    env.build(); answer_group(env, a); answer_group(env, b)
    record_match(env.conn, a[0], "new", None, NOW)
    build(env)
    assert env.conn.execute("SELECT person_dir FROM pre_match_candidates WHERE rank=0").fetchone()[0] == f"pre:{a[0]}"


def _unit(key, vecs):
    v = np.asarray(vecs, np.float32)
    return Unit(key=key, folders=[key], rep_vecs=v, rep_face_ids=list(range(len(v))), rep_folder=[key] * len(v),
                has_few=False)


def test_match_pre_top_and_dup_not_counted():
    e = np.eye(4, dtype=np.float32)
    units = [_unit(("person", k), [e[i]]) for i, k in enumerate("ABCD")]
    pre = {10: np.array([e[0] * 0.9 + e[1] * 0.1], np.float32)}
    rows = match_pre(pre, units, {}, {10: [("person", "D")]}, 2, 0.35)
    assert [(r[1], r[3], r[7]) for r in rows] == [(0, "D", 1), (1, "A", 0), (2, "B", 0)]
    assert all(r[0] == 10 for r in rows)
    rows = match_pre(pre, units, {10: {("person", "A"), ("person", "D")}}, {10: [("person", "D")]}, 2, 0.35)
    assert [r[3] for r in rows] == ["B", "C"]


def test_faceless_pre_person_still_gets_its_dup_person():
    units = [_unit(("person", "A"), [np.eye(4, dtype=np.float32)[0]])]
    rows = match_pre({10: np.zeros((0, 4), np.float32)}, units, {}, {10: [("person", "A")]}, 3, 0.35)
    assert [(r[3], r[7]) for r in rows] == [("A", 1)]


def test_scores_at_once_are_pair_score():
    from pmm.people.pre_match import _scores
    from pmm.people.score import pair_score

    rng = np.random.default_rng(0)
    norm = lambda v: (v / np.linalg.norm(v, axis=1, keepdims=True)).astype(np.float32)
    units = [_unit(("person", str(i)), norm(rng.normal(size=(n, 16)))) for i, n in enumerate([1, 2, 5, 8, 3])]
    vecs = np.concatenate([u.rep_vecs for u in units])
    sizes = np.array([len(u.rep_vecs) for u in units])
    starts = np.concatenate([[0], np.cumsum(sizes)[:-1]])
    owner = np.repeat(np.arange(len(units)), sizes)
    for n in (1, 2, 4, 8):
        reps = norm(rng.normal(size=(n, 16)))
        got = _scores(reps, vecs, owner, starts, sizes)
        want = [pair_score(reps, u.rep_vecs, 0.35)[0] for u in units]
        assert np.allclose(got, want, atol=1e-6)


@pytest.fixture
def senv(tmp_path):
    from tests.scene_fixtures import make_env

    e = make_env(tmp_path)
    yield e
    e.dino_store.close()
    e.face_store.close()


def scene_build(env):
    return build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW, scene_store=env.dino_store)


def test_a_scene_person_comes_first_with_its_mark(senv):
    from pmm.lumps.assemble import assemble
    from tests.scene_fixtures import add_scene, alike, unit

    env = senv
    p = env.folder("person", "P", [7] * 4); env.folder("person", "Q", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a)
    assemble(env.conn, env.settings)
    base = unit(0)
    add_scene(env, p[0], base)
    add_scene(env, a[1], alike(base, 0.92, 1))
    st = scene_build(env)
    h = a[0]
    rows = env.conn.execute("SELECT rank, person_dir, via_scene, via_dup FROM pre_match_candidates"
                            " WHERE head_file_id=? ORDER BY rank", (h,)).fetchall()
    assert tuple(rows[0][1:]) == ("P", 1, 0) and rows[0][0] == 0
    assert [r[1] for r in rows].count("P") == 1 and all(r[2] == 0 for r in rows[1:])
    assert st["scene_pairs"] >= 1


def test_a_scene_person_the_owner_rejected_is_not_offered(senv):
    from tests.scene_fixtures import add_scene, alike, unit

    env = senv
    p = env.folder("person", "P", [7] * 4)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build(); answer_group(env, a)
    record_match(env.conn, a[0], "different", ("person", "P"), NOW)
    base = unit(0)
    add_scene(env, p[0], base)
    add_scene(env, a[1], alike(base, 0.96, 1))
    scene_build(env)
    assert env.conn.execute("SELECT COUNT(*) FROM pre_match_candidates WHERE person_dir='P'").fetchone()[0] == 0


def test_match_pre_dup_and_scene_flags():
    u = _unit(("person", "P"), [np.eye(4, dtype=np.float32)[0]])
    reps = {1: np.eye(4, dtype=np.float32)[1:2]}
    rows = match_pre(reps, [u], {}, {1: [("person", "P")]}, 3, 0.5, {1: [("person", "P"), ("person", "Z")]})
    assert [(r[3], r[7], r[8]) for r in rows] == [("P", 1, 1), ("Z", 0, 1)]
