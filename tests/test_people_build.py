from __future__ import annotations

import pytest

from pmm.cli import main
from pmm.people.build import build
from pmm.people.decisions import record
from tests.people_fixtures import PeopleEnv

NOW = "2026-11-14T10:00:00"
TABLES_1A = ("dup_groups", "dup_members", "framegrab_matches", "framegrab_checked", "video_pair_checks", "batches",
             "move_ops", "created_dirs")


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    yield e
    e.face_store.close()


def world(env):
    """A: person folder of seed 1. B: person, seed 1 plus 3 without faces. C: a mix in a genre folder. D: person folder of seed 2."""
    env.folder("person", "A", [1] * 8)
    env.folder("person", "B", [1] * 5 + [None] * 3)
    env.folder("genre", "C", [1, 2, 3, 4])
    env.folder("person", "D", [2] * 6)


def run(env, **kw):
    return build(env.conn, env.settings, env.face_store, use_gpu=False, note=lambda s: None, now=lambda: NOW, **kw)


def props(env, lane=None):
    q = ("SELECT p.lane, p.sub, fa.root || ':' || fa.rel_dir, fb.root || ':' || fb.rel_dir, p.file_id, p.id"
         " FROM people_proposals p JOIN people_folders fa ON fa.id=p.a_folder_id"
         " LEFT JOIN people_folders fb ON fb.id=p.b_folder_id")
    rows = env.conn.execute(q + (" WHERE p.lane=?" if lane else "") + " ORDER BY p.id", (lane,) if lane else ()).fetchall()
    return [tuple(r) for r in rows]


def test_build_end_to_end_small(env):
    world(env)
    st = run(env)
    pairs = props(env, "pairs")
    assert [(p[0], p[1], {p[2], p[3]}) for p in pairs] == [("pairs", "normal", {"person:A", "person:B"})]
    files = props(env, "files")
    targets = sorted(f[3] for f in files)
    assert len(files) == 2 and targets[0] in ("person:A", "person:B") and targets[1] == "person:D"
    assert st["folders_single"] == 3 and st["folders_mixed"] == 1 and st["folders"] == 4
    assert st["targets"] == 26 and st["proposals_pairs_normal"] == 1
    assert st["faceless_inherited"] == 3  # B is a one-person folder of its own
    assert env.conn.execute("SELECT COUNT(*) FROM people_runs").fetchone()[0] == 1


def test_rebuild_keeps_decisions(env):
    world(env)
    run(env)
    record(env.conn, kind="pair", a=("person", "A"), b=("person", "B"), verdict="same", score=0.7, now=NOW)
    st = run(env)
    assert props(env, "pairs") == []
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0] == 1
    assert st["faceless_inherited"] == 3
    assert env.conn.execute("SELECT COUNT(*) FROM people_runs").fetchone()[0] == 2


def test_few_folder_inherits_only_after_same(env):
    env.folder("person", "A", [1] * 8)
    env.folder("person", "F", [1, 1, None, None])
    assert run(env)["faceless_inherited"] == 0
    record(env.conn, kind="pair", a=("person", "A"), b=("person", "F"), verdict="same", score=0.7, now=NOW)
    assert run(env)["faceless_inherited"] == 2


def test_outsider_leaves_its_folder(env):
    ids = env.folder("person", "A", [1] * 8 + [3])
    env.folder("person", "Z", [3] * 5)
    run(env)
    assert [p[4] for p in props(env, "mix")] == [ids[8]]
    record(env.conn, kind="mix", a=("person", "A"), file_id=ids[8], verdict="outsider", score=0.1, now=NOW)
    run(env)
    assert props(env, "mix") == []
    files = props(env, "files")
    assert [(f[4], f[3]) for f in files] == [(ids[8], "person:Z")]
    member = env.conn.execute("SELECT in_majority FROM people_members WHERE file_id=?", (ids[8],)).fetchone()[0]
    assert member == 0


def test_empty_db_builds_nothing(env):
    st = build(env.conn, env.settings, None, use_gpu=False, note=lambda s: None, now=lambda: NOW)
    assert st["targets"] == 0 and st["faces"] == 0 and props(env) == []
    assert env.conn.execute("SELECT COUNT(*) FROM people_runs").fetchone()[0] == 1


