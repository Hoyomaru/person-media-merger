"""The units that get tags: numbered people, people without a number, one-folder candidates."""
from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.config import TagsSettings
from pmm.structure.members import refresh
from pmm.structure.persons import assign_keys, merge
from pmm.structure.tree import create
from pmm.tags.units import tag_units
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.world()
    yield e
    e.face_store.close()


def settings(env, **kw):
    return replace(env.settings, tags=replace(TagsSettings(), **kw))


def by_key(units):
    return {u.key: u for u in units}


def file_ids(env, root, rel_dir):
    return {r[0] for r in env.conn.execute("SELECT id FROM files WHERE root=? AND rel_path LIKE ?", (root, rel_dir + "\\%"))}


def fix_ac(env):
    cat = create(env.conn, "c", None)
    ids = assign_keys(env.conn, [("person", "A"), ("person", "C")], cat, NOW)
    refresh(env.conn, env.face_store, env.settings)
    return ids


def test_unit_per_numbered_and_unnumbered_person(env):
    a, c = fix_ac(env)
    units = tag_units(env.conn, settings(env))
    keys = by_key(units)
    assert set(keys) == {("person", "A"), ("person", "C"), ("person", "E"), ("person", "B")}
    assert keys[("person", "A")].person_id == a and keys[("person", "C")].person_id == c
    assert keys[("person", "E")].person_id is None and keys[("person", "B")].person_id is None  # one-folder candidates
    assert keys[("person", "A")].folders == [("person", "A")]
    assert file_ids(env, "person", "A") <= set(keys[("person", "A")].files)  # faceless file included
    assert set(keys[("person", "B")].files) == file_ids(env, "person", "B")


def test_unnumbered_files_are_majority_or_faceless(env):
    key = ("person", "E")
    fid = next(iter(file_ids(env, "person", "E")))
    env.conn.execute("UPDATE people_members SET in_majority=0 WHERE file_id=?", (fid,))
    env.conn.commit()
    unit = by_key(tag_units(env.conn, settings(env)))[key]
    assert set(unit.files) == file_ids(env, "person", "E") - {fid}


def test_merged_person_and_combo_files_are_left_out(env):
    a, c = fix_ac(env)
    keep = merge(env.conn, a, c)
    gone = c if keep == a else a
    extra = env.add_media("genre", "x\\combo.jpg", "image", [env.vec(1)])
    cid = env.conn.execute("INSERT INTO combos(persons) VALUES ('[1,2]')").lastrowid
    env.conn.execute("INSERT INTO person_files(file_id, person_id, combo_id, reason) VALUES (?,?,?,'combo')",
                     (extra, keep, cid))
    env.conn.commit()
    units = tag_units(env.conn, settings(env))
    assert [u.person_id for u in units if u.person_id is not None] == [keep]
    assert gone not in [u.person_id for u in units]
    u = next(u for u in units if u.person_id == keep)
    assert sorted(u.folders) == [("person", "A"), ("person", "C")]
    assert extra not in u.files


def test_reps_come_from_different_files_best_quality_first(env):
    fix_ac(env)
    key = ("person", "A")
    reps = [r[0] for r in env.conn.execute(
        "SELECT r.face_id FROM people_reps r JOIN people_folders pf ON pf.id=r.folder_id WHERE pf.rel_dir='A'")]
    assert len(reps) >= 3
    # a second face in the file of the first rep: the file must count once
    f0 = env.conn.execute("SELECT file_id FROM faces WHERE id=?", (reps[0],)).fetchone()[0]
    twin = env.add_face(f0, env.vec(1), idx=1, px=999.0)
    env.conn.execute("INSERT INTO people_reps(folder_id, face_id) SELECT folder_id, ? FROM people_reps WHERE face_id=?",
                     (twin, reps[0]))
    for i, face in enumerate(reps):  # quality order: the later the face, the smaller it is
        env.conn.execute("UPDATE faces SET face_px=? WHERE id=?", (100.0 - i, face))
    env.conn.commit()
    unit = by_key(tag_units(env.conn, settings(env, look_reps=3)))[key]
    assert len(unit.rep_faces) == 3
    files = [env.conn.execute("SELECT file_id FROM faces WHERE id=?", (f,)).fetchone()[0] for f in unit.rep_faces]
    assert len(set(files)) == 3
    assert unit.rep_faces[0] == twin  # px 999 first (it stands for its file)
    px = [env.conn.execute("SELECT face_px FROM faces WHERE id=?", (f,)).fetchone()[0] for f in unit.rep_faces]
    assert px == sorted(px, reverse=True)
    assert len(by_key(tag_units(env.conn, settings(env, look_reps=1)))[key].rep_faces) == 1


def test_single_person_reps_are_its_own_file(tmp_path):
    from tests.test_single_people import make_single
    e = StructureEnv(tmp_path)
    try:
        s, pid = make_single(e)
        other = e.add_media("person", "S\\other.jpg", "image", [e.vec(9)], px=900.0)  # a stranger in the same folder
        stranger = e.conn.execute("SELECT id FROM faces WHERE file_id=?", (other,)).fetchone()[0]
        folder = e.conn.execute("SELECT id FROM people_folders WHERE rel_dir='S'").fetchone()[0]
        e.conn.execute("INSERT INTO people_reps(folder_id, face_id) VALUES (?,?)", (folder, stranger))
        e.conn.commit()
        units = [u for u in tag_units(e.conn, settings(e)) if u.person_id == pid]
        assert len(units) == 1
        own = [r[0] for r in e.conn.execute("SELECT id FROM faces WHERE file_id=?", (s,))]
        assert units[0].rep_faces == own[:1] and units[0].files == [s]
    finally:
        e.face_store.close()
