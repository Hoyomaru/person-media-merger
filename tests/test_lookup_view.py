"""Spec 2026-11-23-pre-lookup 5.3, 5.4: what the lookup window shows for a folder or a selection (pure)."""
from __future__ import annotations

import pytest

from pmm.config import LookupSettings
from pmm.lookup.index import LookupIndex, Person
from pmm.lookup.view import next_candidate_folder, to_pre_rel, view_for

PRE = r"\\HOST\Share\Pre"
X = ("人物別", r"あ\X")
Y = ("人物別", r"か\Y")


def index(files: dict[str, tuple[bool, list[tuple[tuple[str, str], float]] | None]], people=None) -> LookupIndex:
    """files: rel path -> (analysed, rows or None for no face)."""
    got, rows = {}, {}
    for i, (rel, (done, r)) in enumerate(sorted(files.items()), 1):
        got[("Pre", rel.lower())] = (i, done)
        if r:
            rows[i] = [tuple(x) + (None,) * (4 - len(x)) for x in r]
    people = people or {X: Person("X", (r"\\HOST\Share\人物別\あ\X",), ""),
                        Y: Person("Y", (r"\\HOST\Share\人物別\か\Y",), "")}
    return LookupIndex(roots={"Pre": PRE}, files=got, rows=rows, people=people, lookup=LookupSettings())


def folder(name, n, person=None, score=0.75, faceless=0, unanalysed=0, others=0, other_score=0.75):
    out = {}
    for i in range(n):
        out[f"{name}\\f{i}.jpg"] = (True, [(person, score)] if person and i >= others else [(Y, other_score)])
    for i in range(faceless):
        out[f"{name}\\n{i}.jpg"] = (True, None)
    for i in range(unanalysed):
        out[f"{name}\\u{i}.jpg"] = (False, None)
    return out


def test_folder_with_one_person():
    ix = index(folder("trip", 10, X, others=2, faceless=3, unanalysed=1))
    v = view_for(ix, PRE + r"\trip", [])
    assert v.state == "ok" and v.title == "trip" and v.has_candidate
    assert (v.cands[0].name, v.cands[0].level, v.cands[0].n_files) == ("X", "高", 8)
    assert v.cands[0].folders == (r"\\HOST\Share\人物別\あ\X",)
    assert (v.n_face_files, v.n_faceless, v.n_unanalyzed) == (10, 3, 1)


def test_mid_level_and_share():
    files = folder("a", 10, None, other_score=0.5)  # 10 face files, none at mid
    files.update({"a\\x0.jpg": (True, [(X, 0.65)]), "a\\x1.jpg": (True, [(X, 0.65)])})
    v = view_for(index(files), PRE + r"\a", [])
    assert v.cands[0].name == "X" and v.cands[0].level == "中" and v.cands[0].n_files == 2
    assert not v.has_candidate  # 2 of 12 is under 30%


def test_single_face_file_folder():
    v = view_for(index({"a\\x.jpg": (True, [(X, 0.62)])}), PRE + r"\a", [])
    assert v.has_candidate and v.cands[0].level == "中"


def test_below_mid_is_no_candidate():
    v = view_for(index(folder("a", 5, X, score=0.55)), PRE + r"\a", [])
    assert v.cands == () and not v.has_candidate and v.n_face_files == 5


def test_subfolders_count_for_the_opened_folder():
    files = folder(r"a\b", 3, X)
    files.update(folder(r"a\c", 3, X))
    assert view_for(index(files), PRE + r"\a", []).cands[0].n_files == 6


def test_folder_not_in_db_says_not_imported():  # Review Focus 2
    v = view_for(index(folder("a", 3, X)), PRE + r"\new", [])
    assert v.state == "not_imported" and not v.has_candidate


@pytest.mark.parametrize("path", [PRE + "\\a\\", r"\\host\share\pre\A", "//host/share/Pre/a"])
def test_paths_map_to_pre_however_written(path):  # Review Focus 1
    ix = index(folder("a", 3, X))
    assert to_pre_rel(ix, path) == ("Pre", "a")
    assert view_for(ix, path, []).cands[0].name == "X"


def test_pre_root_itself_and_other_roots():
    ix = index(folder("a", 3, X))
    assert to_pre_rel(ix, PRE) == ("Pre", "")
    assert view_for(ix, PRE, []).cands[0].n_files == 3
    assert to_pre_rel(ix, r"\\HOST\Share\人物別\あ") is None
    assert view_for(ix, r"\\HOST\Share\人物別\あ", []).state == "outside"
    assert view_for(ix, None, []).state == "outside"


def test_mixed_selection():  # Review Focus 3
    ix = index(folder("a", 4, X))
    sel = [PRE + r"\a\f0.jpg", PRE + r"\a\f1.jpg", PRE + r"\a\notes.txt", r"C:\Users\x\y.jpg"]
    v = view_for(ix, PRE + r"\a", sel)
    assert v.state == "ok" and v.title == "4 件を選択" and v.cands[0].n_files == 2 and v.n_face_files == 2