def test_folder_emptied_by_retreat(env):
    env.folder("person", "A", [1] * 8)
    b = env.folder("genre", "B", [1] * 5)
    run(env)
    record(env.conn, kind="pair", a=("person", "A"), b=("genre", "B"), verdict="same", score=0.7, now=NOW)
    env.conn.execute("INSERT INTO batches(id, kind, state) VALUES (1, 'dup_retreat', 'done')")
    for i, fid in enumerate(b):
        env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, state) VALUES (1, ?, ?, 'done')", (i, fid))
    env.conn.commit()
    run(env)
    dirs = {r[0] for r in env.conn.execute("SELECT rel_dir FROM people_folders")}
    assert dirs == {"A"}
    assert env.conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0] == 1


def test_does_not_touch_1a_tables(env):
    world(env)
    env.group([env.add_media("person", "x\\r.jpg")], keep=[env.add_media("person", "x\\k.jpg")])
    before = {t: env.conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES_1A}
    run(env)
    after = {t: env.conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in TABLES_1A}
    assert before == after


def test_proposal_ids_follow_lane_order(env):
    for i in range(4):
        env.folder("person", f"S{i}", [1] * 4)
    env.folder("genre", "M", [1, 2, 3, 4])
    run(env)
    rows = env.conn.execute("SELECT lane, sub, score, id FROM people_proposals ORDER BY id").fetchall()
    lanes = [r[0] for r in rows]
    assert lanes == sorted(lanes, key=("pairs", "files", "mix", "kinds").index)
    normal = [r[2] for r in rows if r[0] == "pairs" and r[1] == "normal"]
    assert normal == sorted(normal, reverse=True) and len(normal) >= 3


def test_cli_prints_counts_only(env, tmp_path, capsys):
    env.folder("person", "秘密の名前", [1] * 8)
    env.folder("genre", "別の名前", [1] * 4)
    env.face_store.close()
    roots = "\n".join(f"[[roots]]\nname = '{r.name}'\npath = '{r.path}'\nkind = '{r.kind}'\n" for r in env.settings.roots)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"data_dir = '{env.settings.data_dir}'\n{roots}", encoding="utf-8")
    env.conn.close()
    assert main(["people", "--config", str(cfg), "--cpu"]) == 0
    out = capsys.readouterr().out
    assert "秘密" not in out and "別の名前" not in out and "f0.jpg" not in out
    assert "pairs" in out and "人物の候補を作り直しました" in out and "[人物 5/5 書き込み]" in out
    assert "人物別の塊: フォルダ 1（混ざっているかも 0）、ファイル 8 件。" in out
    assert "塊に入っていない" not in out


def test_reanalysis_can_delete_faces_after_build(env):
    """1a deletes a file's faces and frames before analysing it again; 1b's tables must not block that."""
    ids = env.folder("person", "A", [1] * 8)
    run(env)
    rep_file = env.conn.execute(
        "SELECT f.file_id FROM people_reps r JOIN faces f ON f.id=r.face_id LIMIT 1").fetchone()[0]
    env.conn.execute("DELETE FROM faces WHERE file_id=?", (rep_file,))
    env.conn.execute("DELETE FROM frames WHERE file_id=?", (rep_file,))
    env.conn.commit()
    assert rep_file in ids


def test_cli_refreshes_files_of_fixed_people(env, tmp_path, capsys):
    from pmm.structure.persons import fix
    env.folder("person", "A", [1] * 4)
    run(env)
    fix(env.conn, ("person", "A"), NOW)
    env.face_store.close()
    roots = "\n".join(f"[[roots]]\nname = '{r.name}'\npath = '{r.path}'\nkind = '{r.kind}'\n" for r in env.settings.roots)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"data_dir = '{env.settings.data_dir}'\n{roots}", encoding="utf-8")
    env.conn.close()
    assert main(["people", "--config", str(cfg), "--cpu"]) == 0
    out = capsys.readouterr().out
    assert "決まった人物のファイル: 4 件" in out and "人物別の塊: フォルダ 1（" in out


