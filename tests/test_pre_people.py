"""Stage 3: a Pre person goes to the person the owner matched it with (spec 2026-11-21-lumps-design 5.1, 5.5)."""
from __future__ import annotations

import pytest

from pmm.lumps.assemble import assemble, lump_of
from pmm.lumps.browse import people_tree
from pmm.people.decisions import record
from pmm.people.pre_people import destinations, is_new_key, new_key, record_match, undo_match
from pmm.structure.members import refresh
from pmm.structure.persons import fix
from tests.structure_fixtures import NOW, StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def join(env, files):
    """One Pre person: every file answered "same" to the first, the anchor's own answer too (B always asks it,
    and only a file's own "same" makes it a member)."""
    for f in files:
        link(env, f, files[0], "same")


def decide_pair(env, a, b, verdict):
    record(env.conn, kind="pair", a=a, b=b, verdict=verdict, score=0.9, now=NOW)


def test_same_sends_the_whole_pre_person_to_that_person(env):
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build()
    join(env, a)
    record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    assemble(env.conn, env.settings)
    assert {(lump_of(env.conn, f)["dest"], lump_of(env.conn, f)["person_dir"]) for f in a} == {("person", "P")}
    assert lump_of(env.conn, a[0])["why"] == "pre"


def test_follows_a_later_1b_join(env):  # Review Focus 1
    env.folder("person", "P", [1] * 3)
    env.folder("person", "Q", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 2)
    env.build()
    join(env, a)
    record_match(env.conn, a[0], "same", ("person", "Q"), NOW)
    decide_pair(env, ("person", "P"), ("person", "Q"), "same")
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["person_dir"] == "P"  # the joined person's key


def test_new_person_followers_go_where_it_goes(env):  # Review Focus 2
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 2)
    b = env.folder("unsorted", "Y", [1] * 2)
    env.build()
    join(env, a)
    join(env, b)
    record_match(env.conn, a[0], "new", None, "2026-11-22T00:00:01")
    record_match(env.conn, b[0], "same", new_key(a[0]), "2026-11-22T00:00:02")
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, b[0])["person_dir"] == f"pre:{a[0]}"
    assert lump_of(env.conn, a[0])["person_dir"] == f"pre:{a[0]}"
    tree = {r["key"]: r for r in people_tree(env.conn)}
    row = tree[f"|pre:{a[0]}"]
    assert row["name"] == f"Pre の新しい人物 #{a[0]}" and row["files"] == 4 and row["number"] is None
    face = env.conn.execute("SELECT MIN(id) FROM faces WHERE file_id=?", (a[0],)).fetchone()[0]
    assert row["face"] == face
    record_match(env.conn, a[1], "same", ("person", "P"), "2026-11-22T00:00:03")
    assemble(env.conn, env.settings)
    assert {lump_of(env.conn, f)["person_dir"] for f in a + b} == {"P"}


def test_different_only_and_unknown(env):
    a = env.folder("unsorted", "X", [1] * 2)
    env.folder("person", "P", [1] * 3)
    env.build()
    join(env, a)
    record_match(env.conn, a[0], "different", ("person", "P"), NOW)
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["dest"] == "undecided"
    record_match(env.conn, a[1], "unknown", None, "2026-11-22T00:00:09")
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["dest"] == "unknown"


def test_numbered_person_gets_person_files(env):
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 2)
    env.build()
    pid = fix(env.conn, ("person", "P"), NOW)  # number the person (1c)
    join(env, a)
    out = record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    assert out["rows"][0]["person_id"] == pid
    refresh(env.conn, env.face_store, env.settings)
    got = dict(env.conn.execute("SELECT file_id, reason FROM person_files WHERE person_id=?", (pid,)))
    assert got[a[0]] == "pre" and got[a[1]] == "pre"


def test_new_person_has_no_person_files(env):
    a = env.folder("unsorted", "X", [1] * 2)
    env.build()
    join(env, a)
    record_match(env.conn, a[0], "new", None, NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert env.conn.execute("SELECT COUNT(*) FROM person_files").fetchone()[0] == 0


def test_lone_pre_file_with_an_answer(env):
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1, 2])
    env.build()
    record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    assemble(env.conn, env.settings)
    lump = lump_of(env.conn, a[0])
    assert (lump["kind"], lump["why"], lump["dest"], lump["person_dir"]) == ("file", "pre_person", "person", "P")
    assert lump_of(env.conn, a[1])["why"] == "pre_open"
    got = destinations(env.conn, env.settings, {})
    assert got == {a[0]: {"dest": "person", "key": ("person", "P"), "file_id": a[0]}}


def test_new_key_shape_and_record(env):
    a = env.folder("unsorted", "X", [1])
    env.build()
    assert new_key(7) == ("", "pre:7") and is_new_key(("", "pre:7")) and not is_new_key(("person", "pre:7"))
    out = record_match(env.conn, a[0], "new", None, NOW)
    assert (out["rows"][0]["person_root"], out["rows"][0]["person_dir"]) == ("", f"pre:{a[0]}")
    out = record_match(env.conn, a[0], "unknown", None, NOW)
    assert (out["rows"][0]["person_root"], out["rows"][0]["person_dir"]) == ("", "")
    with pytest.raises(ValueError):
        record_match(env.conn, a[0], "same", None, NOW)


def test_undo_match_puts_back_and_skips_changed(env):
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1, 1])
    env.build()
    record_match(env.conn, a[0], "different", ("person", "P"), "2026-11-22T00:00:01")
    out = record_match(env.conn, a[0], "same", ("person", "P"), "2026-11-22T00:00:02")
    assert [r["verdict"] for r in out["replaced"]] == ["different"]
    assert undo_match(env.conn, out["rows"], out["replaced"]) == []
    rows = env.conn.execute("SELECT verdict, decided_at FROM pre_person_links WHERE file_id=?", (a[0],)).fetchall()
    assert [tuple(r) for r in rows] == [("different", "2026-11-22T00:00:01")]
    out = record_match(env.conn, a[1], "same", ("person", "P"), "2026-11-22T00:00:03")
    record_match(env.conn, a[1], "different", ("person", "P"), "2026-11-22T00:00:04")  # answered again since
    assert undo_match(env.conn, out["rows"], out["replaced"]) == [a[1]]
    assert env.conn.execute("SELECT verdict FROM pre_person_links WHERE file_id=?", (a[1],)).fetchone()[0] == "different"


def test_an_unchecked_anchor_answers_only_for_itself(env):  # only a file's own "same" makes it a member
    env.folder("person", "P", [1] * 3)
    a = env.folder("unsorted", "X", [1] * 3)
    env.build()
    for f in a[1:]:
        link(env, f, a[0], "same")
    record_match(env.conn, a[0], "same", ("person", "P"), NOW)
    assemble(env.conn, env.settings)
    assert (lump_of(env.conn, a[0])["why"], lump_of(env.conn, a[0])["person_dir"]) == ("pre_person", "P")
    assert lump_of(env.conn, a[1])["dest"] == "undecided"
