"""Stage 1c-3 (spec 2.3): the files added for people already placed in the new structure, whatever their category."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.move.executor import execute_batch
from pmm.move.person_plan import PlanBlocked, compute_additions_plan, plan_person_move
from pmm.people.decisions import record
from pmm.structure.members import refresh
from pmm.structure.persons import assign_keys
from tests.structure_fixtures import NOW, StructureEnv
from tests.test_move import FakeSnapshot
from tests.test_person_move import ready, realize


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


PLACED = ("人物", os.path.join("A", "P00001_佐藤"))


def placed_with_addition(env):
    """Person P00001_佐藤 moved into the new structure; then a new folder N of the same person joined by "same"."""
    ids, cat, pid = ready(env)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    new = env.folder("person", "N", [1, 1, 1, 1])
    realize(env, new)
    env.build()
    record(env.conn, kind="pair", a=PLACED, b=("person", "N"), verdict="same", score=0.7, now=NOW)
    refresh(env.conn, env.face_store, env.settings)
    return ids, new, cat, pid


def test_only_files_outside_the_person_folder(env):
    ids, new, cat, pid = placed_with_addition(env)
    ops, notes = compute_additions_plan(env.conn, env.settings)
    planned = {o.file_id: o.dst for o in ops if o.state == "planned"}
    assert set(planned) == set(new)
    assert {os.path.dirname(d) for d in planned.values()} == {str(env.target / "A" / "P00001_佐藤")}
    assert notes == []


def test_combos_of_placed_people(env):
    ids, new, cat, pid = placed_with_addition(env)
    # a second placed person B, and a combo of the two whose files are outside the combo folder
    b = env.folder("person", "B", [2] * 4)
    realize(env, b)
    env.build()
    (pb,) = assign_keys(env.conn, [("person", "B")], cat, NOW)
    refresh(env.conn, env.face_store, env.settings)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    m = env.add_media("genre", "MIX\\x.jpg", faces=[env.vec(1), env.vec(2)])
    realize(env, [m])
    combo = env.conn.execute("INSERT INTO combos(persons) VALUES (?)", (f"{min(pid, pb)},{max(pid, pb)}",)).lastrowid
    env.conn.execute("INSERT OR REPLACE INTO person_files(file_id, combo_id, reason) VALUES (?, ?, 'combo')", (m, combo))
    env.conn.commit()
    ops, _ = compute_additions_plan(env.conn, env.settings)
    planned = {o.file_id: o.dst for o in ops if o.state == "planned"}
    assert planned[m] == str(env.target / "A" / "P00001+P00002" / "x.jpg")
    assert not any(f in planned for f in b)  # B's own files are in its folder already


def test_waiting_main_people_left_out_with_reason(env):
    ids, new, cat, pid = placed_with_addition(env)
    env.conn.execute("INSERT INTO main_pending(file_id, persons, ratios, suggested) VALUES (?, ?, '{}', '')",
                     (new[0], str(pid)))
    env.conn.commit()
    ops, notes = compute_additions_plan(env.conn, env.settings)
    assert not [o for o in ops if o.state == "planned"]
    assert len(notes) == 1 and "P00001_佐藤" in notes[0] and "主な人物の確認" in notes[0]


def test_no_placed_people_blocks(env, make_web_client):
    ready(env)  # assigned, but nothing moved yet
    with pytest.raises(PlanBlocked):
        compute_additions_plan(env.conn, env.settings)
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    before = env.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
    r = web.post("/moves/plan", {"kind": "person_move", "additions": True})
    assert r.status_code == 400 and "置いてある人物" in r.json()["message"]
    assert env.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == before


def test_additions_preview_and_plan_web(env, make_web_client):
    ids, new, cat, pid = placed_with_addition(env)
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    assert "置いてある人物の追加分" in web.get("/moves/preview?kind=person_move").text
    r = web.get("/moves/preview?kind=person_move&additions=1")
    assert r.status_code == 200 and "4 件" in r.text and "P00001_佐藤" in r.text
    r = web.post("/moves/plan", {"kind": "person_move", "additions": True})
    assert r.status_code == 200
    bid = r.json()["batch_id"]
    assert env.conn.execute("SELECT COUNT(*) FROM move_ops WHERE batch_id=? AND state='planned'", (bid,)).fetchone()[0] == 4
    assert env.conn.execute("SELECT COUNT(*) FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == 0


def test_combo_with_a_merged_away_first_member(env):
    """A combo P2+P3 where P2 has since been merged into the placed P1 is P1+P3: it moves with P1's additions."""
    from pmm.structure.persons import merge
    ids, new, cat, pid = placed_with_addition(env)
    env.folder("person", "B", [2] * 4)
    env.folder("person", "C", [3] * 4)
    env.build()
    p2, p3 = assign_keys(env.conn, [("person", "B"), ("person", "C")], cat, NOW)
    m = env.add_media("genre", "MIX\\y.jpg", faces=[env.vec(2), env.vec(3)])
    realize(env, [m])
    combo = env.conn.execute("INSERT INTO combos(persons) VALUES (?)", (f"{p2},{p3}",)).lastrowid
    env.conn.execute("INSERT OR REPLACE INTO person_files(file_id, combo_id, reason) VALUES (?, ?, 'combo')", (m, combo))
    env.conn.commit()
    merge(env.conn, pid, p2)
    ops, _ = compute_additions_plan(env.conn, env.settings)
    planned = {o.file_id: o.dst for o in ops if o.state == "planned"}
    assert planned[m] == str(env.target / "A" / "P00001+P00003" / "y.jpg")
