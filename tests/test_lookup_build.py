"""Spec 2026-11-23-pre-lookup 5.1: pmm lookup finds, for each Pre file, the people of the person roots."""
from __future__ import annotations

import pytest

from pmm.lookup.build import build_lookup, person_folder_of
from pmm.people.decisions import Persons
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def rows(env, fid):
    return [tuple(r) for r in env.conn.execute(
        "SELECT person_root, person_dir, score FROM lookup_files WHERE file_id=? ORDER BY rank", (fid,))]


def run(env):
    return build_lookup(env.conn, env.settings, env.face_store, now=lambda: NOW, use_gpu=False)


def test_pre_file_finds_its_person(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.build()
    (f,) = env.folder("unsorted", "X", [2])
    st = run(env)
    got = rows(env, f)
    assert got[0][:2] == ("person", "B") and got[0][2] >= 0.6
    assert st["pre_files"] == 1 and st["files_with_rows"] == 1


def test_folders_of_one_person_are_one_person(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "A2", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.build()
    env.conn.execute("INSERT OR REPLACE INTO people_decisions(kind, a_root, a_dir, b_root, b_dir, verdict, decided_at)"
                     " VALUES ('pair', 'person', 'A', 'person', 'A2', 'same', ?)", (NOW,))
    env.conn.commit()
    (f,) = env.folder("unsorted", "X", [1])
    run(env)
    got = rows(env, f)
    key = Persons.load(env.conn).person_of(("person", "A2"))
    assert got[0][:2] == key
    assert len({r[:2] for r in got}) == len(got)


def test_reference_leaves_out_files_outside_people_folders_and_retreated(env):
    env.folder("person", "A", [1] * 4)
    env.build()
    loose = env.folder("person", "Z", [5] * 3)  # after build: not in people_folders
    gone = env.folder("person", r"A\more", [6] * 2)  # in A (by its path), but decided to be retreated
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'decided')").lastrowid
    for f in gone:
        env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?, ?, 'retreat')", (gid, f))
    env.conn.commit()
    p5, p6 = env.folder("unsorted", "X", [5, 6])
    run(env)
    assert all(r[1] != "Z" for r in rows(env, p5))
    assert all(r[2] < 0.6 for r in rows(env, p6))
    assert loose


def test_rebuild_replaces_rows(env):
    env.folder("person", "A", [1] * 4)
    env.build()
    (f,) = env.folder("unsorted", "X", [1])
    run(env)
    run(env)
    assert env.conn.execute("SELECT count(*) FROM lookup_files WHERE file_id=? AND rank=0", (f,)).fetchone()[0] == 1
    assert env.conn.execute("SELECT count(*) FROM lookup_runs").fetchone()[0] == 2


def test_no_face_store(env):
    env.folder("unsorted", "X", [1])
    build_lookup(env.conn, env.settings, None, now=lambda: NOW, use_gpu=False)
    assert env.conn.execute("SELECT count(*) FROM lookup_files").fetchone()[0] == 0
    assert env.conn.execute("SELECT count(*) FROM lookup_runs").fetchone()[0] == 1


def test_person_folder_of_takes_the_longest_folder(env):
    env.folder("person", "A", [1] * 3)
    env.folder("person", r"A\sub", [1] * 3)
    env.build()
    of = person_folder_of(env.conn, env.settings)
    assert of("person", r"A\sub\x.jpg") == ("person", r"A\sub")
    assert of("person", r"A\x.jpg") == ("person", "A")
    assert of("person", r"Q\x.jpg") is None


def test_face_ids_are_kept(env):
    env.folder("person", "A", [1] * 4)
    env.build()
    (f,) = env.folder("unsorted", "X", [1])
    run(env)
    q, r = env.conn.execute("SELECT q_face_id, ref_face_id FROM lookup_files WHERE file_id=? AND rank=0", (f,)).fetchone()
    assert env.conn.execute("SELECT file_id FROM faces WHERE id=?", (q,)).fetchone()[0] == f
    ref_file = env.conn.execute("SELECT f.root, f.rel_path FROM faces x JOIN files f ON f.id=x.file_id WHERE x.id=?",
                                (r,)).fetchone()
    assert ref_file[0] == "person" and ref_file[1].replace("/", "\\").startswith("A\\")
