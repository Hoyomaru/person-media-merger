from __future__ import annotations

import pytest

from pmm.config import FacesSettings
from pmm.people.decisions import record
from pmm.structure.members import choose_main, files_of, judge, refresh, single_people
from pmm.structure.persons import fix
from tests.structure_fixtures import NOW, StructureEnv

FS = FacesSettings()


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def reasons(env, pid):
    return dict(files_of(env.conn, pid))


def test_judge_image_by_area():
    people, ratios, border = judge([(1, 100.0, 1), (1, 30.0, 2)], "image", FS)
    assert people == [1] and ratios == {1: 1.0, 2: 0.3} and not border
    people, _, _ = judge([(1, 100.0, 1), (1, 90.0, 2)], "image", FS)
    assert people == [1, 2]
    _, _, border = judge([(1, 100.0, 1), (1, 55.0, 2)], "image", FS)
    assert border


def test_judge_video_by_presence():
    faces = [(f, 10.0, 1) for f in range(8)] + [(8, 10.0, 2), (9, 10.0, 2)]
    people, ratios, _ = judge(faces, "video", FS)
    assert people == [1] and ratios[2] == pytest.approx(0.2)


def test_judge_ignores_unknown_faces_for_people_but_counts_their_size():
    people, ratios, _ = judge([(1, 100.0, None), (1, 30.0, 2)], "image", FS)
    assert people == [] and ratios == {2: 0.3}


