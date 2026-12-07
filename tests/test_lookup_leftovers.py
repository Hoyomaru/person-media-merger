"""Spec 2026-12-06-pre-leftovers: what a move to a person left in its Pre folder, offered to where the rest went."""
from __future__ import annotations

import os

import pytest

from pmm.lookup.index import LookupIndex
from pmm.lookup.leftovers import (LeftPick, leftovers, origins, run_leftovers, skip_leftovers, skipped_leftovers,
                                  unskip_leftovers)
from pmm.lookup.move import run_lookup_move, undo_lookup_move
from pmm.move.snapshot import SnapshotRequired
from tests.test_lookup_by_person_move import P, Q, pre
from tests.test_move import Env, FakeSnapshot


@pytest.fixture
def env(tmp_path) -> Env:
    e = Env(tmp_path)
    yield e
    e.conn.close()


def faceless(env: Env, rel: str, analysed: bool = True) -> int:
    fid = env.add("unsorted", rel, f"plain {rel}".encode())
    if analysed:
        env.conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (fid,))
        env.conn.commit()
    return fid


def dest(env: Env, person=P) -> str:
    return str(env.root(person[0]) / person[1])


def move(env: Env, fids: list[int], folder: str, person=P):
    return run_lookup_move(env.conn, env.settings, fids, dest(env, person), [str(env.root("unsorted") / folder)],
                           FakeSnapshot())


def ix(env: Env) -> LookupIndex:
    return LookupIndex.load(env.settings)


def setup_a(env: Env) -> dict[str, int]:
    """Folder a: P's face (moved), a faceless, an unanalysed, a face like nobody, Q's face."""
    ids = {"p": pre(env, "a\\1.jpg"), "none": faceless(env, "a\\2.jpg"), "todo": faceless(env, "a\\3.jpg", False),
           "nobody": pre(env, "a\\4.jpg", score=0.4), "q": pre(env, "a\\5.jpg", person=Q)}
    move(env, [ids["p"]], "a")
    return ids


def test_the_folder_a_move_left_is_offered_to_where_its_files_went(env):  # 受け入れ条件 1, 2, 3
    ids = setup_a(env)
    (row,) = leftovers(env.conn, env.settings, ix(env))
    assert row.key == ("unsorted", "a")
    assert [(d.path, d.n) for d in row.dests] == [(dest(env), 1)]
    assert row.dests[0].name == "P"
    got = {f.fid: (f.word, f.pick) for f in row.files}
    assert got == {ids["none"]: ("顔なし", True), ids["todo"]: ("未解析", True), ids["nobody"]: ("似た人なし", False)}
    assert row.others == ("Q の顔 1",)
    assert row.checked


def test_no_move_no_row_and_nothing_left_no_row(env):  # 受け入れ条件 1
    faceless(env, "b\\1.jpg")  # nothing moved from b
    p = pre(env, "c\\1.jpg")
    q = pre(env, "c\\2.jpg", person=Q)  # only another person's face is left in c
    move(env, [p], "c")
    assert leftovers(env.conn, env.settings, ix(env)) == []
    move(env, [q], "c", person=Q)
    assert leftovers(env.conn, env.settings, ix(env)) == []


def test_undone_moves_are_no_clue(env):
    p = pre(env, "a\\1.jpg")
    faceless(env, "a\\2.jpg")
    got = move(env, [p], "a")
    assert len(leftovers(env.conn, env.settings, ix(env))) == 1
    undo_lookup_move(env.conn, env.settings, got.batch_ids)
    assert origins(env.conn, env.settings) == {}
    assert leftovers(env.conn, env.settings, ix(env)) == []


def test_a_file_moved_on_since_is_no_clue(env):
    p = pre(env, "a\\1.jpg")
    faceless(env, "a\\2.jpg")
    move(env, [p], "a")
    env.conn.execute("UPDATE files SET rel_path='elsewhere\\1.jpg' WHERE id=?", (p,))
    env.conn.commit()
    assert leftovers(env.conn, env.settings, ix(env)) == []


def test_two_places_most_first_and_only_the_files_with_no_person(env):  # 受け入れ条件 2
    a, b, c = pre(env, "m\\1.jpg"), pre(env, "m\\2.jpg"), pre(env, "m\\3.jpg", person=Q)
    faceless(env, "m\\4.jpg")
    move(env, [a, b], "m")
    move(env, [c], "m", person=Q)
    (row,) = leftovers(env.conn, env.settings, ix(env))
    assert [(d.name, d.n) for d in row.dests] == [("P", 2), ("Q", 1)]


