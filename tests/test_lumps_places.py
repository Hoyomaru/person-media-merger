"""Stage 4: the unknown-person place is nobody's person folder (spec 2026-11-21-lumps-design 5.5)."""
from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import PeopleSettings
from pmm.lumps.assemble import assemble, lump_of, pre_unplaced, unplaced
from pmm.lumps.places import in_unknown_place, unknown_place
from pmm.lumps.pre_fresh import refresh_pre
from pmm.people.pre_people import record_match
from pmm.structure.members import refresh
from pmm.structure.persons import candidates, fix
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def replace_people(settings, **kw):
    return replace(settings, people=replace(settings.people, **kw))


def target(env) -> str:
    return unknown_place(env.settings)[0]


def test_unknown_place_is_under_the_target_root(env):
    assert unknown_place(env.settings) == ("人物", "人物不明")
    assert in_unknown_place(env.settings, "人物", "人物不明/X/a.jpg")
    assert in_unknown_place(env.settings, "人物", "人物不明")
    assert not in_unknown_place(env.settings, "人物", "人物不明2\a.jpg")
    assert not in_unknown_place(env.settings, "person", "人物不明\a.jpg")


def test_no_target_dir_or_no_unknown_dir_means_no_place(env):
    assert unknown_place(replace_people(env.settings, target_dir="")) is None
    assert unknown_place(replace_people(env.settings, unknown_dir="")) is None


@pytest.mark.parametrize("bad", ["..\\x", "\\x", "C:\\x", "/x"])
def test_unknown_dir_must_be_relative(bad):
    with pytest.raises(ValueError):
        PeopleSettings(unknown_dir=bad)


def test_unknown_place_files_are_not_person_folders(env):
    env.folder("person", "P", [1] * 3)
    u = env.folder(target(env), "人物不明\\X", [1] * 3)
    env.build()
    keys = {(r[0], r[1]) for r in env.conn.execute("SELECT root, rel_dir FROM people_folders")}
    assert (target(env), "人物不明\\X") not in keys
    assemble(env.conn, env.settings)
    assert {lump_of(env.conn, f)["dest"] for f in u} == {"unknown"}
    assert {lump_of(env.conn, f)["kind"] for f in u} == {"file"}
    assert all(not in_unknown_place(env.settings, *k) for c in candidates(env.conn) for k in c["folders"])
    assert unplaced(env.conn, env.settings) == [] and pre_unplaced(env.conn, env.settings) == []


def test_an_answer_follows_a_file_into_the_unknown_place(env):
    env.folder("person", "P", [1] * 3)
    u = env.folder(target(env), "人物不明\\X", [1])
    env.build()
    record_match(env.conn, u[0], "same", ("person", "P"), NOW)
    assemble(env.conn, env.settings)
    assert (lump_of(env.conn, u[0])["dest"], lump_of(env.conn, u[0])["person_dir"]) == ("person", "P")
    pid = fix(env.conn, ("person", "P"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert env.conn.execute("SELECT person_id FROM person_files WHERE file_id=?", (u[0],)).fetchone()[0] == pid


def test_partial_refresh_replaces_the_unknown_place_lump(env):
    env.folder("person", "P", [1] * 3)
    u = env.folder(target(env), "人物不明\\X", [1])
    env.build()
    assemble(env.conn, env.settings)
    record_match(env.conn, u[0], "same", ("person", "P"), NOW)
    refresh_pre(env.conn, env.settings, {u[0]})
    assert env.conn.execute("SELECT COUNT(*) FROM lump_files WHERE file_id=?", (u[0],)).fetchone()[0] == 1
    assert lump_of(env.conn, u[0])["person_dir"] == "P"


def test_a_person_folder_refresh_leaves_the_unknown_place_alone(env):
    env.folder("person", "P", [1] * 3)
    u = env.folder(target(env), "人物不明\\X", [1])
    env.build()
    assemble(env.conn, env.settings)
    assemble(env.conn, env.settings, folders={(target(env), "人物不明\\X"), ("person", "P")})
    assert lump_of(env.conn, u[0])["dest"] == "unknown"


def test_a_latin_unknown_dir_matches_in_any_case(env):  # review M-5 of tasks 1-3
    from pmm.lumps.places import unknown_place_ids

    settings = replace_people(env.settings, unknown_dir="Unknown")
    env.settings = settings
    a = env.folder(target(env), "UNKNOWN/X", [1])
    b = env.folder(target(env), "Unknown2/X", [1])
    assert unknown_place_ids(env.conn, settings) == set(a)
    env.build()
    assemble(env.conn, settings)
    assert lump_of(env.conn, a[0])["dest"] == "unknown" and lump_of(env.conn, b[0])["dest"] == "person"
