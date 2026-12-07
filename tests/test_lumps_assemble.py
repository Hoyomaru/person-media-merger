"""Stage 1-1: every person-root file is in exactly one lump with a destination (spec 2026-11-21-lumps-design 5.2)."""
from __future__ import annotations

import pytest

import json

from pmm.lumps.assemble import assemble, clear_unknown, lump_of, set_unknown, unplaced
from pmm.people.decisions import record
from pmm.structure.members import choose_main
from pmm.structure.persons import fix
from tests.structure_fixtures import NOW, StructureEnv
from tests.test_structure_members import two_people_file


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def retreat_decided(env, keep: int, retreat: int) -> None:
    gid = env.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'decided')").lastrowid
    env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'keep')", (gid, keep))
    env.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'retreat')", (gid, retreat))
    env.conn.commit()


def test_every_person_root_file_gets_its_folder_lump(env):
    a = env.folder("person", "A", [1] * 6 + [None, 9])  # a faceless file and a face outside the majority
    env.build()
    late = env.conn.execute("INSERT INTO files(root, rel_path, kind, size, present, analysis_state)"
                            " VALUES ('person', 'A\\new.jpg', 'image', 1, 1, 'pending')").lastrowid  # not analysed yet
    env.conn.commit()
    st = assemble(env.conn, env.settings)
    for fid in a + [late]:
        lump = lump_of(env.conn, fid)
        assert (lump["kind"], lump["root"], lump["rel_dir"], lump["dest"], lump["why"]) == (
            "folder", "person", "A", "person", "folder")
        assert (lump["person_root"], lump["person_dir"]) == ("person", "A")
    assert st["files"] == 9 and st["folder_lumps"] == 1 and unplaced(env.conn, env.settings) == []


def test_retreated_files_are_not_in_lumps_and_pre_files_are_on_their_own(env):
    a = env.folder("person", "A", [1] * 4)
    b = env.folder("unsorted", "B", [1] * 4)
    retreat_decided(env, keep=b[0], retreat=a[0])
    retreat_decided(env, keep=b[1], retreat=b[2])
    env.build()
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0]) is None and lump_of(env.conn, b[2]) is None
    assert lump_of(env.conn, b[1])["why"] == "pre_open"  # stage 2: a Pre file is a lump of its own
    assert lump_of(env.conn, a[1])["why"] == "folder"
    assert unplaced(env.conn, env.settings) == []


def test_folder_with_subfolders_is_its_own_lump(env):
    top = env.folder("person", "A", [1] * 3)
    sub = env.folder("person", "A\\2019", [1] * 3)
    env.build()
    assemble(env.conn, env.settings)
    assert {lump_of(env.conn, f)["rel_dir"] for f in top} == {"A"}
    assert {lump_of(env.conn, f)["rel_dir"] for f in sub} == {"A\\2019"}


def test_same_folders_share_the_person_key(env):
    env.folder("person", "A", [1] * 4)
    c = env.folder("person", "C", [1] * 4)
    env.build()
    record(env.conn, kind="pair", a=("person", "A"), b=("person", "C"), verdict="same", score=0.9, now=NOW)
    assemble(env.conn, env.settings)
    lump = lump_of(env.conn, c[0])
    assert (lump["rel_dir"], lump["person_root"], lump["person_dir"]) == ("C", "person", "A")


def test_approved_file_leaves_its_folder_lump(env):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.build()
    record(env.conn, kind="file", a=("person", "B"), file_id=a[5], verdict="same", score=0.8, now=NOW)
    st = assemble(env.conn, env.settings)
    lump = lump_of(env.conn, a[5])
    assert (lump["kind"], lump["file_id"], lump["dest"], lump["why"]) == ("file", a[5], "person", "approved")
    assert (lump["person_root"], lump["person_dir"]) == ("person", "B") and st["approved"] == 1
    assert lump_of(env.conn, a[0])["why"] == "folder"


def test_same_to_a_folder_of_the_own_person_keeps_the_folder_lump(env):
    a = env.folder("person", "A", [1] * 5)
    env.folder("person", "C", [1] * 5)
    env.build()
    record(env.conn, kind="pair", a=("person", "A"), b=("person", "C"), verdict="same", score=0.9, now=NOW)
    record(env.conn, kind="file", a=("person", "C"), file_id=a[0], verdict="same", score=0.9, now=NOW)
    assemble(env.conn, env.settings)
    assert (lump_of(env.conn, a[0])["kind"], lump_of(env.conn, a[0])["why"]) == ("folder", "folder")


