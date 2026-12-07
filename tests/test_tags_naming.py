"""Stage 1c-2 (spec 6): look tags in person folder names, frozen when a person first goes into a category plan."""
from __future__ import annotations

import json
import os
from dataclasses import replace

import pytest

from pmm.config import WebSettings
from pmm.move.executor import execute_batch
from pmm.move.person_plan import PlanBlocked, compute_person_plan, plan_person_move
from pmm.move.undo import undo_batch
from pmm.tags.naming import align, drop, folder_name, freeze, has_tag_run, live_name_tags, name_tags_of
from tests.structure_fixtures import StructureEnv
from tests.test_move import FakeSnapshot
from tests.test_person_move import ready, row

N = 2


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.settings = replace(e.settings, web=WebSettings(port=8765))
    yield e
    e.face_store.close()


LOOK = [("blond", "金髪", 0.9), ("glasses", "眼鏡", 0.7), ("smile", "笑顔", 0.5)]


def tag_run(env, pid, look=LOOK, extra=()):
    """A finished pmm tags run that left these look tags (id, display name, value) on the person."""
    env.conn.execute("DELETE FROM unit_tags")
    env.conn.executemany("INSERT INTO unit_tags(person_id, tag_id, kind, value, in_name, name) VALUES (?,?,'look',?,1,?)",
                         [(pid, i, v, n) for i, n, v in look])
    env.conn.executemany("INSERT INTO unit_tags(person_id, tag_id, kind, value, in_name, name) VALUES (?,?,?,?,?,?)",
                         [(pid, *e) for e in extra])
    env.conn.execute("INSERT INTO tag_runs(created_at, model, vocab_fp) VALUES ('2026-11-16T10:00:00', 'siglip2', 'x')")
    env.conn.commit()


def stored(env, pid):
    v = env.conn.execute("SELECT name_tags FROM persons WHERE id=?", (pid,)).fetchone()[0]
    return None if v is None else json.loads(v)


def person(env, pid):
    return env.conn.execute("SELECT * FROM persons WHERE id=?", (pid,)).fetchone()


def dst_dirs(env, bid):
    return {os.path.basename(os.path.dirname(r[0])) for r in
            env.conn.execute("SELECT dst FROM move_ops WHERE batch_id=? AND state='planned'", (bid,))}


FROZEN = [{"id": "blond", "name": "金髪"}, {"id": "glasses", "name": "眼鏡"}]


def test_live_name_tags_and_name_tags_of(env):
    ids, cat, pid = ready(env)
    assert not has_tag_run(env.conn) and live_name_tags(env.conn, pid, N) == []
    tag_run(env, pid, extra=[("beach", "scene", 0.99, 0, "海"), ("hat", "look", 0.95, 0, "帽子")])
    assert has_tag_run(env.conn)
    assert live_name_tags(env.conn, pid, N) == FROZEN  # look, in_name only, highest first
    assert live_name_tags(env.conn, pid, 0) == []
    assert len(live_name_tags(env.conn, pid, 6)) == 3
    assert name_tags_of(env.conn, pid, N) == FROZEN  # NULL: the live ones
    env.conn.execute("UPDATE persons SET name_tags='[]' WHERE id=?", (pid,))
    assert name_tags_of(env.conn, pid, N) == [] and folder_name(env.conn, person(env, pid), N) == "P00001_佐藤"
    env.conn.execute("UPDATE persons SET name_tags=? WHERE id=?",
                     (json.dumps([{"id": "x", "name": "前の名"}], ensure_ascii=False), pid))
    assert folder_name(env.conn, person(env, pid), N) == "P00001_佐藤_前の名"


def test_freeze_on_first_category_plan(env):
    ids, cat, pid = ready(env)
    tag_run(env, pid)
    assert stored(env, pid) is None
    bid = plan_person_move(env.conn, env.settings, [cat])
    assert stored(env, pid) == FROZEN
    assert dst_dirs(env, bid) == {"P00001_佐藤_金髪_眼鏡"}


def test_freeze_skips_decided_and_single_people(env):
    ids, cat, pid = ready(env)
    tag_run(env, pid)
    env.conn.execute("UPDATE persons SET single=1 WHERE id=?", (pid,))
    assert freeze(env.conn, [pid], N) == 0 and stored(env, pid) is None
    env.conn.execute("UPDATE persons SET single=0, name_tags='[]' WHERE id=?", (pid,))
    assert freeze(env.conn, [pid], N) == 0 and stored(env, pid) == []
    env.conn.execute("UPDATE persons SET name_tags=NULL WHERE id=?", (pid,))
    assert freeze(env.conn, [pid], N) == 1 and stored(env, pid) == FROZEN


