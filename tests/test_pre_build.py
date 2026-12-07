"""Stage 2: pmm pre groups Pre faces across folders into candidates the owner approves in B (spec 5.2)."""
from __future__ import annotations

import pytest

from pmm.people.pre import build_pre
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def build(env):
    return build_pre(env.conn, env.settings, env.face_store, now=lambda: NOW)


def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def cand(env):
    """anchor file -> (approved, sorted open files)"""
    out = {}
    for cid, anchor, approved in env.conn.execute("SELECT id, anchor_file_id, approved FROM pre_candidates"):
        files = sorted(r[0] for r in env.conn.execute("SELECT file_id FROM pre_candidate_files WHERE candidate_id=?", (cid,)))
        out[anchor] = (approved, files)
    return out


def test_files_of_one_person_across_folders_make_one_candidate(env):
    a = env.folder("unsorted", "X", [1] * 3 + [2] * 3)
    b = env.folder("unsorted", "Y", [1] * 3)
    st = build(env)
    groups = sorted(files for _, files in cand(env).values())
    assert sorted(a[:3] + b) in groups and sorted(a[3:]) in groups and st["candidates"] == 2
    assert st["open_files"] == 9 and st["candidates_more"] == 0


def test_anchor_is_one_of_the_open_files(env):
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    (anchor, (approved, files)), = cand(env).items()
    assert anchor in a and approved == 0 and files == sorted(a)


def test_a_lone_file_is_not_asked(env):
    a = env.folder("unsorted", "X", [1] * 3 + [9])
    build(env)
    assert all(a[3] not in files for _, files in cand(env).values())


def test_approved_group_grows_with_these_too(env):  # Review Focus 1
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    anchor = next(iter(cand(env)))
    for f in a:
        link(env, f, anchor, "same")
    assert build(env)["candidates"] == 0  # nothing open
    later = env.folder("unsorted", "Y", [1] * 2)
    st = build(env)
    assert cand(env) == {anchor: (1, sorted(later))} and st["candidates_more"] == 1


def test_one_new_file_for_an_approved_group_is_asked(env):
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    anchor = next(iter(cand(env)))
    for f in a:
        link(env, f, anchor, "same")
    later = env.folder("unsorted", "Y", [1])
    build(env)
    assert cand(env) == {anchor: (1, later)}


def test_different_is_not_asked_again_with_that_anchor(env):  # Review Focus 2
    a = env.folder("unsorted", "X", [1] * 4)
    build(env)
    anchor = next(iter(cand(env)))
    link(env, a[3], anchor, "different")
    build(env)
    assert a[3] not in cand(env)[anchor][1]


def test_two_main_people_and_borderline_are_marked(env):  # Review Focus 3
    from tests.test_structure_members import two_people_file

    env.folder("unsorted", "X", [1] * 4)
    env.folder("unsorted", "Y", [2] * 4)
    both = two_people_file(env, "Z", big=100.0, small=97.5, root="unsorted")
    edge = two_people_file(env, "W", big=100.0, small=74.2, root="unsorted")  # one two.jpg per folder
    st = build(env)
    marks = dict(env.conn.execute("SELECT file_id, mark FROM pre_file_marks"))
    assert marks[both] == "combo" and marks[edge] == "pending" and st["combo"] == 1 and st["pending"] == 1
    assert all(both not in f and edge not in f for _, f in cand(env).values())


def test_person_root_files_are_not_used(env):
    env.folder("person", "P", [1] * 4)
    env.folder("unsorted", "X", [1] * 3)
    build(env)
    person_files = {r[0] for r in env.conn.execute("SELECT id FROM files WHERE root='person'")}
    assert all(not set(f) & person_files for _, f in cand(env).values())


def test_rebuild_replaces_candidates_and_keeps_answers(env):
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    link(env, a[0], a[0], "different")
    build(env)
    runs = env.conn.execute("SELECT COUNT(*) FROM pre_runs").fetchone()[0]
    latest = env.conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]
    assert runs == 2 and {r[0] for r in env.conn.execute("SELECT run_id FROM pre_candidates")} <= {latest}
    assert env.conn.execute("SELECT COUNT(*) FROM pre_links").fetchone()[0] == 1


def test_no_pre_faces(env):
    env.folder("unsorted", "X", [None, None])
    st = build(env)
    assert st["candidates"] == 0 and st["faces"] == 0 and cand(env) == {}


def test_pmm_pre_prints_counts_only(env, monkeypatch, capsys):
    from pmm import cli

    env.folder("unsorted", "secret_folder", [1] * 3)
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    assert cli.main(["pre", "--config", "c.toml"]) == 0
    out = capsys.readouterr().out
    assert "確認する問い 1（タイル 1、" in out and "ファイル 3 件" in out and "secret" not in out


# spec 2026-11-23-pre-tiles 5.1: the asks grouped into questions of tiles


def build_joining(env, join=-1.0, max_tiles=60):
    """The fixture's people are about 0 alike: a join below that puts every group in one question."""
    from dataclasses import replace

    s = replace(env.settings, pre=replace(env.settings.pre, ask_join=join, ask_max_tiles=max_tiles))
    return build_pre(env.conn, s, env.face_store, now=lambda: NOW)