def test_outsider_is_undecided(env):
    a = env.folder("person", "A", [1] * 5 + [9])
    env.build()
    record(env.conn, kind="mix", a=("person", "A"), file_id=a[5], verdict="outsider", score=0.1, now=NOW)
    st = assemble(env.conn, env.settings)
    lump = lump_of(env.conn, a[5])
    assert (lump["kind"], lump["dest"], lump["why"], lump["person_dir"]) == ("file", "undecided", "removed", None)
    assert st["removed"] == 1


def test_maybe_mixed_mark(env):
    m = env.folder("person", "M", [1, 1, 2, 2, 3, 3])
    env.build()
    est = env.conn.execute("SELECT est_kind FROM people_folders WHERE root='person' AND rel_dir='M'").fetchone()[0]
    assert est in ("multi", "mixed")
    assemble(env.conn, env.settings)
    lump = lump_of(env.conn, m[0])
    assert (lump["kind"], lump["maybe_mixed"], lump["why"]) == ("folder", 1, "folder")


def test_rebuilding_keeps_the_owners_decisions(env):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.build()
    record(env.conn, kind="file", a=("person", "B"), file_id=a[5], verdict="same", score=0.8, now=NOW)
    assemble(env.conn, env.settings)
    before = {f: dict(lump_of(env.conn, f), id=None) for f in a}
    env.build()
    assemble(env.conn, env.settings)
    assert {f: dict(lump_of(env.conn, f), id=None) for f in a} == before


# --- folders the owner set to several people / a mix: each file by its main person ---

def _short(env, fid):
    lump = lump_of(env.conn, fid)
    return lump["kind"], lump["dest"], lump["person_dir"], lump["why"]


