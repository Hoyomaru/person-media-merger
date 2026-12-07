"""Scene pairs of `pmm pre`: a Pre file and any file in a person or Pre root that look very much alike
(spec 2026-11-23-scene-links-design)."""
from __future__ import annotations

import numpy as np

from pmm import cli
from pmm.lumps.scene import build_scene_pairs, file_scenes
from tests.scene_fixtures import add_scene, alike, env, unit  # noqa: F401  (env is the fixture)
from tests.structure_fixtures import NOW


def new_run(env) -> int:
    rid = env.conn.execute("INSERT INTO pre_runs(created_at, settings_json, stats_json) VALUES (?,?,?)",
                           (NOW, "{}", "{}")).lastrowid
    env.conn.commit()
    return rid


def pairs(env) -> set[tuple[int, int]]:
    return {(r[0], r[1]) for r in env.conn.execute("SELECT file_a, file_b FROM scene_pairs")}


def key(a, b):
    return (min(a, b), max(a, b))


def test_pairs_need_a_pre_side_and_the_ask_line(env):
    p = env.folder("person", "P", [1] * 2)
    q = env.folder("person", "Q", [2])
    x = env.folder("unsorted", "X", [None] * 3)
    base = unit(0)
    add_scene(env, p[0], base)
    add_scene(env, p[1], alike(base, 0.97, 1))
    add_scene(env, q[0], alike(base, 0.97, 2))
    add_scene(env, x[0], alike(base, 0.96, 3))
    add_scene(env, x[1], alike(base, 0.80, 4))  # x[2]: no frames
    n = build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env))
    rows = pairs(env)
    assert all(x[0] in r for r in rows) and key(p[0], x[0]) in rows
    assert not any(x[1] in r or x[2] in r for r in rows) and n == len(rows) and n >= 3
    sims = [s for (s,) in env.conn.execute("SELECT sim FROM scene_pairs")]
    assert all(s >= env.settings.scene.ask and s == round(s, 3) for s in sims)


def test_two_pre_files_make_one_pair(env):
    x = env.folder("unsorted", "X", [None] * 2)
    base = unit(0)
    add_scene(env, x[0], base)
    add_scene(env, x[1], alike(base, 0.95, 1))
    assert build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env)) == 1
    assert pairs(env) == {key(x[0], x[1])}


def test_a_video_counts_by_the_mean_of_its_frames(env):
    v = env.folder("unsorted", "V", [None], kind="video")
    p = env.folder("person", "P", [1])
    base = unit(0)
    # two frames, each 0.80 off in different directions: the mean is far more alike than either frame
    add_scene(env, v[0], alike(base, 0.93, 1), idx=0)
    add_scene(env, v[0], alike(base, 0.93, 2), idx=1)
    add_scene(env, p[0], base)
    ids, vecs = file_scenes(env.conn, env.dino_store, [v[0], p[0]])
    assert ids == [v[0], p[0]] and vecs.shape == (2, 384)
    assert np.allclose(np.linalg.norm(vecs, axis=1), 1, atol=1e-5)
    assert float(vecs[0] @ vecs[1]) >= 0.95
    assert build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env)) == 1
    assert pairs(env) == {key(v[0], p[0])}


def test_decided_duplicates_and_the_unknown_place_make_no_pair(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 3)
    u = env.folder("人物", "人物不明\\U", [None])
    c = env.folder("人物", "C", [3])
    base = unit(0)
    for i, f in enumerate([p[0], x[0], x[1], x[2], u[0], c[0]]):
        add_scene(env, f, alike(base, 0.99, 10 + i))
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact','decided')").lastrowid
    open_gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact','open')").lastrowid
    env.conn.executemany("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,?)",
                         [(gid, p[0], "keep"), (gid, x[0], "retreat"), (open_gid, x[1], "keep"),
                          (open_gid, x[2], "keep")])
    env.conn.commit()
    build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env))
    rows = pairs(env)
    assert key(p[0], x[0]) not in rows  # decided duplicates
    assert key(x[1], x[2]) in rows and key(p[0], x[1]) in rows  # an open group does not stop a pair
    assert not any(u[0] in r for r in rows)  # unknown place
    assert key(c[0], x[1]) in rows  # the same root, outside the unknown place, pairs


