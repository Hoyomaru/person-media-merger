"""Stage 1c-3 (spec 2.2): 'new files only' in the folder pair and one-by-one file lanes."""
from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.web.people_lanes import new_since, only_new
from tests.people_fixtures import PeopleEnv
from tests.test_web_people import run

MOVED = "2026-11-15T10:00:00.000000"
BEFORE = "2026-11-15T09:00:00.000000"
AFTER = "2026-11-15T11:00:00.000000"


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def world(env):
    """A (person) and B, C (person) are seed 1; M (genre) a mix with seed 1 and 2 files."""
    a = env.folder("person", "A", [1] * 8)
    b = env.folder("person", "B", [1] * 5)
    c = env.folder("person", "C", [1] * 4)
    m = env.folder("genre", "M", [1, 2, 3, 4])
    env.conn.execute("UPDATE files SET analyzed_at=?", (BEFORE,))
    env.conn.commit()
    return a, b, c, m


def person_move(env, state="done", at=MOVED):
    fid = env.conn.execute("SELECT MIN(id) FROM files").fetchone()[0]
    bid = env.conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, ?)",
                           (at, state)).lastrowid
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, state, updated_at) VALUES (?, 1, ?, 'done', ?)",
                     (bid, fid, at))
    env.conn.commit()


def pair_ids(env):
    return {tuple(sorted(((r[0], r[1]), (r[2], r[3])))): r[4] for r in env.conn.execute(
        "SELECT fa.root, fa.rel_dir, fb.root, fb.rel_dir, p.id FROM people_proposals p"
        " JOIN people_folders fa ON fa.id=p.a_folder_id JOIN people_folders fb ON fb.id=p.b_folder_id"
        " WHERE p.lane='pairs'")}


def test_no_switch_before_any_person_move(env, web):
    world(env)
    run(env)
    assert new_since(env.conn) is None
    person_move(env, state="undone")  # an undone batch does not count
    assert new_since(env.conn) is None
    assert "新しいファイルだけ" not in web.get("/people?lane=pairs").text


def test_new_only_shows_pairs_with_new_files(env, web):
    a, b, c, m = world(env)
    person_move(env)
    env.conn.execute("UPDATE files SET analyzed_at=? WHERE id IN (?, ?)", (AFTER, c[0], c[1]))
    env.conn.commit()
    run(env)
    since = new_since(env.conn)
    assert since == MOVED
    pairs = pair_ids(env)
    newer = {r[0] for r in only_new(env.conn, [(pid, "pairs", "normal") for pid in pairs.values()], since)}
    new = {k for k, pid in pairs.items() if pid in newer}
    assert new and all(("person", "C") in k for k in new)
    page = web.get("/people?lane=pairs").text
    assert "新しいファイルだけ" in page and "すべて" in page
    page = web.get("/people?lane=pairs&new=1").text
    old_only = [pid for k, pid in pairs.items() if ("person", "C") not in k]
    for pid in old_only:
        assert f'data-proposal="{pid}"' not in page


def test_new_only_files_lane(env, web):
    a, b, c, m = world(env)
    person_move(env)
    run(env)
    page = web.get("/people?lane=files&new=1").text
    assert "data-proposal=" not in page  # the mixed file is old
    env.conn.execute("UPDATE files SET analyzed_at=? WHERE id=?", (AFTER, m[0]))
    env.conn.commit()
    page = web.get("/people?lane=files&new=1").text
    assert "data-proposal=" in page


def test_rows_without_analyzed_at_are_not_new(env):
    a, b, c, m = world(env)
    person_move(env)
    env.conn.execute("UPDATE files SET analyzed_at=NULL")
    env.conn.commit()
    run(env)
    since = new_since(env.conn)
    rows = env.conn.execute("SELECT id, lane, sub FROM people_proposals WHERE lane IN ('pairs','files')").fetchall()
    assert rows and only_new(env.conn, [tuple(r) for r in rows], since) == []


def test_new_only_costs_a_fixed_number_of_queries(env):
    """Filtering is a couple of queries per page, not one or two per open proposal."""
    from pmm.web.people_lanes import open_all
    a, b, c, m = world(env)
    person_move(env)
    for i in range(6):
        env.folder("person", f"X{i}", [1] * 3)
    run(env)
    rows = open_all(env.conn)
    assert len(rows) > 6
    since = new_since(env.conn)
    seen = []
    env.conn.set_trace_callback(seen.append)
    only_new(env.conn, rows, since)
    env.conn.set_trace_callback(None)
    assert len(seen) <= 4  # the same however many proposals are open
