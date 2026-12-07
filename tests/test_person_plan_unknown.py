"""Stage 4: a separate person_move batch takes the unknown-person lumps to the unknown-person place, and the lumps
follow each move and undo (spec 2026-11-21-lumps-design 5.5, ch. 6 stage 4)."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.lumps.assemble import lump_of, set_unknown
from pmm.move.executor import execute_batch
from pmm.move.person_plan import (PlanBlocked, compute_additions_plan, compute_unknown_plan, is_unknown_batch,
                                  plan_person_move)
from pmm.people.pre_people import record_match
from pmm.structure.members import refresh
from pmm.structure.persons import assign_keys, set_memo
from pmm.structure.tree import create
from tests.structure_fixtures import NOW, StructureEnv
from tests.test_move import FakeSnapshot
from tests.test_person_move import realize

LATER = "2026-11-15T11:00:00"


class World:
    """A Pre root (unsorted), a person root (person) with person A in category "A", and the new structure."""

    def __init__(self, env: StructureEnv):
        self.env, self.conn, self.settings = env, env.conn, env.settings
        self.a = env.folder("person", "A", [1] * 3)
        realize(env, self.a)

    def pre_file(self, rel: str, seed: int | None = 9) -> int:
        fid = self.env.add_media("unsorted", rel, faces=[] if seed is None else [self.env.vec(seed)])
        realize(self.env, [fid])
        return fid

    def person_file(self, rel: str) -> int:
        fid = self.env.add_media("person", rel, faces=[self.env.vec(4)])
        realize(self.env, [fid])
        return fid

    def ready(self) -> None:
        self.env.build()
        refresh(self.conn, self.env.face_store, self.settings)

    def answer_unknown(self, fid: int) -> None:
        record_match(self.conn, fid, "unknown", None, NOW)
        refresh(self.conn, self.env.face_store, self.settings)

    def unknown_file(self, fid: int) -> None:
        root, rel, fp = self.conn.execute("SELECT root, rel_path, fp FROM files WHERE id=?", (fid,)).fetchone()
        set_unknown(self.conn, root, rel.rsplit("\\", 1)[0], fid, fp, NOW)
        refresh(self.conn, self.env.face_store, self.settings)

    def target(self, rel: str) -> str:
        return os.path.normpath(os.path.join(str(self.env.target), rel))

    def place_a(self) -> int:
        """Number A, put it in a category and move it into the new structure."""
        cat = create(self.conn, "A", None)
        pid, = assign_keys(self.conn, [("person", "A")], cat, NOW)
        set_memo(self.conn, pid, "佐藤")
        refresh(self.conn, self.env.face_store, self.settings)
        bid = plan_person_move(self.conn, self.settings, [cat])
        assert execute_batch(self.conn, self.settings, bid, FakeSnapshot()).done == 3
        refresh(self.conn, self.env.face_store, self.settings)
        return pid

    def row(self, fid: int) -> tuple[str, str]:
        return tuple(self.conn.execute("SELECT root, rel_path FROM files WHERE id=?", (fid,)).fetchone())


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def world(env):
    return World(env)


def planned(ops):
    return [o for o in ops if o.state == "planned"]


def test_unknown_files_move_under_the_unknown_place_keeping_pre_paths(world):
    a = world.pre_file("dump\\2019\\x.jpg")
    world.pre_file("dump\\2019\\undecided.jpg")  # no answer: it stays
    world.ready()
    world.answer_unknown(a)
    ops = compute_unknown_plan(world.conn, world.settings)
    assert [o.dst for o in planned(ops)] == [world.target("人物不明\\dump\\2019\\x.jpg")]


def test_person_root_file_sent_to_unknown_keeps_its_root_name(world):
    p = world.person_file("鈴木\\y.jpg")
    world.ready()
    world.unknown_file(p)
    assert [o.dst for o in planned(compute_unknown_plan(world.conn, world.settings))] == [
        world.target("人物不明\\person\\鈴木\\y.jpg")]


def test_nothing_to_move_and_no_place_block(world):
    world.ready()
    with pytest.raises(PlanBlocked, match="動かすものがありません"):
        plan_person_move(world.conn, world.settings, None, unknown=True)
    settings = replace(world.settings, people=replace(world.settings.people, unknown_dir=""))
    with pytest.raises(PlanBlocked, match="unknown_dir"):
        compute_unknown_plan(world.conn, settings)


def test_identified_later_moves_out_and_unknown_folder_is_never_a_person_folder(world):  # Review Focus 1
    a = world.pre_file("dump\\x.jpg", seed=1)
    world.ready()
    pid = world.place_a()
    world.answer_unknown(a)
    bid = plan_person_move(world.conn, world.settings, None, unknown=True)
    assert is_unknown_batch(world.conn, world.settings, bid)
    assert execute_batch(world.conn, world.settings, bid, FakeSnapshot()).done == 1
    assert world.row(a) == ("人物", os.path.join("人物不明", "dump", "x.jpg"))
    assert (world.env.target / "人物不明" / "dump" / "x.jpg").is_file()
    unknown_dir = world.target("人物不明")
    assert all(not os.path.normpath(r[0]).startswith(unknown_dir)
               for r in world.conn.execute("SELECT path FROM placed"))
    assert all(not r[0].startswith("人物不明") for r in world.conn.execute("SELECT rel_dir FROM person_folders"))
    refresh(world.conn, world.env.face_store, world.settings)
    assert (lump_of(world.conn, a)["dest"], lump_of(world.conn, a)["why"]) == ("unknown", "pre_person")
    world.env.build()  # 1b never reads the unknown-person place
    assert not world.conn.execute("SELECT 1 FROM people_folders WHERE rel_dir LIKE '人物不明%'").fetchone()
    # the owner finds out later: it is A's
    record_match(world.conn, a, "same", ("person", "A"), LATER)
    refresh(world.conn, world.env.face_store, world.settings)
    assert world.conn.execute("SELECT person_id FROM person_files WHERE file_id=?", (a,)).fetchone()[0] == pid
    ops, _ = compute_additions_plan(world.conn, world.settings)
    assert [(o.file_id, o.dst) for o in planned(ops)] == [(a, world.target("A\\P00001_佐藤\\x.jpg"))]
    assert compute_unknown_plan(world.conn, world.settings) == []


def test_owner_answer_kept_when_left_in_the_unknown_place(world):
    p = world.person_file("鈴木\\y.jpg")
    world.ready()
    world.unknown_file(p)
    bid = plan_person_move(world.conn, world.settings, None, unknown=True)
    assert execute_batch(world.conn, world.settings, bid, FakeSnapshot()).done == 1
    refresh(world.conn, world.env.face_store, world.settings)
    assert lump_of(world.conn, p)["dest"] == "unknown"  # no answer there: it stays where the owner sent it
    assert compute_unknown_plan(world.conn, world.settings) == []


def test_undo_brings_files_back_and_the_answer_stays(env, world, make_web_client):  # Review Focus 2
    a = world.pre_file("dump\\2019\\x.jpg")
    world.ready()
    world.answer_unknown(a)
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", snapshot=FakeSnapshot())
    page = web.get("/moves/preview?kind=person_move&unknown=1")
    assert page.status_code == 200 and "人物不明へ移す" in page.text and "移すファイル 1 件" in page.text
    bid = web.post("/moves/plan", {"kind": "person_move", "unknown": True}).json()["batch_id"]
    first = [tuple(r) for r in env.conn.execute("SELECT file_id, dst FROM move_ops WHERE batch_id=?", (bid,))]
    assert web.post(f"/moves/{bid}/execute", {}).json()["done"] == 1
    assert lump_of(env.conn, a)["root"] == "人物"  # the route worked the lumps out again
    assert "人物不明へ" in web.get("/moves").text and "人物不明へ" in web.get(f"/moves/{bid}").text
    assert web.post(f"/moves/{bid}/undo", {}).json()["undone"] == 1
    assert world.row(a) == ("unsorted", "dump\\2019\\x.jpg")
    lump = lump_of(env.conn, a)
    assert (lump["root"], lump["dest"]) == ("unsorted", "unknown")  # right after undo
    assert env.conn.execute("SELECT verdict FROM pre_person_links WHERE file_id=?", (a,)).fetchone()[0] == "unknown"
    again = plan_person_move(env.conn, env.settings, None, unknown=True)
    assert [tuple(r) for r in env.conn.execute("SELECT file_id, dst FROM move_ops WHERE batch_id=?", (again,))] == first


def test_answer_given_in_the_unknown_place_beats_the_older_unknown_after_undo(world):  # review I-1
    from pmm.move.undo import undo_batch

    p = world.person_file("鈴木\\y.jpg")
    world.ready()
    world.unknown_file(p)
    bid = plan_person_move(world.conn, world.settings, None, unknown=True)
    assert execute_batch(world.conn, world.settings, bid, FakeSnapshot()).done == 1
    refresh(world.conn, world.env.face_store, world.settings)
    record_match(world.conn, p, "same", ("person", "A"), LATER)  # the owner answers in A meanwhile
    undo_batch(world.conn, world.settings, bid)
    refresh(world.conn, world.env.face_store, world.settings)
    assert world.row(p)[0] == "person"
    assert (lump_of(world.conn, p)["dest"], lump_of(world.conn, p)["person_dir"]) == ("person", "A")


def test_a_stale_lump_left_by_a_move_does_not_break_a_pre_refresh(world):  # review I-2
    from pmm.lumps.pre_fresh import refresh_pre

    p = world.person_file("鈴木\\y.jpg")
    world.ready()
    world.unknown_file(p)
    bid = plan_person_move(world.conn, world.settings, None, unknown=True)
    assert execute_batch(world.conn, world.settings, bid, FakeSnapshot()).done == 1  # no refresh after it
    record_match(world.conn, p, "same", ("person", "A"), LATER)
    refresh_pre(world.conn, world.settings, {p})
    assert world.conn.execute("SELECT COUNT(*) FROM lump_files WHERE file_id=?", (p,)).fetchone()[0] == 1
    assert lump_of(world.conn, p)["person_dir"] == "A"


def test_same_pre_path_in_two_roots_plans_one(world):  # review M-3
    from pmm.move.person_plan import unknown_dst

    place = ("人物", "人物不明")
    assert unknown_dst(world.settings, place, "unsorted", "a/x.jpg") == world.target("人物不明\\a\\x.jpg")
