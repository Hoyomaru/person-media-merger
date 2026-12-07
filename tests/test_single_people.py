"""Stage 1c-3 (spec 2.4): one-file people stay linked to their person after the move to the genre "undecided"
folder, and pick up a second file from the folder pairs or the one-by-one files."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.move.person_plan import compute_person_plan, plan_person_move
from pmm.people.decisions import record
from pmm.structure.members import refresh
from pmm.structure.persons import assign
from pmm.structure.tree import create
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


def make_single(env):
    """A: a person folder (seed 1); S: one file of seed 7, planned and moved to genre\\未分類."""
    env.folder("person", "A", [1] * 4)
    (s,) = env.folder("person", "S", [7])
    env.build()
    plan_person_move(env.conn, env.settings, None, single=True)
    pid = env.conn.execute("SELECT id FROM persons WHERE single=1").fetchone()[0]
    # what the executor does to the file's row once it has moved
    env.conn.execute("UPDATE files SET root='genre', rel_path='未分類\\f0.jpg' WHERE id=?", (s,))
    env.conn.execute("UPDATE batches SET state='done'")
    env.conn.execute("UPDATE move_ops SET state='done'")
    env.conn.commit()
    return s, pid


def reasons(env, pid):
    return dict(env.conn.execute("SELECT file_id, reason FROM person_files WHERE person_id=?", (pid,)).fetchall())


def single_flag(env, pid):
    return env.conn.execute("SELECT single FROM persons WHERE id=?", (pid,)).fetchone()[0]


def test_single_plan_records_the_file(env):
    s, pid = make_single(env)
    assert reasons(env, pid) == {s: "single"}
    assert [tuple(r) for r in env.conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=?", (pid,))] == [
        ("person", "S")]


def test_refresh_keeps_single_rows(env):
    s, pid = make_single(env)
    env.build()
    refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pid) == {s: "single"}
    assert single_flag(env, pid) == 1


def proposal_between(env, lane, a, b):
    return env.conn.execute(
        "SELECT p.* FROM people_proposals p JOIN people_folders fa ON fa.id=p.a_folder_id"
        " LEFT JOIN people_folders fb ON fb.id=p.b_folder_id WHERE p.lane=? AND"
        " ((fa.root=? AND fa.rel_dir=? AND fb.root=? AND fb.rel_dir=?) OR"
        "  (fa.root=? AND fa.rel_dir=? AND fb.root=? AND fb.rel_dir=?))",
        (lane, *a, *b, *b, *a)).fetchone()


def test_second_file_by_pair_turns_single_off(env, make_web_client):
    s, pid = make_single(env)
    s2 = env.folder("person", "S2", [7, 7])
    env.build()
    assert proposal_between(env, "pairs", ("person", "S"), ("person", "S2")) is not None
    record(env.conn, kind="pair", a=("person", "S"), b=("person", "S2"), verdict="same", score=0.7, now=NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert single_flag(env, pid) == 0
    assert set(reasons(env, pid)) == {s, *s2}
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    page = web.get("/structure").text
    assert f'data-id="{pid}"' in page or f"/structure/person/{pid}" in page
    # the category move takes the genre\未分類 file along
    cat = create(env.conn, "分類", None)
    assign(env.conn, [pid], cat, NOW)
    ops, _ = compute_person_plan(env.conn, env.settings, [cat])
    planned = {o.file_id: o.dst for o in ops if o.state == "planned"}
    assert s in planned and os.path.dirname(planned[s]) == os.path.dirname(planned[s2[0]])


def test_second_file_by_file_lane(env):
    s, pid = make_single(env)
    m = env.folder("genre", "M", [7, 2, 3, 4])
    env.build()
    row = env.conn.execute(
        "SELECT f.root, f.rel_dir FROM people_proposals p JOIN people_folders f ON f.id=p.b_folder_id"
        " WHERE p.lane='files' AND p.file_id=?", (m[0],)).fetchone()
    assert tuple(row) == ("person", "S")
    record(env.conn, kind="file", a=("person", "S"), file_id=m[0], verdict="same", score=0.8, now=NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert single_flag(env, pid) == 0
    assert reasons(env, pid) == {s: "single", m[0]: "file"}


def test_single_file_is_not_proposed_to_its_own_person(env):
    s, pid = make_single(env)
    env.build()
    assert env.conn.execute("SELECT COUNT(*) FROM people_proposals WHERE lane='files' AND file_id=?",
                            (s,)).fetchone()[0] == 0


def test_person_page_shows_single_person(env, make_web_client):
    s, pid = make_single(env)
    env.build()
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    r = web.get(f"/structure/person/{pid}")
    assert r.status_code == 200
    assert "/people/face/" in r.text  # its faces are shown


def test_person_moved_files_stay_targets(env):
    """A file moved by a person move is still one of 1b's targets (only 1a retreats take files out)."""
    from pmm.people.source import load_targets
    s, _ = make_single(env)
    assert s in {t.file_id for t in load_targets(env.conn)}


def test_single_person_card_counts_its_file(env):
    """The pair lane's card of a one-file person shows its one file, not an empty folder."""
    from pmm.people.decisions import Persons
    from pmm.web.routes_people import folder_card
    s, pid = make_single(env)
    env.build()
    card = folder_card(env.conn, ("person", "S"), Persons.load(env.conn))
    assert card["photos"] == 1 and card["samples"] == [s] and card["faces"]