def test_selected_folder_counts_its_files():
    files = folder(r"a\b", 3, X)
    files.update(folder(r"a\c", 3, Y))
    v = view_for(index(files), PRE + r"\a", [PRE + r"\a\b"])
    assert v.cands[0].name == "X" and v.cands[0].n_files == 3


def test_one_selected_file_shows_its_top_people():
    ix = index({"a\\x.jpg": (True, [(X, 0.72), (Y, 0.61), (("人物別", "Z"), 0.5)])})
    v = view_for(ix, PRE + r"\a", [PRE + r"\a\x.jpg"])
    assert [(c.name, c.level) for c in v.cands] == [("X", "高"), ("Y", "中")] and v.has_candidate


def test_one_person_with_two_folders_lists_both():
    people = {X: Person("X", (r"\\HOST\Share\人物別\あ\X", r"\\HOST\Share\人物別\あ\X2"), "")}
    v = view_for(index(folder("a", 3, X), people), PRE + r"\a", [])
    assert len(v.cands[0].folders) == 2


def test_kind_word_is_shown():
    people = {X: Person("X", (r"\\HOST\Share\人物別\あ\X",), "寄せ集め")}
    assert view_for(index(folder("a", 3, X), people), PRE + r"\a", []).cands[0].kind_word == "寄せ集め"


def test_next_candidate_wraps():
    files = folder("a", 3, X)
    files.update(folder("b", 3, None, other_score=0.4))  # no candidate
    files.update(folder("c", 3, X))
    ix = index(files)
    assert next_candidate_folder(ix, PRE + r"\a") == PRE + r"\c"
    assert next_candidate_folder(ix, PRE + r"\c") == PRE + r"\a"
    assert next_candidate_folder(ix, None) == PRE + r"\a"
    assert next_candidate_folder(index(folder("b", 3, None, other_score=0.4)), None) is None


def test_index_load_from_db(tmp_path):
    from pmm.lookup.build import build_lookup
    from tests.structure_fixtures import NOW, StructureEnv

    env = StructureEnv(tmp_path)
    try:
        env.folder("person", "A", [1] * 4)
        env.build()
        env.folder("unsorted", "X", [1, 1, None])
        build_lookup(env.conn, env.settings, env.face_store, now=lambda: NOW, use_gpu=False)
        ix = LookupIndex.load(env.settings)
        pre = next(r.path for r in env.settings.roots if r.kind == "unsorted")
        v = view_for(ix, pre + r"\X", [])
        assert v.state == "ok" and v.cands[0].name == "A" and v.cands[0].n_files == 2 and v.n_faceless == 1
        assert v.cands[0].folders[0].endswith("A") and ix.run_at == NOW
    finally:
        env.face_store.close()


# final review (Important 3-5)


def test_folder_with_only_unanalysed_files_is_not_no_candidate():
    v = view_for(index(folder("a", 0, None, unanalysed=4)), PRE + r"\a", [])
    assert v.state == "not_analysed" and not v.has_candidate and v.n_unanalyzed == 4


def test_selection_outside_pre_is_outside():
    v = view_for(index(folder("a", 3, X)), r"\\HOST\Share\人物別\あ", [r"\\HOST\Share\人物別\あ\x.jpg"])
    assert v.state == "outside"


def test_large_selection_of_unknown_items_is_fast():
    import time

    files = {}
    for d in range(600):
        files.update(folder(f"d{d}", 100, X))
    ix = index(files)
    sel = [PRE + rf"\d1\side{i}.xmp" for i in range(1000)]
    t0 = time.perf_counter()
    v = view_for(ix, PRE + r"\d1", sel)
    assert time.perf_counter() - t0 < 0.1
    assert v.state == "not_imported"
    t0 = time.perf_counter()
    assert view_for(ix, PRE, []).n_face_files == 60000
    assert time.perf_counter() - t0 < 0.3


def test_candidate_carries_its_best_face_pair():
    files = {r"a\f0.jpg": (True, [(X, 0.7, 11, 21)]), r"a\f1.jpg": (True, [(X, 0.8, 12, 22)]),
             r"a\f2.jpg": (True, [(X, 0.65, 13, 23)])}
    c = view_for(index(files), PRE + r"\a", []).cands[0]
    assert (c.pre_face, c.ref_face) == (12, 22)


def test_files_in_view_matches_the_view():
    from pmm.lookup.view import files_in_view

    files = folder("a", 4, X, faceless=2, unanalysed=1)
    files.update(folder("a\\sub", 2, X))
    files.update(folder("b", 3, X))
    ix = index(files)
    got = files_in_view(ix, PRE + r"\a", [])
    v = view_for(ix, PRE + r"\a", [])
    assert len(got) == v.n_face_files + v.n_faceless + v.n_unanalyzed == 9
    assert v.scope_folders == (PRE + r"\a",)
    sel = [PRE + r"\a\f0.jpg", PRE + r"\b"]
    assert len(files_in_view(ix, PRE + r"\a", sel)) == 4
    assert view_for(ix, PRE + r"\a", sel).scope_folders == (PRE + r"\b",)  # a selected file is not a folder to clean
    assert files_in_view(ix, r"\\HOST\Share\人物別", []) == []