def questions(env):
    """[(anchor, [(tile anchor, rep, rank, sorted files)])] of the latest run, biggest first."""
    out = []
    for qid, anchor, n_tiles, n_files in env.conn.execute(
            "SELECT id, anchor_file_id, n_tiles, n_files FROM pre_questions ORDER BY n_files DESC, id"):
        tiles = []
        for cid, ta, rep, rank in env.conn.execute("SELECT id, anchor_file_id, rep_file_id, tile_rank FROM pre_candidates"
                                                   " WHERE question_id=? ORDER BY tile_rank", (qid,)):
            files = sorted(r[0] for r in env.conn.execute(
                "SELECT file_id FROM pre_candidate_files WHERE candidate_id=?", (cid,)))
            tiles.append((ta, rep, rank, files))
        assert n_tiles == len(tiles) and n_files == sum(len(t[3]) for t in tiles)
        out.append((anchor, tiles))
    return out


def test_every_ask_is_a_tile_of_a_question(env):
    env.folder("unsorted", "X", [1] * 3 + [2] * 3)
    env.folder("unsorted", "Y", [1] * 3)
    st = build(env)
    qs = questions(env)
    assert st["questions"] == 2 and st["tiles"] == 2 == st["candidates"] and len(qs) == 2
    assert env.conn.execute("SELECT COUNT(*) FROM pre_candidates WHERE question_id IS NULL").fetchone()[0] == 0
    for anchor, tiles in qs:
        (ta, rep, rank, files), = tiles
        assert ta == anchor and rank == 0 and rep in files


def test_alike_groups_are_one_question_the_biggest_tile_first(env):
    a = env.folder("unsorted", "X", [1] * 4)
    b = env.folder("unsorted", "Y", [2] * 2)
    st = build_joining(env)
    (anchor, tiles), = questions(env)
    assert st["questions"] == 1 and st["tiles"] == 2 and anchor in a
    assert [(t[2], t[3]) for t in tiles] == [(0, sorted(a)), (1, sorted(b))]
    assert tiles[1][1] in b  # the representative is one of the tile's open files


def test_a_lone_file_joins_a_bigger_group(env):
    a = env.folder("unsorted", "X", [1] * 3 + [9])
    st = build_joining(env)
    (anchor, tiles), = questions(env)
    assert [t[3] for t in tiles] == [sorted(a[:3]), [a[3]]] and st["open_files"] == 4


def test_an_unchecked_tile_is_not_asked_with_that_anchor_again(env):  # Review Focus 2
    a = env.folder("unsorted", "X", [1] * 4)
    b = env.folder("unsorted", "Y", [2] * 2)
    build_joining(env)
    (anchor, _), = questions(env)
    for f in a:
        link(env, f, anchor, "same")
    for f in b:
        link(env, f, anchor, "different")
    later = env.folder("unsorted", "Z", [1])
    build_joining(env)
    qs = questions(env)
    with_anchor = next(t for q, t in qs if q == anchor)
    assert [t[3] for t in with_anchor] == [later]  # the approved person asked "these too?" around the same anchor
    assert any(sorted(b) == t[3] for q, ts in qs if q != anchor for t in ts)


def test_a_big_question_is_split(env):
    for i in range(5):
        env.folder("unsorted", f"P{i}", [10 + i] * 2)
    st = build_joining(env, max_tiles=2)
    qs = questions(env)
    assert all(len(t) <= 2 for _, t in qs) and st["tiles"] == 5 == sum(len(t) for _, t in qs)


# final review of the pre-tiles branch


def tile_files(env):
    return [sorted(r[0] for r in env.conn.execute("SELECT file_id FROM pre_candidate_files WHERE candidate_id=?", (cid,)))
            for (cid,) in env.conn.execute("SELECT id FROM pre_candidates").fetchall()]


def test_a_rejected_groups_new_file_is_its_own_tile(env):  # review, Important 1
    a = env.folder("unsorted", "X", [1] * 3)
    b = env.folder("unsorted", "Y", [2] * 2)
    build_joining(env)
    (anchor, _), = questions(env)
    for f in a:
        link(env, f, anchor, "same")
    for f in b:
        link(env, f, anchor, "different")
    w = env.folder("unsorted", "W", [1])  # A's group grows
    z = env.folder("unsorted", "Z", [2])  # so does the rejected group
    build_joining(env)
    tiles = tile_files(env)
    assert [w[0]] in tiles and [z[0]] in tiles  # never two groups under one representative
    assert sorted(b) in tiles


def test_all_different_on_an_unapproved_question_leaves_the_other_groups_asked(env):  # review, Important 2
    a = env.folder("unsorted", "X", [1] * 3)
    b = env.folder("unsorted", "Y", [2] * 2)
    build_joining(env)
    (anchor, _), = questions(env)
    for f in a + b:  # X: every tile "different"
        link(env, f, anchor, "different")
    build_joining(env)
    assert sorted(b) in tile_files(env)  # Y is asked again, around its own anchor


def test_an_approved_person_without_open_files_anchors_a_question(env):  # review, Important 3 (spec 5.1)
    a = env.folder("unsorted", "X", [1] * 3)
    build(env)
    anchor = next(iter(cand(env)))
    for f in a:
        link(env, f, anchor, "same")
    b = env.folder("unsorted", "Y", [2] * 2)
    st = build_joining(env)
    (q_anchor, tiles), = questions(env)
    assert q_anchor == anchor and [t[3] for t in tiles] == [sorted(b)] and st["questions"] == 1