def test_no_freeze_without_tag_run(env, make_web_client):
    ids, cat, pid = ready(env)
    assert freeze(env.conn, [pid], N) == 0
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    r = web.get(f"/moves/preview?kind=person_move&cats={cat}")
    assert "タグは未計算のため名前に入りません" in r.text
    bid = plan_person_move(env.conn, env.settings, [cat])
    assert stored(env, pid) is None
    assert dst_dirs(env, bid) == {"P00001_佐藤"}


def test_preview_without_hint_after_tag_run(env, make_web_client):
    ids, cat, pid = ready(env)
    tag_run(env, pid)
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    r = web.get(f"/moves/preview?kind=person_move&cats={cat}")
    assert "タグは未計算" not in r.text and "P00001_佐藤_金髪_眼鏡" in r.text
    assert stored(env, pid) is None  # the preview writes nothing


def moved_with_tags(env):
    ids, cat, pid = ready(env)
    tag_run(env, pid)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤_金髪_眼鏡", "f0.jpg"))
    return ids, cat, pid


def test_frozen_name_ignores_new_tags(env):
    ids, cat, pid = moved_with_tags(env)
    tag_run(env, pid, look=[("black", "黒髪", 0.99), ("short", "ショート", 0.98)])
    ops, renames = compute_person_plan(env.conn, env.settings, [cat])
    assert renames == [] and [o for o in ops if o.state == "planned"] == []
    with pytest.raises(PlanBlocked):
        plan_person_move(env.conn, env.settings, [cat])
    assert stored(env, pid) == FROZEN


def test_frozen_name_survives_vocab_change(env):
    ids, cat, pid = moved_with_tags(env)
    # "glasses" left the vocabulary, "blond" now shows as ブロンド
    tag_run(env, pid, look=[("blond", "ブロンド", 0.9), ("smile", "笑顔", 0.5)])
    ops, renames = compute_person_plan(env.conn, env.settings, [cat])
    assert renames == [] and [o for o in ops if o.state == "planned"] == []
    assert folder_name(env.conn, person(env, pid), N) == "P00001_佐藤_金髪_眼鏡"


def test_align_renames_placed_person(env):
    ids, cat, pid = moved_with_tags(env)
    tag_run(env, pid, look=[("black", "黒髪", 0.99), ("blond", "金髪", 0.9)])
    align(env.conn, [pid], N)
    env.conn.commit()
    assert stored(env, pid) == [{"id": "black", "name": "黒髪"}, {"id": "blond", "name": "金髪"}]
    bid = plan_person_move(env.conn, env.settings, [cat])
    assert env.conn.execute("SELECT COUNT(*) FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()[0] == 1
    assert env.conn.execute("SELECT COUNT(*) FROM move_ops WHERE batch_id=? AND state='planned'", (bid,)).fetchone()[0] == 0
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert (env.target / "A" / "P00001_佐藤_黒髪_金髪" / "f0.jpg").is_file()
    assert not (env.target / "A" / "P00001_佐藤_金髪_眼鏡").exists()
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤_黒髪_金髪", "f0.jpg"))
    undo_batch(env.conn, env.settings, bid)
    assert (env.target / "A" / "P00001_佐藤_金髪_眼鏡" / "f0.jpg").is_file()
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤_金髪_眼鏡", "f0.jpg"))
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (bid,)).fetchone()[0] == "undone"


def test_align_writes_live_even_when_empty(env):
    ids, cat, pid = ready(env)
    align(env.conn, [pid], N)
    assert stored(env, pid) == []  # no tags yet: decided none


def test_drop_one_name_tag(env):
    ids, cat, pid = ready(env)
    tag_run(env, pid)
    drop(env.conn, pid, "blond", N)  # NULL: drops from the live ones and decides
    assert stored(env, pid) == [{"id": "glasses", "name": "眼鏡"}]
    drop(env.conn, pid, "nothing", N)
    assert stored(env, pid) == [{"id": "glasses", "name": "眼鏡"}]
    drop(env.conn, pid, "glasses", N)
    assert stored(env, pid) == []
    assert folder_name(env.conn, person(env, pid), N) == "P00001_佐藤"


