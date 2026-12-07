"""Hidden tags are remembered by folder, so a fix or a merge keeps them."""
from __future__ import annotations

import pytest

from pmm.structure.persons import assign_keys, merge
from pmm.structure.tree import create
from pmm.tags.hidden import hidden_of, hide, unhide, unit_folders
from tests.structure_fixtures import NOW, StructureEnv

A, B, C = ("person", "A"), ("unsorted", "B"), ("person", "C")


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.world()
    yield e
    e.face_store.close()


def put(env, tag_id, person_id=None, key=("", "")):
    env.conn.execute("INSERT INTO unit_tags(person_id, root, rel_dir, tag_id, kind, value, in_name, name)"
                     " VALUES (?,?,?,?,'look',0.5,1,'n')", (person_id, key[0], key[1], tag_id))
    env.conn.commit()


def tags_of(env, person_id=None, key=("", "")):
    return {r[0] for r in env.conn.execute(
        "SELECT tag_id FROM unit_tags WHERE person_id IS ? AND root=? AND rel_dir=?", (person_id, key[0], key[1]))}


def test_hide_then_unhide(env):
    folders = unit_folders(env.conn, None, A)
    put(env, "black", key=A)
    put(env, "glasses", key=A)
    hide(env.conn, folders, "black", NOW)
    assert hidden_of(env.conn, folders) == {"black"}
    assert tags_of(env, key=A) == {"glasses"}  # gone from unit_tags at once
    hide(env.conn, folders, "black", NOW)  # twice is fine
    unhide(env.conn, folders, "black")
    assert hidden_of(env.conn, folders) == set()
    assert tags_of(env, key=A) == {"glasses"}  # comes back at the next pmm tags


def test_hide_numbered_person_clears_its_unit_tags(env):
    cat = create(env.conn, "c", None)
    (pid,) = assign_keys(env.conn, [A], cat, NOW)
    folders = unit_folders(env.conn, pid, A)
    assert folders == [A]
    put(env, "black", person_id=pid)
    put(env, "black", key=C)  # another unit is not touched
    hide(env.conn, folders, "black", NOW)
    assert tags_of(env, person_id=pid) == set() and tags_of(env, key=C) == {"black"}


def test_hidden_follows_fix(env):
    hide(env.conn, unit_folders(env.conn, None, A), "black", NOW)
    cat = create(env.conn, "c", None)
    (pid,) = assign_keys(env.conn, [A], cat, NOW)
    assert hidden_of(env.conn, unit_folders(env.conn, pid, A)) == {"black"}


def test_hidden_follows_merge(env):
    cat = create(env.conn, "c", None)
    a, c = assign_keys(env.conn, [A, C], cat, NOW)
    hide(env.conn, unit_folders(env.conn, a, A), "black", NOW)
    hide(env.conn, unit_folders(env.conn, c, C), "glasses", NOW)
    keep = merge(env.conn, a, c)
    folders = unit_folders(env.conn, keep, A)
    assert sorted(folders) == [A, C]
    assert unit_folders(env.conn, c, C) == folders  # a merged id resolves to the one kept
    assert hidden_of(env.conn, folders) == {"black", "glasses"}
    unhide(env.conn, folders, "glasses")
    assert hidden_of(env.conn, folders) == {"black"}


def test_unknown_tag_id_is_kept_and_ignored(env):
    folders = unit_folders(env.conn, None, B)
    hide(env.conn, folders, "no_such_tag", NOW)
    assert hidden_of(env.conn, folders) == {"no_such_tag"}
    assert unit_folders(env.conn, None, ("nowhere", "x")) == [("nowhere", "x")]
