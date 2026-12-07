"""Bulk accept of near-1.00 people proposals: who qualifies, the decide-bulk endpoint, the bulk page."""
from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import PeopleSettings, WebSettings, load_settings
from pmm.people.build import build
from pmm.web.people_lanes import bulk_candidates, fixed_folders, open_all
from tests.conftest import WEB_BASE, WEB_GET, WEB_TOKEN  # noqa: F401
from tests.people_fixtures import PeopleEnv

NOW = "2026-11-19T10:00:00"
PEOPLE = PeopleSettings()


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


@pytest.fixture
def web(env, make_web_client):
    return make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")


def run(env):
    return build(env.conn, env.settings, env.face_store, use_gpu=False, note=lambda s: None, now=lambda: NOW)


def latest_run(env):
    return env.conn.execute("SELECT MAX(id) FROM people_runs").fetchone()[0]


def pairs_world(env):
    """Three folders of one person: pairs A-B, A-C, B-C."""
    env.folder("person", "A", [1] * 8)
    env.folder("person", "B", [1] * 5 + [None] * 2)
    env.folder("person", "C", [1] * 4)
    run(env)


def files_world(env):
    env.folder("person", "A", [1] * 8 + [3])
    env.folder("person", "Z", [3] * 5)
    env.folder("genre", "M", [1, 2, 3, 4])
    env.folder("person", "K", [1] * 7 + [2, 3, 4])
    run(env)


def ids(env, lane):
    return [r[0] for r in env.conn.execute(
        "SELECT id FROM people_proposals WHERE run_id=? AND lane=? ORDER BY id", (latest_run(env), lane))]


def set_(env, pid, **cols):
    env.conn.execute(f"UPDATE people_proposals SET {', '.join(k + '=?' for k in cols)} WHERE id=?",
                     (*cols.values(), pid))
    env.conn.commit()


def qualify(env, lane):
    """Make every proposal of the lane a bulk candidate; return their ids."""
    out = ids(env, lane)
    for i, pid in enumerate(out):
        set_(env, pid, score=1.0 - i * 0.001, sub="normal", n_matched=8, n_reps=8)
    return out


def cands(env, lane):
    return bulk_candidates(env.conn, PEOPLE, lane, open_all(env.conn))


def pair_of(env, x, y):
    return env.conn.execute(
        "SELECT p.id FROM people_proposals p JOIN people_folders a ON a.id=p.a_folder_id"
        " JOIN people_folders b ON b.id=p.b_folder_id WHERE p.run_id=? AND p.lane='pairs'"
        " AND a.rel_dir || b.rel_dir IN (?, ?)", (latest_run(env), x + y, y + x)).fetchone()[0]


# --- Task 1: who qualifies ---

def test_pairs_need_score_normal_and_three_matched_faces(env):
    pairs_world(env)
    a, b, c = qualify(env, "pairs")
    set_(env, a, score=0.995, n_matched=3)
    assert cands(env, "pairs") == [b, c, a]
    set_(env, a, score=0.9949)
    assert a not in cands(env, "pairs")
    set_(env, a, score=0.995, n_matched=2)
    assert a not in cands(env, "pairs")
    set_(env, a, n_matched=3, sub="attention")
    assert a not in cands(env, "pairs")


def test_files_need_every_face_matched(env):
    files_world(env)
    fs = qualify(env, "files")
    assert fs and cands(env, "files") == fs
    set_(env, fs[0], n_matched=1, n_reps=2)
    assert fs[0] not in cands(env, "files")
    set_(env, fs[0], n_matched=2, n_reps=2)
    assert fs[0] in cands(env, "files")


def test_candidates_are_sorted_by_score_then_id(env):
    pairs_world(env)
    a, b, c = qualify(env, "pairs")
    for pid in (a, b, c):
        set_(env, pid, score=1.0)
    set_(env, b, score=0.999)
    assert cands(env, "pairs") == [a, c, b]


def test_other_lanes_have_no_candidates(env):
    files_world(env)
    assert bulk_candidates(env.conn, PEOPLE, "mix", open_all(env.conn)) == []


