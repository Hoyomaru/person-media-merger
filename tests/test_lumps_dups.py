"""A Pre keep file follows its retreated duplicate's person (spec 2026-11-21-lumps-design 5.3)."""
from __future__ import annotations

import pytest

from pmm.lumps.assemble import assemble, lump_of
from pmm.lumps.dups import dup_people, retreat_place
from pmm.people.decisions import Persons, record
from pmm.people.pre_people import record_match
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def decided_dup(env, keep: int, retreat: int, also: list[int] = ()) -> int:
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'decided')").lastrowid
    env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'keep')", (gid, keep))
    for f in [retreat, *also]:
        env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'retreat')", (gid, f))
    env.conn.commit()
    return gid


def retreat_done(env, file_id: int) -> None:
    """A done dup_retreat op from where the file was; the files row now points at the retreat folder."""
    root, rel = env.conn.execute("SELECT root, rel_path FROM files WHERE id=?", (file_id,)).fetchone()
    src = env.root(root) / rel
    dst = env.root(root) / "_重複退避" / rel
    bid = env.conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('dup_retreat', ?, 'done')",
                           (NOW,)).lastrowid
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?,?,?,?,?, 'done')",
                     (bid, 0, file_id, str(src), str(dst)))
    env.conn.execute("UPDATE files SET rel_path=? WHERE id=?", (f"_重複退避\\{rel}", file_id))
    env.conn.commit()


def approve_file(env, file_id: int, key) -> None:
    record(env.conn, kind="file", a=key, file_id=file_id, verdict="same", score=0.8, now=NOW)


def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def test_faceless_keep_in_pre_follows_the_retreated_side(env):
    p = env.folder("person", "P", [1] * 3 + [None])
    a = env.folder("unsorted", "X", [None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[3])
    assemble(env.conn, env.settings)
    l = lump_of(env.conn, a[0])
    assert (l["dest"], l["person_dir"], l["why"]) == ("person", "P", "dup")
    assert l["kind"] == "file"


def test_already_retreated_side_found_by_move_ops(env):
    p = env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[2])
    retreat_done(env, p[2])  # a done dup_retreat op from P\..., the file no longer present there
    assert retreat_place(env.conn, env.settings) == {p[2]: ("person", "P")}


def test_two_people_make_a_combo_and_genre_or_pre_retreats_do_nothing(env):
    p = env.folder("person", "P", [1] * 2); q = env.folder("person", "Q", [2] * 2)
    g = env.folder("genre", "G", [None]); x = env.folder("unsorted", "Y", [None])
    a = env.folder("unsorted", "X", [None, None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[1], also=[q[1]])
    decided_dup(env, keep=a[1], retreat=g[0], also=[x[0]])
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["dest"] == "combo" and lump_of(env.conn, a[1])["why"] == "pre_faceless"
    assert dup_people(env.conn, env.settings, Persons.load(env.conn)) == {a[0]: [("person", "P"), ("person", "Q")]}


def test_owner_answer_wins(env):  # Review Focus 3
    p = env.folder("person", "P", [1] * 3); env.folder("person", "Q", [2] * 3)
    a = env.folder("unsorted", "X", [None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[2])
    record_match(env.conn, a[0], "same", ("person", "Q"), NOW)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["person_dir"] == "Q"


def test_retreated_file_approved_elsewhere(env):  # Review Focus 4
    p = env.folder("person", "P", [1] * 3 + [2]); env.folder("person", "Q", [2] * 3)
    a = env.folder("unsorted", "X", [None])
    env.build()
    approve_file(env, p[3], ("person", "Q"))  # 1b "this file is Q"
    decided_dup(env, keep=a[0], retreat=p[3])
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["person_dir"] == "Q"


def test_keep_inside_an_undecided_pre_person_is_not_moved(env):
    p = env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 2)
    env.build()
    link(env, a[1], a[0], "same")
    decided_dup(env, keep=a[1], retreat=p[0])
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[1])["dest"] == "undecided" and lump_of(env.conn, a[1])["kind"] == "pre"


def test_unknown_retreated_side_and_undecided_group_do_not_count(env):
    p = env.folder("person", "P", [1] * 3 + [None])
    a = env.folder("unsorted", "X", [None, None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[3])
    env.conn.execute("INSERT INTO lump_unknown(root, rel_dir, file_id, decided_at) VALUES ('person', 'P', ?, ?)",
                     (p[3], NOW))
    gid = decided_dup(env, keep=a[1], retreat=p[2])
    env.conn.execute("UPDATE dup_groups SET status='open' WHERE id=?", (gid,))
    env.conn.commit()
    assert dup_people(env.conn, env.settings, Persons.load(env.conn)) == {}
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["why"] == "pre_faceless"


def test_dup_people_of_some_files_reads_only_their_groups(env):  # final review 1: cost follows the files touched
    p = env.folder("person", "P", [1] * 3); q = env.folder("person", "Q", [2] * 3)
    a = env.folder("unsorted", "X", [None, None, None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[2])
    decided_dup(env, keep=a[1], retreat=q[2])
    retreat_done(env, q[2])
    decided_dup(env, keep=a[2], retreat=p[1], also=[q[1]])
    persons = Persons.load(env.conn)
    full = dup_people(env.conn, env.settings, persons)
    assert full == {a[0]: [("person", "P")], a[1]: [("person", "Q")], a[2]: [("person", "P"), ("person", "Q")]}
    for f in a:
        assert dup_people(env.conn, env.settings, persons, {f}) == {f: full[f]}
    assert dup_people(env.conn, env.settings, persons, {p[0], a[1]}) == {a[1]: full[a[1]]}
    assert dup_people(env.conn, env.settings, persons, set()) == {}
    assert retreat_place(env.conn, env.settings, {q[2]}) == {q[2]: ("person", "Q")}


def test_a_different_answer_rules_the_dup_person_out(env):  # final review 3: X in A on a dup file
    p = env.folder("person", "P", [1] * 3); q = env.folder("person", "Q", [2] * 3)
    a = env.folder("unsorted", "X", [None, None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[2])
    decided_dup(env, keep=a[1], retreat=p[1], also=[q[1]])
    record_match(env.conn, a[0], "different", ("person", "P"), NOW)
    record_match(env.conn, a[1], "different", ("person", "Q"), NOW)
    persons = Persons.load(env.conn)
    assert dup_people(env.conn, env.settings, persons) == {a[1]: [("person", "P")]}  # only that one is dropped
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["dest"] == "undecided"
    assert (lump_of(env.conn, a[1])["why"], lump_of(env.conn, a[1])["person_dir"]) == ("dup", "P")


def test_retreated_ids_of_some_files(env):
    from pmm.people.source import retreated_ids

    p = env.folder("person", "P", [1] * 4)
    a = env.folder("unsorted", "X", [None])
    env.build()
    decided_dup(env, keep=a[0], retreat=p[3])
    retreat_done(env, p[2])
    assert retreated_ids(env.conn) >= {p[2], p[3]}
    for some in ({p[2]}, {p[3]}, {p[0], a[0]}, {p[0], p[2], p[3]}):
        assert retreated_ids(env.conn, some) == retreated_ids(env.conn) & some
