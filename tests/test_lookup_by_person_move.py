"""Spec 2026-11-27-pre-by-person 4.3: one click moves the picked folders of one person, skipping what changed."""
from __future__ import annotations

import os

import pytest

from pmm.lookup.by_person import Pick, group_by_person, move_group
from pmm.lookup.index import LookupIndex
from pmm.move.snapshot import SnapshotRequired
from tests.test_move import Env, FakeSnapshot

P = ("person", "P")
Q = ("person", "Q")


@pytest.fixture
def env(tmp_path) -> Env:
    e = Env(tmp_path)
    yield e
    e.conn.close()


def pre(env: Env, rel: str, person=P, score=0.8) -> int:
    fid = env.add("unsorted", rel, f"photo {rel}".encode())
    env.conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (fid,))
    env.conn.execute("INSERT INTO lookup_files(file_id, rank, person_root, person_dir, score) VALUES (?,0,?,?,?)",
                     (fid, person[0], person[1], score))
    env.conn.commit()
    return fid


def ix(env: Env) -> LookupIndex:
    return LookupIndex.load(env.settings)


def picks(index: LookupIndex, person=P, only=None) -> list[Pick]:
    g = next(g for g in group_by_person(index) if g.person == person)
    return [Pick(r.key, r.tier, r.mark) for r in g.rows if only is None or r.key[1] in only]


def go(env: Env, index, ps, person=P, snap=None):
    return move_group(env.conn, env.settings, index, person, ps, snap or FakeSnapshot())


def batches(env: Env) -> int:
    return env.conn.execute("SELECT count(*) FROM batches").fetchone()[0]


def test_moves_every_picked_folder_in_one_click(env):
    for rel in ("a\\1.jpg", "a\\2.jpg", "b\\3.jpg"):
        pre(env, rel)
    index = ix(env)
    got = go(env, index, picks(index))
    assert got.changed == 0 and len(got.result.batch_ids) == 1 and got.result.moved == 3
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg", "3.jpg"]
    assert not (env.root("unsorted") / "a").exists() and not (env.root("unsorted") / "b").exists()


def test_subfolder_stays(env):  # Review Focus 2
    pre(env, "t\\a.jpg")
    pre(env, "t\\sub\\b.jpg")
    index = ix(env)
    got = go(env, index, picks(index, only={"t"}))
    assert got.result.moved == 1
    assert (env.root("unsorted") / "t" / "sub" / "b.jpg").exists()
    assert got.result.folders_left == [str(env.root("unsorted") / "t")]


def test_folder_already_moved_counts_as_changed(env):  # Review Focus 3
    pre(env, "a\\1.jpg")
    pre(env, "a\\2.jpg")
    index = ix(env)
    ps = picks(index)
    go(env, index, ps)
    n = batches(env)
    again = go(env, ix(env), ps)
    assert again.changed == 1 and again.result is None and batches(env) == n


def test_pick_of_another_person_or_unknown_folder_is_changed(env):  # Review Focus 4
    pre(env, "q\\1.jpg", person=Q)
    pre(env, "q\\2.jpg", person=Q)
    index = ix(env)
    theirs = picks(index, person=Q)
    got = go(env, index, theirs + [Pick(("unsorted", "nowhere"), "確実", "x")])
    assert got.changed == 2 and got.result is None
    assert (env.root("unsorted") / "q" / "1.jpg").exists()


def test_tier_or_files_changed(env):
    pre(env, "a\\1.jpg")
    pre(env, "a\\2.jpg")
    index = ix(env)
    (p,) = picks(index)
    got = go(env, index, [Pick(p.folder, "中", p.mark), Pick(p.folder, p.tier, "0" * 16)])
    assert got.changed == 2 and got.result is None and batches(env) == 0


def test_nothing_picked_moves_nothing(env):  # Review Focus 5
    pre(env, "a\\1.jpg")
    got = go(env, ix(env), [])
    assert got.changed == 0 and got.result is None and batches(env) == 0


def test_old_snapshot_moves_nothing(env):
    pre(env, "a\\1.jpg")
    pre(env, "a\\2.jpg")
    index = ix(env)
    with pytest.raises(SnapshotRequired):
        go(env, index, picks(index), snap=FakeSnapshot(ok=False, message="古い"))
    assert (env.root("unsorted") / "a" / "1.jpg").exists() and batches(env) == 0


def test_faceless_and_other_people_stay_in_pre(env):  # 2026-11-29: the person folder is never tainted
    for rel in ("m\\1.jpg", "m\\2.jpg", "m\\3.jpg"):
        pre(env, rel)
    pre(env, "m\\q.jpg", person=Q)
    env.add("unsorted", "m\\bare.jpg", b"no face")
    index = ix(env)
    got = go(env, index, picks(index))
    assert got.result.moved == 3
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg", "3.jpg"]
    assert sorted(os.listdir(env.root("unsorted") / "m")) == ["bare.jpg", "q.jpg"]


def test_whole_pick_moves_every_file(env):  # 2026-11-29: the owner looked inside and wants it all
    for rel in (r"m\1.jpg", r"m\2.jpg", r"m\3.jpg"):
        pre(env, rel)
    pre(env, r"m\q.jpg", person=Q)
    env.add("unsorted", r"m\bare.jpg", b"no face")
    index = ix(env)
    (p,) = picks(index)
    got = go(env, index, [Pick(p.folder, p.tier, p.mark, whole=True)])
    assert got.result.moved == 5
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg", "3.jpg", "bare.jpg", "q.jpg"]