def test_pairs_with_a_fixed_persons_folder_are_left_out(env):
    pairs_world(env)
    qualify(env, "pairs")
    env.conn.execute("INSERT INTO persons(id, number, created_at) VALUES (1, 1, ?)", (NOW,))
    env.conn.execute("INSERT INTO person_folders(person_id, root, rel_dir) VALUES (1, 'person', 'A')")
    env.conn.commit()
    assert fixed_folders(env.conn) == {("person", "A")}
    assert cands(env, "pairs") == [pair_of(env, "B", "C")]


def test_fixed_folders_without_the_table_is_empty(env):
    env.conn.execute("DROP TABLE person_folders")
    assert fixed_folders(env.conn) == set()


def test_settings_read_bulk_values_from_toml(tmp_path):
    base = "[[roots]]\nname = \"人物\"\npath = '\\\\server\\share\\人物'\nkind = \"person\"\n"
    p = tmp_path / "config.toml"
    p.write_text(base, encoding="utf-8")
    s = load_settings(p)
    assert (s.people.bulk_min_score, s.people.bulk_min_matched) == (0.995, 3)
    p.write_text(base + "[people]\nbulk_min_score = 0.99\nbulk_min_matched = 2\n", encoding="utf-8")
    s = load_settings(p)
    assert (s.people.bulk_min_score, s.people.bulk_min_matched) == (0.99, 2)


# --- Task 2: POST /people/decide-bulk ---

def bulk(web, env, pids, run_id=None):
    return web.post("/people/decide-bulk", {"run_id": run_id or latest_run(env), "proposal_ids": pids})


def decisions(env):
    return env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0]


def test_bulk_records_the_same_rows_as_one_at_a_time(env, web):
    files_world(env)
    f1, f2 = qualify(env, "files")[:2]
    r = bulk(web, env, [f1])
    assert r.status_code == 200
    body = r.json()
    assert body["failed"] == [] and [d["proposal_id"] for d in body["decided"]] == [f1]
    assert body["decided"][0]["decision_id"] > 0 and body["decided"][0]["replaced"] == []
    one = web.post("/people/decide", {"proposal_id": f2, "run_id": latest_run(env), "verdict": "same"})
    assert one.status_code == 200
    cols = "kind, verdict, file_fp IS NOT NULL, person_level"
    a = env.conn.execute(f"SELECT {cols} FROM people_decisions WHERE id=?", (body["decided"][0]["decision_id"],)).fetchone()
    b = env.conn.execute(f"SELECT {cols} FROM people_decisions WHERE id=?", (one.json()["decision_id"],)).fetchone()
    assert tuple(a) == tuple(b) == ("file", "same", 1, 0)
    score = env.conn.execute("SELECT score FROM people_proposals WHERE id=?", (f1,)).fetchone()[0]
    assert env.conn.execute("SELECT score FROM people_decisions WHERE id=?",
                            (body["decided"][0]["decision_id"],)).fetchone()[0] == score


