"""Lumps plan 1-3, Task 4: what the explorer reads, one open place at a time."""
from __future__ import annotations

import pytest

from pmm.lumps.assemble import assemble, lump_of, set_unknown
from pmm.lumps.browse import lump_files_page, people_tree, person_files, undecided, unknown
from pmm.people.decisions import record
from pmm.structure.persons import fix
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def test_tree_lists_people_with_counts_and_marks(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "M", [1, 1, 2, 2, 3, 3])
    env.build()
    fix(env.conn, ("person", "A"), NOW)
    assemble(env.conn, env.settings)
    tree = people_tree(env.conn)
    assert tree[0]["number"] == 1 and tree[0]["key"] == "person|A" and tree[0]["files"] == 4
    m = next(t for t in tree if t["key"] == "person|M")
    assert m["files"] == 6 and m["maybe_mixed"] == 1 and m["number"] is None and m["name"] == "M"
    assert m["folders"] == 1 and isinstance(m["face"], int)


def test_joined_folders_are_one_person(env):
    env.folder("person", "A", [1] * 4)
    env.folder("person", "C", [1] * 3)
    env.build()
    record(env.conn, kind="pair", a=("person", "A"), b=("person", "C"), verdict="same", score=0.9, now=NOW)
    assemble(env.conn, env.settings)
    tree = people_tree(env.conn)
    assert [(t["key"], t["files"], t["folders"]) for t in tree] == [("person|A", 7, 2)]


def test_person_files_pages_and_includes_approved_files(env):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 250)
    env.build()
    record(env.conn, kind="file", a=("person", "B"), file_id=a[5], verdict="same", score=0.8, now=NOW)
    assemble(env.conn, env.settings)
    first = person_files(env.conn, ("person", "B"))
    assert first["total"] == 251 and len(first["items"]) == 200
    rest = person_files(env.conn, ("person", "B"), offset=200)
    assert len(rest["items"]) == 51
    items = first["items"] + rest["items"]
    moved = next(i for i in items if i["file_id"] == a[5])
    assert (moved["root"], moved["rel_dir"], moved["why"], moved["lump_kind"]) == ("person", "A", "approved", "file")
    assert [i["rel_dir"] for i in items] == sorted(i["rel_dir"] for i in items)  # grouped by original folder
    assert a[5] not in {i["file_id"] for i in person_files(env.conn, ("person", "A"))["items"]}


def test_undecided_and_unknown_lists(env):
    a = env.folder("person", "A", [1] * 5 + [9])
    env.build()
    record(env.conn, kind="mix", a=("person", "A"), file_id=a[5], verdict="outsider", score=0.1, now=NOW)
    set_unknown(env.conn, "person", "A", a[0], None, NOW)
    assemble(env.conn, env.settings)
    und = undecided(env.conn)
    assert [(u["why"], u["files"], u["rel_dir"]) for u in und] == [("removed", 1, "A")]
    unk = unknown(env.conn)
    assert [u["files"] for u in unk] == [1]
    page = lump_files_page(env.conn, unk[0]["lump_id"])
    assert page["total"] == 1 and page["items"][0]["file_id"] == a[0]


# --- Stage 3, Task 9: the Pre branch of the tree, one open place at a time ---

def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def test_pre_branch_counts(env):
    from pmm.lumps.browse import pre_tree

    a = env.folder("unsorted", "X", [1] * 2 + [None]); env.build()
    link(env, a[0], a[0], "same")  # the anchor answers itself too (a file is a member only through its own answer)
    link(env, a[1], a[0], "same"); assemble(env.conn, env.settings)
    t = pre_tree(env.conn)
    assert t["waiting"] == {"lumps": 1, "files": 2} and t["open"]["pre_faceless"] == 1
    assert t["open"]["pre_open"] == 0 and t["candidates"] == 0


def test_pre_waiting_and_open_files(env):
    from pmm.lumps.browse import pre_open_files, pre_waiting

    a = env.folder("unsorted", "X", [1] * 3 + [2, None]); env.build()
    for f in a[:3]:
        link(env, f, a[0], "same")
    assemble(env.conn, env.settings)
    w = pre_waiting(env.conn, 0, 50)
    assert w["total"] == 1 and [(i["file_id"], i["files"]) for i in w["items"]] == [(a[0], 3)]
    assert w["items"][0]["lump_id"] == lump_of(env.conn, a[0])["id"]
    assert [i["file_id"] for i in pre_open_files(env.conn, "pre_open", 0, 50)["items"]] == [a[3]]
    assert [i["file_id"] for i in pre_open_files(env.conn, "pre_faceless", 0, 50)["items"]] == [a[4]]
    assert pre_open_files(env.conn, "pre_combo", 0, 50)["total"] == 0


def test_pre_folders_open_one_level_at_a_time(env):
    from pmm.lumps.browse import pre_folders

    env.folder("unsorted", "A\\B", [1]); env.folder("unsorted", "A\\C", [None]); env.build()
    assemble(env.conn, env.settings)
    assert [f["rel_dir"] for f in pre_folders(env.conn, "")] == ["A"]
    assert [f["rel_dir"] for f in pre_folders(env.conn, "A")] == ["A\\B", "A\\C"]
    top = pre_folders(env.conn, "")[0]
    assert (top["root"], top["name"], top["files"], top["children"]) == ("unsorted", "A", 2, True)
    assert pre_folders(env.conn, "A\\B") == []


def test_pre_folder_files_say_where_each_lump_goes(env):
    from pmm.lumps.browse import pre_folder_files, pre_open_files, pre_tree
    from pmm.people.pre_people import record_match

    env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [1] * 2 + [3]); env.build()
    for f in a[:2]:
        link(env, f, a[0], "same")
    record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    record_match(env.conn, a[2], "unknown", None, NOW)
    env.conn.execute("UPDATE files SET rel_path='X/f2.jpg' WHERE id=?", (a[2],))  # either separator
    assemble(env.conn, env.settings)
    page = pre_folder_files(env.conn, "unsorted", "X", 0, 50)
    assert page["total"] == 3
    assert [(i["file_id"], i["dest_name"]) for i in page["items"]] == [(a[0], "P"), (a[1], "P"), (a[2], "人物不明")]
    assert page["items"][0]["rel_dir"] == "X"
    t = pre_tree(env.conn)
    assert t["unknown"] == 1 and t["waiting"] == {"lumps": 0, "files": 0}
    assert [i["file_id"] for i in pre_open_files(env.conn, "unknown", 0, 50)["items"]] == [a[2]]


def test_pre_candidates_are_one_row_per_question(env):  # pre-tiles 5.5
    from dataclasses import replace

    from pmm.lumps.browse import pre_candidates, pre_tree
    from pmm.people.pre import build_pre

    x = env.folder("unsorted", "X", [1] * 3)
    y = env.folder("unsorted", "Y", [2] * 2)
    env.build()
    s = replace(env.settings, pre=replace(env.settings.pre, ask_join=-1.0))  # one question of both groups
    build_pre(env.conn, s, env.face_store, now=lambda: NOW)
    assemble(env.conn, env.settings)
    qid, anchor = env.conn.execute("SELECT id, anchor_file_id FROM pre_questions").fetchone()
    assert pre_tree(env.conn)["candidates"] == 1
    page = pre_candidates(env.conn)
    assert page["total"] == 1 and len(page["items"]) == 1
    it = page["items"][0]
    assert it["candidate"] == qid and it["files"] == 5 and it["file_id"] == anchor and anchor in x + y
