"""Lumps plan 1-3, Task 2: every decision brings the lumps of the folders it touches up to date at once."""
from __future__ import annotations

from pmm.lumps.assemble import assemble, lump_of, unplaced
from pmm.web.lumps_fresh import ensure_built
from tests.test_web_people import env, first, latest_run, mix_world, run, web  # noqa: F401  (fixtures)


def test_b_decision_updates_the_lump_at_once(env, web):
    a, rows = mix_world(env)
    assemble(env.conn, env.settings)
    web.post("/people/decide", {"proposal_id": rows[a[6]][0], "run_id": latest_run(env), "verdict": "move"})
    assert lump_of(env.conn, a[6])["why"] == "approved"  # no assemble() call in between


def test_undo_updates_the_lump_at_once(env, web):
    a, rows = mix_world(env)
    assemble(env.conn, env.settings)
    r = web.post("/people/decide", {"proposal_id": rows[a[6]][0], "run_id": latest_run(env), "verdict": "move"})
    web.post(f"/people/decisions/{r.json()['decision_id']}/undo")
    assert lump_of(env.conn, a[6])["why"] == "folder"


def test_restore_updates_the_lump_at_once(env, web):
    a, rows = mix_world(env)
    assemble(env.conn, env.settings)
    r = web.post("/people/decide", {"proposal_id": rows[a[6]][0], "run_id": latest_run(env), "verdict": "move"})
    row = dict(env.conn.execute("SELECT * FROM people_decisions WHERE id=?", (r.json()["decision_id"],)).fetchone())
    web.post(f"/people/decisions/{row['id']}/undo")
    web.post("/people/decisions/restore", {"rows": [row]})
    assert lump_of(env.conn, a[6])["why"] == "approved"


def test_pair_same_updates_both_persons_lumps(env, web):
    env.folder("person", "A", [1] * 6)
    c = env.folder("person", "C", [1] * 6)
    run(env)
    assemble(env.conn, env.settings)
    pid = first(env, "pairs")
    web.post("/people/decide", {"proposal_id": pid, "run_id": latest_run(env), "verdict": "same"})
    lump = lump_of(env.conn, c[0])
    assert (lump["person_root"], lump["person_dir"]) == ("person", "A")


def test_ensure_built_fills_an_empty_table(env):
    env.folder("person", "A", [1] * 3)
    run(env)
    env.conn.execute("DELETE FROM lump_files")
    env.conn.execute("DELETE FROM lumps")
    env.conn.commit()
    ensure_built(env.conn, env.settings)
    assert unplaced(env.conn, env.settings) == [] and lump_of(env.conn, 1) is not None