def test_only_nobody_left_starts_unchecked(env):  # 受け入れ条件 3
    p = pre(env, "a\\1.jpg")
    pre(env, "a\\2.jpg", score=0.4)
    move(env, [p], "a")
    (row,) = leftovers(env.conn, env.settings, ix(env))
    assert not row.checked


def test_run_moves_the_picked_files_to_the_picked_place(env):  # 受け入れ条件 4
    ids = setup_a(env)
    (row,) = leftovers(env.conn, env.settings, ix(env))
    got = run_leftovers(env.conn, env.settings, ix(env), [LeftPick(row.key, row.mark, dest(env), (ids["none"],))],
                        FakeSnapshot())
    assert got.moved == 1 and got.changed == 0 and len(got.batch_ids) == 1
    assert sorted(os.listdir(env.root("person") / "P")) == ["1.jpg", "2.jpg"]
    assert (env.root("unsorted") / "a" / "3.jpg").exists()
    kind = env.conn.execute("SELECT kind FROM batches WHERE id=?", (got.batch_ids[0],)).fetchone()[0]
    assert kind == "person_move"  # in the move history, undone from there
    undo_lookup_move(env.conn, env.settings, got.batch_ids)
    assert (env.root("unsorted") / "a" / "2.jpg").exists()


def test_one_batch_per_place(env):  # 受け入れ条件 4
    for f in ("a", "b"):
        p = pre(env, f"{f}\\1.jpg")
        faceless(env, f"{f}\\2.jpg")
        move(env, [p], f)
    rows = leftovers(env.conn, env.settings, ix(env))
    picks = [LeftPick(r.key, r.mark, dest(env), tuple(x.fid for x in r.files)) for r in rows]
    got = run_leftovers(env.conn, env.settings, ix(env), picks, FakeSnapshot())
    assert got.moved == 2 and len(got.batch_ids) == 1
    assert not (env.root("unsorted") / "a").exists() and not (env.root("unsorted") / "b").exists()  # emptied: gone
    assert got.removed == 2


def test_changed_folders_and_foreign_places_and_files_are_not_moved(env):  # 受け入れ条件 5
    ids = setup_a(env)
    (row,) = leftovers(env.conn, env.settings, ix(env))
    other = str(env.root("person") / "R")
    picks = [LeftPick(row.key, "0" * 16, dest(env), (ids["none"],)),  # changed since the page
             LeftPick(row.key, row.mark, other, (ids["none"],)),  # not one of its places
             LeftPick(row.key, row.mark, dest(env), (ids["q"],)),  # not a file left with no person
             LeftPick(row.key, row.mark, dest(env), ())]
    got = run_leftovers(env.conn, env.settings, ix(env), picks, FakeSnapshot())
    assert got.changed == 4 and got.moved == 0 and got.batch_ids == []
    assert not os.path.exists(other)
    assert (env.root("unsorted") / "a" / "2.jpg").exists()


def test_stale_snapshot_moves_nothing(env):  # 受け入れ条件 9
    ids = setup_a(env)
    (row,) = leftovers(env.conn, env.settings, ix(env))
    with pytest.raises(SnapshotRequired):
        run_leftovers(env.conn, env.settings, ix(env), [LeftPick(row.key, row.mark, dest(env), (ids["none"],))],
                      FakeSnapshot(ok=False))
    assert (env.root("unsorted") / "a" / "2.jpg").exists()


def test_skip_hides_until_the_files_change_and_unskip_brings_back(env):  # 受け入れ条件 6
    setup_a(env)
    (row,) = leftovers(env.conn, env.settings, ix(env))
    assert skip_leftovers(env.conn, [(row.key, row.mark)]) == 1
    assert leftovers(env.conn, env.settings, ix(env), skipped_leftovers(env.conn)) == []
    (back,) = leftovers(env.conn, env.settings, ix(env))  # without the skips, as the run checks
    assert back.key == row.key
    faceless(env, "a\\6.jpg")  # the folder changed: shown again
    (again,) = leftovers(env.conn, env.settings, ix(env), skipped_leftovers(env.conn))
    assert again.key == row.key and again.mark != row.mark
    unskip_leftovers(env.conn, [row.key])
    assert skipped_leftovers(env.conn) == {}
