"""Stage 2 final review: the owner's Pre answers are never overridden or lost (spec 2, success condition 4)."""
from __future__ import annotations

import pytest

from pmm.lumps.assemble import assemble, lump_of
from pmm.people.pre import build_pre
from pmm.people.pre_decisions import record_pre
from pmm.people.pre_faceless import folders_to_check
from tests.people_fixtures import person_vec
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def build(env):
    return build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)


def cand(env):
    out = {}
    for cid, anchor, approved in env.conn.execute("SELECT id, anchor_file_id, approved FROM pre_candidates"):
        files = sorted(r[0] for r in env.conn.execute("SELECT file_id FROM pre_candidate_files WHERE candidate_id=?", (cid,)))
        out[anchor] = (approved, files)
    return out


def test_an_unchecked_anchor_is_not_put_in_the_lump(env):  # review, Critical 1
    env.folder("unsorted", "X", [1] * 4)
    build(env)
    (anchor, (_, files)), = cand(env).items()
    others = [f for f in files if f != anchor]
    record_pre(env.conn, others, [anchor], anchor, NOW)  # the owner unchecks the anchor's tile
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, anchor)["why"] != "pre"
    lump = lump_of(env.conn, others[0])
    assert lump["why"] == "pre" and {lump_of(env.conn, f)["id"] for f in others} == {lump["id"]}
    assert lump["file_id"] in others  # the lump's head is one of its own files


def test_an_unchecked_anchor_does_not_count_in_the_faceless_check(env):  # review, Critical 1
    env.folder("unsorted", "X", [1] * 4 + [None])
    build(env)
    (anchor, (_, files)), = cand(env).items()
    others = [f for f in files if f != anchor]
    record_pre(env.conn, others, [anchor], anchor, NOW)
    got = folders_to_check(env.conn, env.settings)
    assert len(got) == 1 and got[0]["anchor"] in others and got[0]["share"] == 0.75


def test_files_rejected_for_an_approved_person_are_asked_on_their_own(env):  # review, Important 2
    p1 = env.folder("unsorted", "X", [1] * 3)
    p2 = env.folder("unsorted", "Y", [2] * 4)
    build(env)
    a1 = next(a for a, (_, fs) in cand(env).items() if set(fs) <= set(p1))
    record_pre(env.conn, p1, [], a1, NOW)  # person 1 approved
    record_pre(env.conn, [p2[0]], [], a1, "2026-11-15T10:00:01")  # one person-2 file once said 'same' to person 1
    build(env)
    assert cand(env) == {a1: (1, sorted(p2[1:]))}
    record_pre(env.conn, [], p2[1:], a1, "2026-11-15T10:00:02")  # not person 1
    build(env)
    assert [fs for _, (_, fs) in cand(env).items()] == [sorted(p2[1:])]


def test_a_rejected_group_is_not_asked_again_when_a_file_joins_it(env):  # review, Important 3
    env.folder("unsorted", "X", [1] * 4)
    build(env)
    (anchor, (_, files)), = cand(env).items()
    record_pre(env.conn, [], files, anchor, NOW)  # X: this group is not one person
    build(env)
    assert cand(env) == {}
    env.add_media("unsorted", "Y\\n.jpg", "image", [person_vec(1, 0.0)])  # right on the centre: nearer the mean
    build(env)
    assert not {f for _, fs in cand(env).values() for f in fs} & set(files)


def test_the_faceless_check_follows_a_file_that_lost_its_face(env):  # review, Important 4
    a = env.folder("unsorted", "X", [1, 1, 1, 1, 1, 1, None])
    env.build()
    record_pre(env.conn, a[:4], [], a[0], NOW)
    assert [g["faceless"] for g in folders_to_check(env.conn, env.settings)] == [1]
    env.conn.execute("DELETE FROM faces WHERE file_id=?", (a[4],))  # analysed again: no face now (not the last face)
    env.conn.commit()
    assert [g["faceless"] for g in folders_to_check(env.conn, env.settings)] == [2]