def test_person_root_mixed_folder_gets_representatives(env):  # lumps plan 1-2, spec 5.2
    env.folder("person", "M", [1, 1, 1, 2, 2, 3])
    env.folder("genre", "U", [1, 1, 1, 2, 2, 3])
    run(env)
    rows = {(r[0], r[1]): (r[2], r[3]) for r in env.conn.execute(
        "SELECT f.root, f.rel_dir, f.est_kind, (SELECT COUNT(*) FROM people_reps r WHERE r.folder_id=f.id)"
        " FROM people_folders f")}
    assert rows[("person", "M")][0] in ("multi", "mixed") and rows[("person", "M")][1] > 0
    assert rows[("genre", "U")][0] in ("multi", "mixed") and rows[("genre", "U")][1] == 0


# --- lumps plan 1-2: mix-in proposals name the person the file mainly shows ---

def mix_rows(env):
    return {r[0]: (r[1], r[2], r[3]) for r in env.conn.execute(
        "SELECT p.file_id, fb.rel_dir, p.sub, p.lane FROM people_proposals p"
        " LEFT JOIN people_folders fb ON fb.id=p.b_folder_id WHERE p.lane IN ('mix','files')")}


def test_mix_in_with_another_persons_face_names_that_person(env):
    a = env.folder("person", "A", [1] * 6 + [2])
    env.folder("person", "B", [2] * 6)
    run(env)
    assert mix_rows(env)[a[6]] == ("B", "normal", "mix")


def test_mix_in_unlike_everyone_has_no_target(env):
    a = env.folder("person", "A", [1] * 6 + [9])
    env.folder("person", "B", [2] * 6)
    run(env)
    assert mix_rows(env)[a[6]] == (None, "normal", "mix")


def test_two_people_with_the_folder_person_main_is_not_proposed(env):
    from tests.test_structure_members import two_people_file

    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    fid = two_people_file(env, "A", big=100.0, small=30.0, root="person")  # A big, B small
    run(env)
    assert fid not in mix_rows(env)


def test_mixed_looking_person_folder_files_are_proposed_by_main_person(env):
    m = env.folder("person", "M", [1, 1, 1, 2, 2, 3])
    env.folder("person", "B", [2] * 6)
    run(env)
    got = mix_rows(env)
    assert got[m[3]] == ("B", "normal", "mix") and got[m[4]] == ("B", "normal", "mix")
    assert m[0] not in got
    assert all(got[f][2] == "mix" for f in m if f in got)


def test_video_main_person_by_presence(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    vid = env.add_media("person", "A\\clip.mp4", "video", [env.vec(2) for _ in range(8)] + [env.vec(1)])
    run(env)
    assert mix_rows(env)[vid][0] == "B"


def test_outsider_and_kind_fixed_still_go_to_the_files_lane(env):
    a = env.folder("person", "A", [1] * 6 + [2])
    env.folder("person", "B", [2] * 6)
    m = env.folder("person", "M", [1, 2, 2])
    run(env)
    record(env.conn, kind="mix", a=("person", "A"), file_id=a[6], verdict="outsider", score=0.1, now=NOW)
    record(env.conn, kind="kind", a=("person", "M"), verdict="multi", score=None, now=NOW)
    run(env)
    got = mix_rows(env)
    assert got[a[6]][2] == "files" and got[m[1]][2] == "files"


def test_move_proposal_respects_an_earlier_different(env):  # final review, Important 2
    a = env.folder("person", "A", [1] * 6 + [2])
    env.folder("person", "B", [2] * 6)
    run(env)
    record(env.conn, kind="file", a=("person", "B"), file_id=a[6], verdict="different", score=0.8, now=NOW)
    run(env)
    assert mix_rows(env).get(a[6], (None,))[0] != "B"


def test_main_people_are_worked_out_once_per_build(env, monkeypatch):  # final review, Important 3
    import pmm.structure.members as members

    calls = []
    real = members.main_by_vecs
    monkeypatch.setattr(members, "main_by_vecs", lambda *a, **k: calls.append(1) or real(*a, **k))
    for name in ("A", "C", "E"):
        env.folder("person", name, [1] * 5 + [2])
    env.folder("person", "B", [2] * 6)
    run(env)
    assert len(calls) == 1


def test_pre_folders_are_left_to_stage_2_and_3(env):
    env.folder("person", "P", [1] * 4)
    env.folder("unsorted", "X", [1] * 4)
    run(env)
    roots = {r[0] for r in env.conn.execute("SELECT root FROM people_folders")}
    assert roots == {"person"}
    assert env.conn.execute("SELECT COUNT(*) FROM people_proposals").fetchone()[0] == 0