def test_kind_fixed_folder_splits_into_files_by_main_person(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    m = env.folder("person", "M", [1, 1, 2, None])
    env.build()
    record(env.conn, kind="kind", a=("person", "M"), verdict="multi", score=None, now=NOW)
    env.build()
    st = assemble(env.conn, env.settings, env.face_store)
    assert _short(env, m[0]) == ("file", "person", "A", "main") and _short(env, m[1]) == ("file", "person", "A", "main")
    assert _short(env, m[2]) == ("file", "person", "B", "main")
    assert _short(env, m[3]) == ("file", "undecided", None, "main_pending")
    assert st["main"] == 3 and st["main_pending"] == 1


def test_two_main_people_make_a_combo_lump(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("person", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=97.5, root="person")  # area ratio 0.95
    env.build()
    record(env.conn, kind="kind", a=("person", "M"), verdict="mixed", score=None, now=NOW)
    assemble(env.conn, env.settings, env.face_store)
    lump = lump_of(env.conn, fid)
    assert (lump["dest"], lump["why"]) == ("combo", "main")
    assert json.loads(lump["combo"]) == [["person", "A"], ["person", "B"]]


def test_borderline_waits(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("person", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=74.2, root="person")  # area ratio 0.55
    env.build()
    record(env.conn, kind="kind", a=("person", "M"), verdict="multi", score=None, now=NOW)
    assemble(env.conn, env.settings, env.face_store)
    assert _short(env, fid) == ("file", "undecided", None, "main_pending")


def test_owner_choice_wins(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("person", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=74.2, root="person")  # borderline
    env.build()
    record(env.conn, kind="kind", a=("person", "M"), verdict="multi", score=None, now=NOW)
    pb = fix(env.conn, ("person", "B"), NOW)
    choose_main(env.conn, fid, [pb], NOW)
    assemble(env.conn, env.settings, env.face_store)
    assert _short(env, fid) == ("file", "person", "B", "choice")


def test_owner_choice_counts_in_any_person_root_folder(env):  # final review, Important 1
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("person", "M", [1, 1, 2, 2, 3, 3])  # estimated several people / a mix, kind not set by the owner
    fid = two_people_file(env, "M", big=100.0, small=74.2, root="person")
    env.build()
    pb = fix(env.conn, ("person", "B"), NOW)
    choose_main(env.conn, fid, [pb], NOW)
    st = assemble(env.conn, env.settings, env.face_store)
    assert _short(env, fid) == ("file", "person", "B", "choice") and st["main"] == 1


def test_assemble_inside_an_open_transaction(env):  # final review, Important 3
    a = env.folder("person", "A", [1] * 3)
    env.build()
    env.conn.execute("UPDATE files SET size=size+1 WHERE id=?", (a[0],))  # left uncommitted by the caller
    assert env.conn.in_transaction
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[0])["why"] == "folder"


def test_without_the_face_store_kind_fixed_files_wait(env):
    m = env.folder("person", "M", [1, 2])
    env.build()
    record(env.conn, kind="kind", a=("person", "M"), verdict="multi", score=None, now=NOW)
    assemble(env.conn, env.settings)
    assert {_short(env, f) for f in m} == {("file", "undecided", None, "main_pending")}


# --- lumps plan 1-3: the owner's "unknown", and rebuilding only some folders ---

def test_unknown_folder_and_one_file_out_of_it(env):
    a = env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.build()
    set_unknown(env.conn, "person", "A", 0, None, NOW)
    record(env.conn, kind="file", a=("person", "B"), file_id=a[0], verdict="same", score=0.8, now=NOW)
    assemble(env.conn, env.settings)
    assert _short(env, a[0]) == ("file", "person", "B", "approved")
    assert (lump_of(env.conn, a[1])["kind"], lump_of(env.conn, a[1])["dest"], lump_of(env.conn, a[1])["why"]) == (
        "folder", "unknown", "unknown")


def test_unknown_one_file(env):
    a = env.folder("person", "A", [1] * 4)
    env.build()
    set_unknown(env.conn, "person", "A", a[2], "fp", NOW)
    assemble(env.conn, env.settings)
    assert _short(env, a[2]) == ("file", "unknown", None, "unknown") and lump_of(env.conn, a[0])["why"] == "folder"
    assert clear_unknown(env.conn, "person", "A", a[2])
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[2])["why"] == "folder"


def test_a_removed_file_sent_to_unknown_goes_there(env):  # the owner's later choice for an undecided file
    a = env.folder("person", "A", [1] * 4 + [9])
    env.build()
    record(env.conn, kind="mix", a=("person", "A"), file_id=a[4], verdict="outsider", score=0.1, now=NOW)
    set_unknown(env.conn, "person", "A", a[4], None, NOW)
    assemble(env.conn, env.settings)
    assert _short(env, a[4]) == ("file", "unknown", None, "unknown")


def test_partial_assemble_touches_only_the_given_folders(env):
    a = env.folder("person", "A", [1] * 4)
    b = env.folder("person", "B", [2] * 4)
    env.build()
    assemble(env.conn, env.settings)
    b_lump = lump_of(env.conn, b[0])["id"]
    set_unknown(env.conn, "person", "A", 0, None, NOW)
    set_unknown(env.conn, "person", "B", 0, None, NOW)
    st = assemble(env.conn, env.settings, folders={("person", "A")})
    assert st["files"] == 4
    assert lump_of(env.conn, a[0])["dest"] == "unknown"
    assert lump_of(env.conn, b[0])["id"] == b_lump and lump_of(env.conn, b[0])["dest"] == "person"  # untouched
    assert unplaced(env.conn, env.settings) == []
    assert env.conn.execute("SELECT COUNT(*) FROM lumps WHERE root='person' AND rel_dir='A'").fetchone()[0] == 1


def test_partial_assemble_reads_slash_paths_and_the_top_folder(env):
    a = env.folder("person", "A", [1] * 2)
    slash = env.add_media("person", "A/b.jpg")  # a path written with "/" belongs to the same folder
    top = env.add_media("person", "top.jpg")
    deeper = env.add_media("person", "A\\sub\\c.jpg")
    env.build()
    assemble(env.conn, env.settings)
    st = assemble(env.conn, env.settings, folders={("person", "A"), ("person", "")})
    assert st["files"] == 4
    assert {lump_of(env.conn, f)["rel_dir"] for f in a + [slash]} == {"A"}
    assert lump_of(env.conn, top)["rel_dir"] == "" and lump_of(env.conn, deeper)["rel_dir"] == "A\\sub"


# ---------------------------------------------------------------- stage 2: Pre lumps from the owner's answers
from tests.structure_fixtures import pre_unplaced
from pmm.lumps.browse import undecided


def link(env, f, anchor, verdict):
    env.conn.execute("INSERT OR REPLACE INTO pre_links(file_id, anchor_file_id, verdict, decided_at) VALUES (?,?,?,?)",
                     (f, anchor, verdict, NOW))
    env.conn.commit()


def test_pre_links_make_one_pre_lump_across_folders(env):
    a = env.folder("unsorted", "X", [1] * 2)
    b = env.folder("unsorted", "Y", [1] * 2 + [None])
    env.build()
    for f in a + b[:2]:  # the anchor's own answer too: B always asks it (it is one of the tiles)
        link(env, f, a[0], "same")
    link(env, b[2], a[0], "same")  # a faceless file joined by the folder check
    st = assemble(env.conn, env.settings)
    lumps = {lump_of(env.conn, f)["id"] for f in a + b}
    lump = lump_of(env.conn, a[0])
    assert len(lumps) == 1 and lump["kind"] == "pre" and lump_of(env.conn, b[0])["why"] == "pre"
    assert (lump["root"], lump["rel_dir"], lump["file_id"], lump["dest"]) == ("unsorted", "X", a[0], "undecided")
    assert pre_unplaced(env.conn, env.settings) == [] and st["pre_lumps"] == 1 and st["pre_files"] == 5


def test_pre_links_chain_through_anchors(env):
    a = env.folder("unsorted", "X", [1] * 2)
    b = env.folder("unsorted", "Y", [1] * 2)
    env.build()
    link(env, a[0], a[0], "same")
    link(env, a[1], a[0], "same")
    link(env, b[0], b[1], "same")
    link(env, b[1], a[0], "same")  # the second anchor approved into the first
    link(env, a[1], b[0], "different")  # a 'different' never splits a lump
    assemble(env.conn, env.settings)
    assert len({lump_of(env.conn, f)["id"] for f in a + b}) == 1


def test_open_marked_and_faceless_pre_files(env):
    a = env.folder("unsorted", "X", [1, None, 2, 3])
    env.build()
    env.conn.execute("INSERT INTO pre_file_marks(file_id, mark) VALUES (?, 'combo')", (a[0],))
    env.conn.execute("INSERT INTO pre_file_marks(file_id, mark) VALUES (?, 'pending')", (a[2],))
    env.conn.commit()
    assemble(env.conn, env.settings)
    whys = [lump_of(env.conn, f)["why"] for f in a]
    assert whys == ["pre_combo", "pre_faceless", "pre_pending", "pre_open"]
    assert all(lump_of(env.conn, f)["kind"] == "file" for f in a)


def test_reanalysed_file_keeps_its_pre_lump(env):  # Review Focus 5
    a = env.folder("unsorted", "X", [1] * 3)
    env.build()
    for f in a:
        link(env, f, a[0], "same")
    env.conn.execute("DELETE FROM faces WHERE file_id=?", (a[1],))  # analysed again, no face this time
    env.conn.commit()
    assemble(env.conn, env.settings)
    assert lump_of(env.conn, a[1])["id"] == lump_of(env.conn, a[0])["id"]


def test_partial_assemble_leaves_pre_lumps(env):
    a = env.folder("unsorted", "X", [1] * 2)
    env.folder("person", "P", [2] * 2)
    env.build()
    link(env, a[1], a[0], "same")
    assemble(env.conn, env.settings)
    before = lump_of(env.conn, a[0])
    assemble(env.conn, env.settings, folders={("person", "P")})
    assert lump_of(env.conn, a[0]) == before


def test_undecided_list_shows_person_roots_only(env):
    env.folder("unsorted", "X", [1] * 2)
    env.build()
    assemble(env.conn, env.settings)
    assert all(u["root"] == "person" for u in undecided(env.conn))


def _saved(env):
    lumps = env.conn.execute("SELECT * FROM lumps ORDER BY id").fetchall()
    files = env.conn.execute("SELECT * FROM lump_files ORDER BY file_id").fetchall()
    version = env.conn.execute("SELECT value FROM meta WHERE key='lumps_version'").fetchone()[0]
    return [tuple(r) for r in lumps], [tuple(r) for r in files], version


def test_working_out_the_same_lumps_again_writes_nothing(env):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.folder("unsorted", "P", [3, 4])
    env.build()
    assemble(env.conn, env.settings)
    before = _saved(env)
    assemble(env.conn, env.settings)
    assert _saved(env) == before  # same rows, same ids, and lumps_version not counted up
    record(env.conn, kind="file", a=("person", "B"), file_id=a[5], verdict="same", score=0.8, now=NOW)
    assemble(env.conn, env.settings)
    after = _saved(env)
    assert int(after[2]) == int(before[2]) + 1 and lump_of(env.conn, a[5])["why"] == "approved"
    assert {r[0] for r in after[1]} == {r[0] for r in before[1]}  # every file still in exactly one lump


def test_a_partial_write_since_makes_the_next_whole_run_write_again(env):
    env.folder("person", "A", [1] * 5)
    env.folder("person", "B", [2] * 5)
    env.build()
    assemble(env.conn, env.settings)
    assemble(env.conn, env.settings, folders={("person", "A")})  # its lump gets a new id at the end
    v = int(_saved(env)[2])
    assemble(env.conn, env.settings)
    lumps, _, version = _saved(env)
    assert int(version) == v + 1 and [r[2:4] for r in lumps] == [("person", "A"), ("person", "B")]