def test_placed_before_v8_keeps_name(env):
    ids, cat, pid = ready(env)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    env.conn.execute("UPDATE persons SET name_tags='[]' WHERE id=?", (pid,))  # as the migration to 8 leaves it
    env.conn.commit()
    tag_run(env, pid)
    ops, renames = compute_person_plan(env.conn, env.settings, [cat])
    assert renames == [] and [o for o in ops if o.state == "planned"] == []
    with pytest.raises(PlanBlocked):
        plan_person_move(env.conn, env.settings, [cat])
    assert stored(env, pid) == []
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))


def test_search_table_fingerprint_follows_name_tags_and_tag_runs(env):
    from pmm.search.index import _latest_run
    ids, cat, pid = ready(env)
    before = _latest_run(env.conn)
    tag_run(env, pid)
    after_run = _latest_run(env.conn)
    assert after_run != before
    align(env.conn, [pid], N)
    env.conn.commit()
    assert _latest_run(env.conn) != after_run


def test_placed_without_tag_run_never_gets_tags_by_itself(env, make_web_client):
    ids, cat, pid = ready(env)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    assert stored(env, pid) is None  # placed while no tag run existed
    tag_run(env, pid)
    assert name_tags_of(env.conn, pid, N) == [] and folder_name(env.conn, person(env, pid), N) == "P00001_佐藤"
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    r = web.get(f"/moves/preview?kind=person_move&cats={cat}")
    assert "P00001_佐藤_金髪" not in r.text and "付け替え" not in r.text
    ops, renames = compute_person_plan(env.conn, env.settings, [cat])
    assert renames == []
    with pytest.raises(PlanBlocked):  # nothing to move, and no rename
        plan_person_move(env.conn, env.settings, [cat])
    assert freeze(env.conn, [pid], N) == 1 and stored(env, pid) == []
    env.conn.commit()
    align(env.conn, [pid], N)  # the owner's action still puts the tags in
    env.conn.commit()
    bid = plan_person_move(env.conn, env.settings, [cat])
    (dst,) = env.conn.execute("SELECT dst FROM dir_ops WHERE batch_id=?", (bid,)).fetchone()
    assert os.path.basename(dst) == "P00001_佐藤_金髪_眼鏡"


def test_placed_null_frozen_to_empty_even_without_tag_run(env):
    ids, cat, pid = ready(env)
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    assert not has_tag_run(env.conn)
    assert freeze(env.conn, [pid], N) == 1 and stored(env, pid) == []


def test_folder_names_read_together_match_one_by_one(env):
    """The structure page reads every person's name at once (folder_names): the same names as folder_name, for a
    person with decided tags, one with live tags, one placed without decided tags, and one merged into a placed one."""
    from pmm.tags.naming import folder_names, name_tags_many

    ids, cat, pid = ready(env)
    tag_run(env, pid)
    now = "2026-12-04T00:00:00"
    env.conn.executemany("INSERT INTO persons(id, number, memo, created_at, name_tags, merged_into) VALUES (?,?,?,?,?,?)",
                         [(901, 901, "決めた", now, json.dumps(FROZEN, ensure_ascii=False), None),
                          (902, 902, "置いた", now, None, None),
                          (903, 903, "まとめられた", now, None, 902)])
    env.conn.execute("INSERT INTO unit_tags(person_id, tag_id, kind, value, in_name, name) VALUES (902,'x','look',1,1,'X')")
    env.conn.execute("INSERT INTO unit_tags(person_id, tag_id, kind, value, in_name, name) VALUES (903,'y','look',1,1,'Y')")
    bid = env.conn.execute("INSERT INTO batches(kind, state, created_at) VALUES ('person_move', 'done', ?)", (now,)).lastrowid
    env.conn.execute("INSERT INTO placed(person_id, path, batch_id) VALUES (903, 'x', ?)", (bid,))
    env.conn.commit()
    people = env.conn.execute("SELECT * FROM persons").fetchall()
    for n in (0, 1, N):
        assert folder_names(env.conn, people, n) == {p["id"]: folder_name(env.conn, p, n) for p in people}
        assert name_tags_many(env.conn, [p["id"] for p in people], n) == {
            p["id"]: name_tags_of(env.conn, p["id"], n) for p in people}
    assert name_tags_many(env.conn, [902], N) == {902: []}  # placed through the one merged into it: no live tags