def test_candidate_knows_where_it_goes():
    c = view_for(index(folder("a", 3, X), {X: Person("X", (r"\\HOST\Share\人物別\あ\X",), "", r"\\HOST\Share\人物別\あ\X")}),
                 PRE + r"\a", []).cands[0]
    assert c.person == X and c.dest == r"\\HOST\Share\人物別\あ\X"


def test_rows_made_before_version_18_ask_for_a_rebuild(tmp_path):
    """Rows from a lookup run before the face pairs existed: the window's banner says to run pmm lookup again,
    instead of grey squares with no word why."""
    from pmm.lookup.build import build_lookup
    from pmm.lookup.window import DUE_WORDS
    from tests.structure_fixtures import NOW, StructureEnv

    env = StructureEnv(tmp_path)
    try:
        env.folder("person", "A", [1] * 4)
        env.build()
        env.folder("unsorted", "X", [1])
        build_lookup(env.conn, env.settings, env.face_store, now=lambda: NOW, use_gpu=False)
        assert LookupIndex.load(env.settings).due is None
        env.conn.execute("UPDATE lookup_files SET q_face_id=NULL, ref_face_id=NULL")  # as migrated from version 17
        env.conn.commit()
        due = LookupIndex.load(env.settings).due
        assert due == "faces" and "メニューの 7" in DUE_WORDS[due]
    finally:
        env.face_store.close()


# ---- B2 (spec 2026-11-27-lookup-same-files): a file with the same content in a person's folder


def with_same(ix: LookupIndex, rels: dict[str, list]) -> LookupIndex:
    same = {ix.files[("Pre", rel.lower())][0]: tuple(ps) for rel, ps in rels.items()}
    return LookupIndex(roots=ix.roots, files=ix.files, rows=ix.rows, people=ix.people, lookup=ix.lookup, same=same)


def test_same_files_make_a_candidate_without_faces():
    ix = with_same(index(folder("dl", 0, faceless=10)), {r"dl\n0.jpg": [X], r"dl\n1.jpg": [X]})
    v = view_for(ix, PRE + r"\dl", [])
    assert v.has_candidate and v.cands[0].name == "X"
    assert (v.cands[0].n_same, v.cands[0].n_files, v.cands[0].level) == (2, 2, "")
    assert next_candidate_folder(ix, None) == PRE + r"\dl"


def test_same_files_add_to_the_faces_of_a_person():
    files = folder("dl", 3, Y)
    files.update({rf"dl\s{i}.jpg": (True, None) for i in range(5)})
    ix = with_same(index(files), {rf"dl\s{i}.jpg": [X] for i in range(5)})
    v = view_for(ix, PRE + r"\dl", [])
    assert [c.name for c in v.cands] == ["X", "Y"] and v.cands[0].n_same == 5 and v.cands[1].n_files == 3
    assert v.has_candidate


def test_more_face_files_still_lead():
    files = folder("dl", 8, Y)
    files[r"dl\s.jpg"] = (True, None)
    ix = with_same(index(files), {r"dl\s.jpg": [X]})
    v = view_for(ix, PRE + r"\dl", [])
    assert v.cands[0].name == "Y" and v.cands[1].name == "X" and v.cands[1].n_same == 1


def test_one_selected_file_with_a_same_file_lists_that_person_first():
    files = {r"dl\a.jpg": (True, [(Y, 0.75)])}
    ix = with_same(index(files), {r"dl\a.jpg": [X]})
    v = view_for(ix, PRE + r"\dl", [PRE + r"\dl\a.jpg"])
    assert [c.name for c in v.cands] == ["X", "Y"] and v.cands[0].n_same == 1 and v.has_candidate


def test_index_load_finds_same_files(tmp_path):
    from tests.structure_fixtures import StructureEnv

    env = StructureEnv(tmp_path)
    try:
        ids = env.folder("person", "A", [1] * 2)
        env.build()
        pre_ids = env.folder("unsorted", "X", [None, None, None])
        env.conn.execute("UPDATE files SET full_hash='b2:same', kind='image' WHERE id IN (?, ?)", (ids[0], pre_ids[0]))
        env.conn.execute("UPDATE files SET fp='9:vid', kind='video' WHERE id IN (?, ?)", (ids[1], pre_ids[1]))
        env.conn.execute("UPDATE files SET full_hash='b2:gone', present=0 WHERE id=?", (ids[1],))
        env.conn.execute("UPDATE files SET full_hash='b2:gone' WHERE id=?", (pre_ids[2],))
        env.conn.commit()
        ix = LookupIndex.load(env.settings)
        assert set(ix.same) == {pre_ids[0]}
        pre = next(r.path for r in env.settings.roots if r.kind == "unsorted")
        v = view_for(ix, pre + r"\X", [])
        assert v.has_candidate and v.cands[0].name == "A" and v.cands[0].n_same == 1 and v.cands[0].dest.endswith("A")
        env.conn.execute("UPDATE files SET present=1 WHERE id=?", (ids[1],))
        env.conn.commit()
        assert set(LookupIndex.load(env.settings).same) == {pre_ids[0], pre_ids[1]}
    finally:
        env.face_store.close()
