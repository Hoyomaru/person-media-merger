"""Stage 3, Task 8: approve near-certain Pre matches in bulk (the shape of /people/decide-bulk)."""
from __future__ import annotations

import pytest

from pmm.people.pre import build_pre
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def build(env):
    return build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)


def run_id(env):
    return env.conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]


def candidate_of(env, file_id):
    return env.conn.execute("SELECT candidate_id FROM pre_candidate_files WHERE file_id=?", (file_id,)).fetchone()[0]


def answer_group(env, files):
    for f in files:
        env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at)"
                         " VALUES (?,?,'same',?)", (f, files[0], NOW))
    env.conn.commit()


def set_match(env, head, score, n_matched, via_dup=0, via_scene=0):
    env.conn.execute("UPDATE pre_match_candidates SET score=?, n_matched=?, n_reps=8, via_dup=?, via_scene=?"
                     " WHERE head_file_id=? AND rank=0", (score, n_matched, via_dup, via_scene, head))
    env.conn.commit()


def merged(undo):
    return {"rows": [r for u in undo for r in u["rows"]], "replaced": [r for u in undo for r in u["replaced"]]}


def test_match_bulk_skips_dup_rows_and_low_matched(env, web):
    env.folder("person", "P", [1] * 4)
    env.folder("person", "Q", [2] * 4)
    env.folder("person", "R", [3] * 4)
    x = env.folder("unsorted", "X", [1] * 3)
    y = env.folder("unsorted", "Y", [2] * 3)
    z = env.folder("unsorted", "Z", [3] * 3)
    env.build()
    for g in (x, y, z):
        answer_group(env, g)
    build(env)
    set_match(env, x[0], 0.999, 5)
    set_match(env, y[0], 0.999, 2)
    set_match(env, z[0], 0.999, 5, via_dup=1)
    html = web.get("/pre/match/bulk").text
    assert f'data-id="{x[0]}"' in html
    assert f'data-id="{y[0]}"' not in html and f'data-id="{z[0]}"' not in html
    r = web.post("/pre/match/decide-bulk", {"run_id": run_id(env), "rows": [x[0], y[0], z[0]]})
    assert r.status_code == 200
    body = r.json()
    assert body["done"] == [x[0]] and sorted(f["id"] for f in body["failed"]) == sorted([y[0], z[0]])
    rows = env.conn.execute("SELECT file_id, verdict, person_dir FROM pre_person_links").fetchall()
    assert [tuple(r) for r in rows] == [(x[0], "same", "P")]


def test_bulk_undo_takes_back_the_whole_batch(env, web):
    env.folder("person", "P", [1] * 4)
    env.folder("person", "Q", [2] * 4)
    x = env.folder("unsorted", "X", [1] * 3)
    y = env.folder("unsorted", "Y", [2] * 3)
    env.build()
    answer_group(env, x)
    answer_group(env, y)
    build(env)
    set_match(env, x[0], 0.999, 5)
    set_match(env, y[0], 0.999, 5)
    r = web.post("/pre/match/decide-bulk", {"run_id": run_id(env), "rows": [x[0], y[0]]})
    assert r.status_code == 200 and sorted(r.json()["done"]) == sorted([x[0], y[0]])
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 2
    u = web.post("/pre/match/undo", merged(r.json()["undo"]))
    assert u.status_code == 200 and u.json()["skipped"] == []
    assert env.conn.execute("SELECT COUNT(*) FROM pre_person_links").fetchone()[0] == 0


def test_bulk_needs_rows(env, web):
    env.folder("unsorted", "X", [1] * 3)
    build(env)
    assert web.post("/pre/match/decide-bulk", {"run_id": run_id(env), "rows": []}).status_code == 400


def test_group_bulk_is_gone(env, web):  # pre-tiles 5.5: the stage 2 bulk page is removed, stage 3's stays
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    assert web.get("/pre/bulk").status_code == 404
    assert web.post("/pre/decide-bulk", {"run_id": run_id(env), "rows": [candidate_of(env, a[0])]}).status_code == 404
    assert "/pre/bulk" not in web.get("/pre").text
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 0


def test_match_bulk_leaves_out_a_scene_row(env, web):
    env.folder("person", "P", [1] * 4)
    env.folder("person", "Q", [2] * 4)
    x = env.folder("unsorted", "X", [1] * 3)
    y = env.folder("unsorted", "Y", [2] * 3)
    env.build()
    for g in (x, y):
        answer_group(env, g)
    build(env)
    set_match(env, x[0], 0.999, 5)
    set_match(env, y[0], 0.999, 5, via_scene=1)
    html = web.get("/pre/match/bulk").text
    assert f'data-id="{x[0]}"' in html and f'data-id="{y[0]}"' not in html
    r = web.post("/pre/match/decide-bulk", {"run_id": run_id(env), "rows": [x[0], y[0]]})
    assert r.json()["done"] == [x[0]] and [f["id"] for f in r.json()["failed"]] == [y[0]]