def test_a_rebuild_replaces_every_pair(env):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    base = unit(0)
    add_scene(env, p[0], base)
    add_scene(env, x[0], alike(base, 0.97, 1))
    rid = new_run(env)
    build_scene_pairs(env.conn, env.settings, env.dino_store, rid)
    env.conn.execute("UPDATE frames SET dino_shard=NULL, dino_row=NULL WHERE file_id=?", (x[0],))
    env.conn.commit()
    rid2 = new_run(env)
    assert build_scene_pairs(env.conn, env.settings, env.dino_store, rid2) == 0
    assert pairs(env) == set()
    add_scene(env, x[0], alike(base, 0.97, 1))
    build_scene_pairs(env.conn, env.settings, env.dino_store, rid2)
    assert {r[0] for r in env.conn.execute("SELECT run_id FROM scene_pairs")} == {rid2}


def test_no_store_means_no_pairs(env):
    p = env.folder("person", "P", [1])
    rid = new_run(env)
    env.conn.execute("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?, 1, 2, 0.99)", (rid,))
    assert build_scene_pairs(env.conn, env.settings, None, rid) == 0
    assert pairs(env) == set() and p


def test_cmd_pre_without_dino_features_says_so(env, monkeypatch, capsys):
    env.folder("unsorted", "X", [None])
    env.conn.commit()
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    env.dino_store.close()
    import shutil

    shutil.rmtree(env.settings.data_dir / "features" / "dino")
    assert cli._cmd_pre("x.toml") == 0
    out = capsys.readouterr().out
    assert "シーンの特徴がないので、シーンの組は作りませんでした" in out
    assert env.conn.execute("SELECT COUNT(*) FROM scene_pairs").fetchone()[0] == 0


def test_cmd_pre_reports_the_pairs(env, monkeypatch, capsys):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    base = unit(0)
    add_scene(env, p[0], base)
    add_scene(env, x[0], alike(base, 0.97, 1))
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    assert cli._cmd_pre("x.toml") == 0
    assert "シーンの組 1 組" in capsys.readouterr().out


def test_cmd_pre_shows_the_scene_pairs_as_their_own_phase(env, monkeypatch, capsys):  # M-3
    import re

    from pmm import progress as pg
    from tests.test_cli_progress import Recorder

    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None])
    base = unit(0)
    add_scene(env, p[0], base)
    add_scene(env, x[0], alike(base, 0.97, 1))
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    rec = Recorder()
    with pg.use(rec):
        assert cli._cmd_pre("x.toml") == 0
    assert rec.phases() == ["Pre の顔のまとめ", "シーンの組", "Pre の照合", "塊の組み立て"]
    assert re.search(r"シーンの組 1 組（[0-9.,]+ 秒）", capsys.readouterr().out)


def test_blocks_do_not_change_the_pairs(env, monkeypatch):
    p = env.folder("person", "P", [1])
    x = env.folder("unsorted", "X", [None] * 5)
    base = unit(0)
    add_scene(env, p[0], alike(base, 0.99, 1))
    for i, f in enumerate(x):
        add_scene(env, f, alike(base, 0.99, 20 + i))
    build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env))
    whole = {(r[0], r[1], r[2]) for r in env.conn.execute("SELECT file_a, file_b, sim FROM scene_pairs")}
    monkeypatch.setattr("pmm.lumps.scene.BLOCK", 2)
    build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env))
    blocked = {(r[0], r[1], r[2]) for r in env.conn.execute("SELECT file_a, file_b, sim FROM scene_pairs")}
    assert whole and blocked == whole


def test_a_stored_likeness_never_rounds_up_over_a_line(env):
    """Stored with 3 decimals and compared with [scene] auto / check later: 0.9496 rounded to 0.950 crossed
    auto = 0.95 and the file got a destination without being asked. Cut down, never rounded up."""
    x = env.folder("unsorted", "X", [None] * 2)
    base = unit(0)
    add_scene(env, x[0], base)
    add_scene(env, x[1], alike(base, 0.9496, 1))
    build_scene_pairs(env.conn, env.settings, env.dino_store, new_run(env))
    (s,) = env.conn.execute("SELECT sim FROM scene_pairs").fetchone()
    raw = float(np.dot(*file_scenes(env.conn, env.dino_store, [x[0], x[1]])[1]))
    assert s <= raw and s == round(s, 3) and raw - s < 0.001


def test_cut_to_3_decimals():
    import numpy as np

    from pmm.lumps.scene import _cut3

    assert _cut3(0.9496) == 0.949 and _cut3(0.9504) == 0.95 and _cut3(0.95) == 0.95
    assert _cut3(float(np.float32(0.9))) == 0.9  # 0.89999997: a line reached in float32 stays reached
