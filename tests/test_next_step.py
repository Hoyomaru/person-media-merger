"""The one next step, shared by the menu and the home page (spec 2026-11-23-next-step 5.1, in the owner's order of
spec 2026-11-27-current-flow: Pre to the person root, then the people, then the duplicates)."""
from __future__ import annotations

from pmm.next_step import PROGRESS, Counts, next_step, progress

ZERO_PRE = dict(pre_groups=0, pre_faceless=0, pre_main=0, pre_scene=0, pre_match=0)
S = dict(structure=True)


def test_rows_in_order():  # each case: the counts that make row N the first, and (stage, kind, target)
    cases = [
        (Counts(moves_unfinished=1, pending=5), ("重複を退避", "screen", "/moves")),
        (Counts(db_missing=True), ("準備", "menu", "scan")),
        (Counts(pending=3), ("準備", "menu", "analyze")),
        (Counts(people_due=True, pre_files=3), ("準備", "menu", "people")),
        (Counts(lookup_due="none", pre_files=3), ("準備", "menu", "lookup")),
        (Counts(pre_files=3, people_open=4, dups_search_due=True, dups_open=2), ("Pre を人物別へ", "menu", "watch")),
        (Counts(people_open=4, people_lane="mix", dups_search_due=True), ("統合", "screen", "/people?lane=mix")),
        (Counts(dups_search_due=True, dups_open=1), ("重複を決める", "menu", "dups")),
        (Counts(dups_open=1, dups_lane="normal", dups_unmoved=2), ("重複を決める", "screen", "/dups?lane=normal")),
        (Counts(dups_unmoved=2, **S, uncategorized=3), ("重複を退避", "screen", "/moves/preview?kind=dup_retreat")),
        (Counts(**ZERO_PRE, **S, tags_due="古い", uncategorized=2), ("新しい構成", "menu", "tags")),
        (Counts(**ZERO_PRE, **S, uncategorized=2, person_to_move=1), ("新しい構成", "screen", "/structure")),
        (Counts(**ZERO_PRE, **S, person_to_move=5, rest_ready=3), ("新しい構成", "screen", "/moves/preview?kind=person_move")),
        (Counts(**ZERO_PRE, **S, rest_ready=3, unknown_to_move=1),
         ("新しい構成", "screen", "/moves/preview?kind=person_move&unknown=1")),
        (Counts(**ZERO_PRE, **S, unknown_to_move=1), ("新しい構成", "screen", "/moves/preview?kind=person_move&unknown=1")),
    ]
    for c, want in cases:
        s = next_step(c)
        assert (s.stage, s.kind, s.target) == want, c


def test_nothing_to_do():
    s = next_step(Counts(files=10, **ZERO_PRE))
    assert (s.kind, s.stage) == ("none", "") and "追加分をまとめて取り込む" in s.why


def test_duplicates_wait_until_pre_is_empty_and_the_people_are_decided():  # the owner's order, 2026-11-27
    assert next_step(Counts(pre_files=1, dups_open=5, dups_unmoved=3)).target == "watch"
    assert next_step(Counts(people_open=1, dups_open=5, dups_unmoved=3)).target.startswith("/people")


def test_new_structure_steps_only_with_a_target_dir():  # spec 2026-11-27-current-flow 1
    for kw in (dict(tags_due="古い"), dict(uncategorized=2), dict(main_pending=1), dict(person_to_move=4),
               dict(unknown_to_move=1), dict(**ZERO_PRE, rest_ready=3)):
        assert next_step(Counts(**kw)).kind == "none", kw
        assert next_step(Counts(**kw, **S)).stage == "新しい構成", kw


def test_rest_never_while_b_still_asks():  # Review Focus 3, spec 6
    for left in (dict(people_open=1), dict(pre_match=1), dict(dups_open=1), dict(pre_groups=1)):
        assert "unknown=1" not in next_step(Counts(**{**ZERO_PRE, **left}, **S, rest_ready=5)).target
    assert "unknown=1" not in next_step(Counts(pre_undecided=3, **S, rest_ready=5)).target  # Pre counts unknown


def test_missing_or_stale_lookup_asks_for_pmm_lookup():  # spec 2026-11-23-pre-lookup 7
    for due in ("none", "stale"):
        s = next_step(Counts(lookup_due=due, pre_groups=0))
        assert (s.kind, s.target) == ("menu", "lookup") and s.why


def test_old_pre_screens_are_not_recommended():  # spec 2026-11-23-pre-lookup 7
    s = next_step(Counts(pre_groups=5, pre_faceless=1, pre_main=1, pre_scene=1, pre_match=2, pre_due="stale",
                         pre_undecided=12, dups_open=3))
    assert s.target == "/dups?lane=normal"


def test_why_has_counts_only():
    assert "1,766" in next_step(Counts(dups_open=1766)).why
    assert "2,048" in next_step(Counts(pre_files=2048)).why


def test_progress_rows():
    c = Counts(pre_files=12, people_open=3, dups_open=7)
    rows = progress(c, next_step(c))
    assert [r.stage for r in rows] == list(PROGRESS)
    assert [r.state for r in rows] == ["いまここ", "まだ", "まだ", "済み"]
    assert rows[0].detail == "Pre に 12 件" and rows[0].url == "/pre/by-person"


def test_progress_has_the_new_structure_only_with_a_target_dir():
    c = Counts(**S, uncategorized=4)
    rows = progress(c, next_step(c))
    assert [r.stage for r in rows] == list(PROGRESS) + ["新しい構成"]
    assert rows[-1].state == "いまここ" and "4" in rows[-1].detail


def test_main_people_checks_come_before_the_person_move():  # final review, Important 2
    s = next_step(Counts(**ZERO_PRE, **S, main_pending=2, person_to_move=5))
    assert (s.stage, s.kind, s.target) == ("新しい構成", "screen", "/structure/main") and "2" in s.why
    assert next_step(Counts(**ZERO_PRE, **S, uncategorized=1, main_pending=2)).target == "/structure"
