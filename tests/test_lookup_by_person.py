"""Spec 2026-11-27-pre-by-person 4.1: the Pre folders grouped under their top candidate, in tiers (pure)."""
from __future__ import annotations

from pmm.lookup.by_person import folder_mark, group_by_person
from tests.test_lookup_view import X, Y, folder, index


def groups(ix):
    return {g.person: g for g in group_by_person(ix)}


def test_folder_goes_under_its_top_candidate_only():
    got = groups(index(folder("trip", 10, X, others=2)))
    assert list(got) == [X]
    assert [r.path.rsplit("\\", 1)[-1] for r in got[X].rows] == ["trip"]


def test_folder_without_candidate_is_left_out():
    files = folder("mixed", 10, X, others=9, other_score=0.5)  # X 1 of 10: no candidate
    files.update(folder("bare", 0, faceless=4))
    assert group_by_person(index(files)) == []


def test_tiers():
    files = {}
    files.update(folder("only", 4, X))  # 高, one candidate → 確実
    files.update(folder("two", 6, X, others=2))  # 高 with Y second → 高
    files.update(folder("mid", 4, X, score=0.65))  # 中
    files.update(folder("same", 3, X, score=0.65))
    ix = index(files)
    same_fid = ix.files[("Pre", "same\\f0.jpg")][0]
    ix.same[same_fid] = (X,)
    rows = {r.path.rsplit("\\", 1)[-1]: r for r in groups(ix)[X].rows}
    assert {k: r.tier for k, r in rows.items()} == {"only": "確実", "same": "確実", "two": "高", "mid": "中"}
    assert rows["two"].second == "Y" and rows["only"].second == ""
    assert [r.tier for r in groups(ix)[X].rows] == ["確実", "確実", "高", "中"]


def test_direct_files_only():
    files = {"trip\\a.jpg": (True, [(X, 0.8)]), "trip\\sub\\b.jpg": (True, [(X, 0.8)])}
    ix = index(files)
    rows = {r.key[1]: r for r in groups(ix)[X].rows}
    assert set(rows) == {"trip", "trip\\sub"}
    assert rows["trip"].fids == (ix.files[("Pre", "trip\\a.jpg")][0],)


def test_tie_goes_to_one_person():  # Review Focus 1
    files = {f"t\\x{i}.jpg": (True, [(X, 0.8)]) for i in range(3)}
    files.update({f"t\\y{i}.jpg": (True, [(Y, 0.8)]) for i in range(3)})
    got = groups(index(files))
    assert sum(len(g.rows) for g in got.values()) == 1


def test_people_order_and_counts():
    files = {}
    files.update(folder("y1", 3, Y))
    files.update(folder("y2", 3, Y))
    files.update(folder("x1", 9, X))
    files.update(folder("x2", 4, X, score=0.65))
    got = group_by_person(index(files))
    assert [g.person for g in got] == [Y, X]
    assert got[0].count("確実") == (2, 6)
    assert got[1].count("確実") == (1, 9) and got[1].count("中") == (1, 4) and got[1].count("高") == (0, 0)


def test_mark_changes_with_files():
    assert folder_mark([1, 2]) == folder_mark([2, 1])
    assert folder_mark([1, 2]) != folder_mark([1, 3])


def test_one_same_file_in_a_big_folder_is_not_sure():  # final review: 確実 needs the folder's share too
    files = folder("big", 10, Y, score=0.5)  # faces below mid: no face candidate
    ix = index(files)
    ix.same[ix.files[("Pre", "big\\f0.jpg")][0]] = (X,)
    (g,) = group_by_person(ix)
    assert g.person == X and g.rows[0].tier == "中"


def test_close_runner_up_is_not_sure():  # 2026-11-29: one file at 0.72 with Y at 0.70 was 確実 for X
    files = {"close\\f.jpg": (True, [(X, 0.72), (Y, 0.70)]), "clear\\f.jpg": (True, [(X, 0.82), (Y, 0.70)])}
    rows = {r.key[1]: r for r in groups(index(files))[X].rows}
    assert rows["close"].tier == "高" and rows["clear"].tier == "確実"
    assert rows["close"].second == "Y"  # the file's runner-up is named, so the row shows who else it may be


def test_own_subfolder_is_not_the_runner_up():  # 2026-11-29: kanon\健全 was named second to kanon
    sub = ("人物別", r"あ\X\健全")
    rows = groups(index({r"a\f.jpg": (True, [(X, 0.95), (sub, 0.90), (Y, 0.60)])}))[X].rows
    assert rows[0].tier == "確実" and rows[0].second == "Y"


def test_close_runner_up_is_marked_close():  # 2026-11-29: the owner wants these unticked at first
    files = {r"close\f.jpg": (True, [(X, 0.72), (Y, 0.70)]), r"clear\f.jpg": (True, [(X, 0.82), (Y, 0.70)])}
    rows = {r.key[1]: r for r in groups(index(files))[X].rows}
    assert rows["close"].close and not rows["clear"].close


def test_only_the_persons_files_are_taken():  # 2026-11-29: faceless and other people stay in Pre
    files = folder("mix", 4, X, others=2)  # f0, f1 are Y's; f2, f3 X's
    files.update(folder("mix", 0, faceless=2, unanalysed=1))
    files[r"mix\low.jpg"] = (True, [(X, 0.5)])  # below mid: not counted for X
    ix = index(files)
    ix.same[ix.files[("Pre", r"mix\n0.jpg")][0]] = (X,)  # a same file of X: certain, taken
    (r,) = groups(ix)[X].rows
    names = {rel.rsplit("\\", 1)[-1] for (_, rel), (fid, _) in ix.files.items() if fid in r.take}
    assert names == {"f2.jpg", "f3.jpg", "n0.jpg"} and len(r.fids) == 8
    assert groups(ix)[X].count(r.tier) == (1, 3)


def test_file_words_say_why_each_file_moves_or_stays():  # 2026-11-29: the folder's contents on the page
    from pmm.lookup.by_person import file_words

    files = {r"m\a.jpg": (True, [(X, 0.8)]), r"m\b.jpg": (True, [(X, 0.8)]), r"m\c.jpg": (True, [(Y, 0.8)]),
             r"m\d.jpg": (True, [(X, 0.5)]), r"m\e.jpg": (True, None), r"m\f.jpg": (False, None)}
    ix = index(files)
    (r,) = groups(ix)[X].rows
    got = {ix_rel(ix, fid): (word, take) for fid, word, take in file_words(ix, r)}
    assert got == {"a.jpg": ("X", True), "b.jpg": ("X", True), "c.jpg": ("Y", False),
                   "d.jpg": ("似た人なし", False), "e.jpg": ("顔なし", False), "f.jpg": ("未解析", False)}


def ix_rel(ix, fid):
    return next(rel.rsplit("\\", 1)[-1] for (_, rel), (f, _) in ix.files.items() if f == fid)