def test_files_of_majority_faceless_and_file(env):
    a = env.folder("person", "A", [1] * 6 + [None])
    m = env.folder("genre", "M", [1, 2, 3, 4])
    env.build()
    record(env.conn, kind="file", a=("person", "A"), file_id=m[0], verdict="same", score=0.8, now=NOW)
    pid = fix(env.conn, ("person", "A"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    got = reasons(env, pid)
    assert {f: got[f] for f in a} == {**{f: "majority" for f in a[:6]}, a[6]: "faceless"}
    assert got[m[0]] == "file"


def test_outsider_stays(env):
    a = env.folder("person", "A", [1] * 6 + [9])
    env.build()
    record(env.conn, kind="mix", a=("person", "A"), file_id=a[6], verdict="outsider", score=0.1, now=NOW)
    env.build()
    pid = fix(env.conn, ("person", "A"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert a[6] not in reasons(env, pid)


def test_lone_few_folder_keeps_its_faceless_files(env):  # spec 2026-11-21-lumps 1.2 (1): none left behind
    f = env.folder("person", "F", [1, 1, None])
    env.build()
    pid = fix(env.conn, ("person", "F"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pid)[f[2]] == "faceless"


def test_face_outside_the_majority_stays_with_the_folder(env):  # spec 2026-11-21-lumps 1.1: the 1,313 files
    a = env.folder("person", "A", [1] * 6 + [9])
    env.build()
    pid = fix(env.conn, ("person", "A"), NOW)
    st = refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pid)[a[6]] == "folder" and st["lumps"]["folder_lumps"] == 1


def test_unanalysed_person_root_file_goes_with_its_folder(env):
    env.folder("person", "A", [1] * 4)
    env.build()
    late = env.conn.execute("INSERT INTO files(root, rel_path, kind, size, present, analysis_state)"
                            " VALUES ('person', 'A\\late.jpg', 'image', 1, 1, 'pending')").lastrowid
    env.conn.commit()
    pid = fix(env.conn, ("person", "A"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pid)[late] == "folder"


def test_unfixed_destination_has_no_person_files(env):
    a = env.folder("person", "A", [1] * 5 + [2])
    env.folder("person", "B", [2] * 5)
    env.build()
    record(env.conn, kind="file", a=("person", "B"), file_id=a[5], verdict="same", score=0.8, now=NOW)
    pa = fix(env.conn, ("person", "A"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert a[5] not in reasons(env, pa)  # B has no number yet: the file waits, it does not stay with A
    pb = fix(env.conn, ("person", "B"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pb)[a[5]] == "file"


def test_pre_files_get_no_person_through_1b(env):  # stage 3: Pre files reach a person only through their lumps
    env.folder("person", "A", [1] * 6)
    b = env.folder("unsorted", "B", [1] * 4 + [None])
    env.build()
    pid = fix(env.conn, ("person", "A"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    got = reasons(env, pid)
    assert not set(b) & set(got)
    assert env.conn.execute("SELECT COUNT(*) FROM person_files WHERE file_id IN ({})".format(",".join(map(str, b)))).fetchone()[0] == 0


def test_kind_fixed_person_folder_files_go_by_main_person(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("person", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=97.5, root="person")  # both people mainly in it
    env.build()
    record(env.conn, kind="kind", a=("person", "M"), verdict="mixed", score=None, now=NOW)
    pa, pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    st = refresh(env.conn, env.face_store, env.settings)
    row = env.conn.execute("SELECT p.reason, c.persons FROM person_files p JOIN combos c ON c.id=p.combo_id"
                           " WHERE p.file_id=?", (fid,)).fetchone()
    assert tuple(row) == ("combo", f"{min(pa, pb)},{max(pa, pb)}") and st["combos"] == 1


def two_people_file(env, folder, big=100.0, small=90.0, root="genre"):
    fid = env.add_media(root, f"{folder}\\two.jpg")
    env.add_face(fid, env.vec(1), idx=0, px=big)
    env.add_face(fid, env.vec(2), idx=0, px=small)
    return fid


def test_single_folder_two_people_stays_with_person(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    fid = two_people_file(env, "A", root="person")
    env.build()
    pa, pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    st = refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pa)[fid] == "majority" and fid not in reasons(env, pb) and st["combos"] == 0


def test_mixed_folder_main_person(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("genre", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=30.0)
    env.build()
    pa, pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert reasons(env, pa)[fid] == "main" and fid not in reasons(env, pb)


def test_two_main_people_make_combo(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("genre", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=97.5)  # area ratio 0.95
    env.build()
    pa, pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    st = refresh(env.conn, env.face_store, env.settings)
    combo = env.conn.execute("SELECT persons, number FROM combos").fetchone()
    assert st["combos"] == 1 and combo[0] == f"{min(pa, pb)},{max(pa, pb)}" and combo[1] is None
    assert tuple(env.conn.execute("SELECT reason, combo_id IS NOT NULL FROM person_files WHERE file_id=?", (fid,)).fetchone()) == ("combo", 1)


def test_borderline_waits_for_choice(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    env.folder("genre", "M", [3, 4, 5, 6])
    fid = two_people_file(env, "M", big=100.0, small=74.2)  # area ratio 0.55
    env.build()
    pa, _pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    st = refresh(env.conn, env.face_store, env.settings)
    assert st["pending_main"] == 1 and fid not in reasons(env, pa)
    choose_main(env.conn, fid, [pa], NOW)
    st = refresh(env.conn, env.face_store, env.settings)
    assert st["pending_main"] == 0 and reasons(env, pa)[fid] == "main"


def test_single_people(env):
    env.folder("person", "A", [1] * 6)
    env.folder("genre", "S", [7])
    env.build()
    record(env.conn, kind="kind", a=("genre", "S"), verdict="single", score=None, now=NOW)
    env.build()
    keys = [c["key"] for c in single_people(env.conn)]
    assert keys == [("genre", "S")]


def test_an_old_file_verdict_on_a_pre_file_gives_no_person(env):
    env.folder("person", "A", [1] * 6)
    m = env.folder("unsorted", "M", [1, 2, 3, 4])
    env.build()
    record(env.conn, kind="file", a=("person", "A"), file_id=m[0], verdict="same", score=0.8, now=NOW)
    pid = fix(env.conn, ("person", "A"), NOW)
    refresh(env.conn, env.face_store, env.settings)
    assert m[0] not in reasons(env, pid)


def _stale_pre_folder(env, rel, files, kind, has_face=1, in_majority=1):
    """people_folders / people_members rows for a Pre folder, as an older 1b build that still read Pre left them."""
    fid = env.conn.execute("INSERT INTO people_folders(root, rel_dir, n_files, n_faced, n_faceless, est_kind)"
                           " VALUES ('unsorted', ?, ?, ?, 0, ?)", (rel, len(files), len(files), kind)).lastrowid
    env.conn.executemany("INSERT INTO people_members(file_id, folder_id, has_face, in_majority) VALUES (?,?,?,?)",
                         [(f, fid, has_face, in_majority) for f in files])
    env.conn.commit()


def test_stale_1b_rows_of_a_pre_folder_give_no_person(env):  # majority / faceless loop
    env.folder("person", "A", [1] * 6)
    b = env.folder("unsorted", "B", [1] * 4 + [None])
    env.build()
    pid = fix(env.conn, ("person", "A"), NOW)
    _stale_pre_folder(env, "B", b, "single")
    env.conn.execute("INSERT INTO person_folders(person_id, root, rel_dir) VALUES (?, 'unsorted', 'B')", (pid,))
    env.conn.commit()
    refresh(env.conn, env.face_store, env.settings)
    assert not set(b) & set(reasons(env, pid))


def test_stale_1b_rows_of_a_pre_folder_give_no_main_person(env):
    env.folder("person", "A", [1] * 6)
    env.folder("person", "B", [2] * 6)
    fid = two_people_file(env, "M", big=100.0, small=30.0, root="unsorted")
    env.build()
    pa, pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    _stale_pre_folder(env, "M", [fid], "mixed", in_majority=0)
    refresh(env.conn, env.face_store, env.settings)
    assert fid not in reasons(env, pa) and fid not in reasons(env, pb)
    assert env.conn.execute("SELECT COUNT(*) FROM main_pending WHERE file_id=?", (fid,)).fetchone()[0] == 0