def test_bulk_pair_same_joins_the_folders(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    ab = pair_of(env, "A", "B")
    assert bulk(web, env, [ab]).json()["failed"] == []
    assert ab not in cands(env, "pairs")


def test_bulk_stale_run_is_409_and_records_nothing(env, web):
    pairs_world(env)
    pid, old = qualify(env, "pairs")[0], latest_run(env)
    run(env)
    r = bulk(web, env, [pid], run_id=old)
    assert r.status_code == 409 and "作り直されました" in r.json()["message"]
    assert decisions(env) == 0


def test_bulk_rows_that_no_longer_qualify_fail(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    ab, ac, bc = pair_of(env, "A", "B"), pair_of(env, "A", "C"), pair_of(env, "B", "C")
    set_(env, ab, score=0.9)
    web.post("/people/decide", {"proposal_id": ac, "run_id": latest_run(env), "verdict": "different"})
    body = bulk(web, env, [ab, ac, bc]).json()
    assert [d["proposal_id"] for d in body["decided"]] == [bc]
    failed = {f["proposal_id"]: f["message"] for f in body["failed"]}
    assert set(failed) == {ab, ac} and "まとめて確定できる" in failed[ab] and "もう決まっています" in failed[ac]


def test_bulk_refuses_a_fixed_persons_pair_sent_directly(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    env.conn.execute("INSERT INTO persons(id, number, created_at) VALUES (1, 1, ?)", (NOW,))
    env.conn.execute("INSERT INTO person_folders(person_id, root, rel_dir) VALUES (1, 'person', 'A')")
    env.conn.commit()
    body = bulk(web, env, [pair_of(env, "A", "B")]).json()
    assert body["decided"] == [] and len(body["failed"]) == 1
    assert decisions(env) == 0


def test_bulk_conflict_fails_that_row_only(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    ab, ac, bc = pair_of(env, "A", "B"), pair_of(env, "A", "C"), pair_of(env, "B", "C")
    web.post("/people/decide", {"proposal_id": bc, "run_id": latest_run(env), "verdict": "different"})
    body = bulk(web, env, [ab, ac]).json()
    assert [d["proposal_id"] for d in body["decided"]] == [ab]
    assert [f["proposal_id"] for f in body["failed"]] == [ac] and "別の人" in body["failed"][0]["message"]
    assert decisions(env) == 2


def test_bulk_pairs_joined_by_earlier_rows_fail_without_a_record(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    ab, bc, ac = pair_of(env, "A", "B"), pair_of(env, "B", "C"), pair_of(env, "A", "C")
    body = bulk(web, env, [ab, bc, ac]).json()
    assert [d["proposal_id"] for d in body["decided"]] == [ab, bc]
    assert body["failed"] == [{"proposal_id": ac, "message": "ほかの判断ですでに同じ人になりました"}]
    assert decisions(env) == 2


def test_bulk_locked_database_stops_with_503_and_keeps_what_was_done(env, web, monkeypatch):
    import sqlite3

    import pmm.web.routes_people as rp
    files_world(env)
    fs = qualify(env, "files")[:3]
    real, calls = rp.record, []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(rp, "record", flaky)
    r = bulk(web, env, fs)
    assert r.status_code == 503 and "計算中" in r.json()["message"]
    assert [d["proposal_id"] for d in r.json()["decided"]] == fs[:1] and decisions(env) == 1


def test_bulk_accepts_1_to_100_ids(env, web):
    pairs_world(env)
    assert bulk(web, env, []).status_code == 400
    assert bulk(web, env, list(range(1, 102))).status_code == 400


def test_bulk_needs_token_and_origin(env, web):
    pairs_world(env)
    body = {"run_id": latest_run(env), "proposal_ids": qualify(env, "pairs")}
    assert web.client.post("/people/decide-bulk", json=body,
                           headers={**WEB_GET, "Origin": WEB_BASE}).status_code == 403
    assert decisions(env) == 0


# --- Task 3: the bulk page ---

def shown(text):
    import re
    return [int(x) for x in re.findall(r'data-proposal-id="(\d+)"', text)]


def test_bulk_view_lists_candidates_with_faces_and_score(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    r = web.get("/people?lane=pairs&view=bulk")
    assert r.status_code == 200
    assert shown(r.text) == cands(env, "pairs")
    assert "/people/face/" in r.text and "1.00" in r.text and "一致度 0.995 以上" in r.text
    assert f'data-run="{latest_run(env)}"' in r.text


def test_bulk_view_for_files(env, web):
    files_world(env)
    qualify(env, "files")
    r = web.get("/people?lane=files&view=bulk")
    assert r.status_code == 200 and shown(r.text) == cands(env, "files") and "/thumbs/" in r.text


def test_bulk_view_remembers_the_choice_and_item_opens_single(env, web):
    pairs_world(env)
    pid = qualify(env, "pairs")[0]
    assert shown(web.get("/people?lane=pairs&view=bulk").text)
    assert shown(web.get("/people?lane=pairs").text)
    one = web.get(f"/people?lane=pairs&item={pid}").text
    assert not shown(one) and f'data-proposal="{pid}"' in one
    web.get("/people?lane=pairs&view=single")
    assert not shown(web.get("/people?lane=pairs").text)


def test_bulk_view_is_only_for_pairs_and_files(env, web):
    files_world(env)
    assert web.get("/people?lane=mix&view=bulk").status_code == 400


def test_bulk_view_pages_by_from_and_after(env, web, monkeypatch):
    import pmm.web.routes_people as rp
    pairs_world(env)
    qualify(env, "pairs")
    monkeypatch.setattr(rp, "BULK_PAGE", 2)
    all_ = cands(env, "pairs")
    assert shown(web.get("/people?lane=pairs&view=bulk").text) == all_[:2]
    assert shown(web.get(f"/people?lane=pairs&view=bulk&after={all_[1]}").text) == all_[2:]
    assert shown(web.get(f"/people?lane=pairs&view=bulk&from={all_[1]}").text) == all_[1:]


def test_bulk_view_with_nothing_to_show_links_to_single(env, web):
    pairs_world(env)
    r = web.get("/people?lane=pairs&view=bulk")
    assert r.status_code == 200 and "まとめて確定できる提案はありません" in r.text
    assert "view=single" in r.text and not shown(r.text)


def test_single_view_has_the_view_switch(env, web):
    pairs_world(env)
    t = web.get("/people?lane=pairs").text
    assert "view=bulk" in t and "まとめて" in t
    assert "view=bulk" not in web.get("/people?lane=kinds").text


# --- review fixes ---

def test_bulk_view_after_a_decided_id_continues_after_it(env, web, monkeypatch):
    import pmm.web.routes_people as rp
    pairs_world(env)
    qualify(env, "pairs")
    monkeypatch.setattr(rp, "BULK_PAGE", 1)
    first, second, third = cands(env, "pairs")
    set_(env, first, n_matched=1)  # gone from the candidates (as a decided row would be), same place in the order
    assert shown(web.get(f"/people?lane=pairs&view=bulk&after={first}").text) == [second]
    assert shown(web.get(f"/people?lane=pairs&view=bulk&from={first}").text) == [second]
    set_(env, first, n_matched=8)
    set_(env, second, n_matched=1)
    assert shown(web.get(f"/people?lane=pairs&view=bulk&after={second}").text) == [third]


def test_view_switch_keeps_new_in_the_link(env, web):
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from pmm.web import routes_people
    from pathlib import Path
    j = Environment(loader=FileSystemLoader(str(Path(routes_people.__file__).parent / "templates")),
                    autoescape=select_autoescape(default=True, default_for_string=True))
    t = j.from_string('{% from "_parts.html" import view_switch %}'
                      '{{ view_switch("pairs", "single", [("bulk", "b")], "/people", "&new=1") }}')
    assert 'href="/people?lane=pairs&amp;new=1&amp;view=bulk"' in t.render()


def test_an_explicit_sub_opens_one_at_a_time_even_when_bulk_is_remembered(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    web.get("/people?lane=pairs&view=bulk")
    assert not shown(web.get("/people?lane=pairs&sub=attention").text)
    assert shown(web.get("/people?lane=pairs").text)


def test_bulk_busy_outside_record_still_returns_what_was_done(env, web, monkeypatch):
    import sqlite3

    import pmm.web.routes_people as rp
    files_world(env)
    fs = qualify(env, "files")[:2]
    real, calls = rp.replaced_by, []  # called once per row

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    monkeypatch.setattr(rp, "replaced_by", flaky)
    r = bulk(web, env, fs)
    assert r.status_code == 503 and [d["proposal_id"] for d in r.json()["decided"]] == fs[:1]


def test_bulk_own_earlier_same_says_decided(env, web):
    pairs_world(env)
    qualify(env, "pairs")
    ab = pair_of(env, "A", "B")
    web.post("/people/decide", {"proposal_id": ab, "run_id": latest_run(env), "verdict": "same"})
    assert bulk(web, env, [ab]).json()["failed"] == [{"proposal_id": ab, "message": "もう決まっています"}]


def test_bulk_refreshes_the_folders_of_every_joined_person_once(env, web, monkeypatch):
    import pmm.web.routes_people as rp
    pairs_world(env)
    qualify(env, "pairs")
    ab, bc = pair_of(env, "A", "B"), pair_of(env, "B", "C")
    seen = []
    real = rp.refresh_folders
    monkeypatch.setattr(rp, "refresh_folders", lambda conn, st, folders: (seen.append(set(folders)), real(conn, st, folders)))
    calls = []
    real_open = rp.open_proposals
    monkeypatch.setattr(rp, "open_proposals", lambda *a, **k: (calls.append(1), real_open(*a, **k))[1])
    assert bulk(web, env, [ab, bc]).json()["failed"] == []
    assert len(seen) == 1 and {("person", "A"), ("person", "B"), ("person", "C")} <= seen[0]
    assert len(calls) == 1  # the open proposals are worked out once, not after every row
