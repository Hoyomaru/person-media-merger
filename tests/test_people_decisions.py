from __future__ import annotations

import pytest

from pmm.db import open_db
from pmm.people.decisions import (Conflict, Persons, file_verdicts, kind_overrides, mix_verdicts, record,
                                  split_preview, undo, would_conflict)

A, B, C, D = (("person", x) for x in "ABCD")
NOW = "2026-11-14T10:00:00"


@pytest.fixture
def conn(tmp_path):
    c = open_db(tmp_path / "pmm.sqlite")
    yield c
    c.close()


def pair(conn, a, b, verdict, score=0.6):
    return record(conn, kind="pair", a=a, b=b, verdict=verdict, score=score, now=NOW)


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM people_decisions").fetchone()[0]


def test_same_chains_into_one_person(conn):
    pair(conn, A, B, "same")
    pair(conn, B, C, "same")
    p = Persons.load(conn)
    assert p.person_of(A) == p.person_of(B) == p.person_of(C) == A
    assert sorted(p.folders_of(p.person_of(C))) == [A, B, C]
    assert p.person_of(D) == D and p.folders_of(D) == [D]


def test_different_between_persons(conn):
    pair(conn, A, B, "same")
    pair(conn, C, B, "different")
    p = Persons.load(conn)
    assert p.different(p.person_of(A), p.person_of(C))
    assert not p.different(p.person_of(A), p.person_of(D))


def test_conflict_is_refused_and_nothing_written(conn):
    pair(conn, A, B, "same")
    pair(conn, B, C, "different")
    assert would_conflict(conn, A, C) == (2, 1)
    with pytest.raises(Conflict) as e:
        pair(conn, A, C, "same")
    assert "別" in str(e.value) and "person" not in str(e.value)
    assert count(conn) == 2


def test_redeciding_replaces(conn):
    first = pair(conn, A, B, "same")
    second = pair(conn, B, A, "different")
    assert count(conn) == 1
    row = conn.execute("SELECT id, verdict, a_dir, b_dir FROM people_decisions").fetchone()
    assert tuple(row) == (second, "different", "A", "B")
    assert first == second


def test_undo_removes_only_that_decision(conn):
    ab = pair(conn, A, B, "same")
    pair(conn, B, C, "different")
    gone = undo(conn, ab)
    assert gone["verdict"] == "same" and count(conn) == 1
    assert undo(conn, ab) is None
    assert Persons.load(conn).person_of(B) == B


def test_split_preview(conn):
    pair(conn, A, B, "same")
    bc = pair(conn, B, C, "same")
    assert split_preview(conn, bc) == (2, 1)
    ca = pair(conn, C, A, "same")  # now a triangle: removing one edge splits nothing
    assert split_preview(conn, ca) is None
    diff = pair(conn, A, D, "different")
    assert split_preview(conn, diff) is None


def test_missing_folder_keeps_link(conn):
    pair(conn, A, B, "same")
    pair(conn, A, C, "same")
    p = Persons.load(conn)
    assert p.person_of(B) == p.person_of(C)


def test_file_mix_and_kind_verdicts(conn):
    record(conn, kind="file", a=A, file_id=7, file_fp="x", verdict="same", score=0.7, now=NOW)
    record(conn, kind="mix", a=B, file_id=8, verdict="outsider", score=0.1, now=NOW)
    record(conn, kind="kind", a=C, verdict="single", score=None, now=NOW)
    assert file_verdicts(conn) == {7: ("same", A)}
    assert mix_verdicts(conn) == {8: ("outsider", B)}
    assert kind_overrides(conn) == {C: "single"}


def test_bad_verdict_is_rejected(conn):
    with pytest.raises(ValueError):
        record(conn, kind="pair", a=A, b=B, verdict="member", score=None, now=NOW)
    with pytest.raises(ValueError):
        record(conn, kind="kind", a=A, verdict="few", score=None, now=NOW)


def test_file_same_against_another_folder_replaces(conn):
    record(conn, kind="file", a=A, file_id=7, verdict="same", score=0.7, now=NOW)
    record(conn, kind="file", a=B, file_id=7, verdict="same", score=0.6, now=NOW)
    assert file_verdicts(conn) == {7: ("same", B)} and count(conn) == 1


def test_file_different_is_kept_per_folder_and_same_replaces(conn):
    from pmm.people.decisions import file_rejections
    record(conn, kind="file", a=A, file_id=7, verdict="different", score=0.5, now=NOW)
    record(conn, kind="file", a=B, file_id=7, verdict="different", score=0.4, now=NOW)
    assert file_verdicts(conn) == {} and file_rejections(conn) == {7: {A, B}}
    record(conn, kind="file", a=C, file_id=7, verdict="same", score=0.6, now=NOW)
    assert file_verdicts(conn) == {7: ("same", C)}


def test_pair_different_can_be_changed_to_same(conn):
    pair(conn, A, B, "different")
    pair(conn, B, A, "same")
    assert count(conn) == 1 and Persons.load(conn).person_of(B) == Persons.load(conn).person_of(A)


def test_different_inside_one_person_is_refused(conn):
    pair(conn, A, B, "same")
    pair(conn, B, C, "same")
    with pytest.raises(Conflict) as e:
        pair(conn, A, C, "different")
    assert "同じ人" in str(e.value) and count(conn) == 2


def test_same_pair_can_be_changed_to_different(conn):
    pair(conn, A, B, "same")
    pair(conn, A, B, "different")
    assert count(conn) == 1 and not Persons.load(conn).person_of(A) == Persons.load(conn).person_of(B)


def test_replaced_by_lists_what_a_decision_overwrites(conn):
    from pmm.people.decisions import replaced_by
    pair(conn, A, B, "different")
    assert [r["verdict"] for r in replaced_by(conn, kind="pair", a=B, b=A, verdict="same")] == ["different"]
    assert replaced_by(conn, kind="pair", a=A, b=C, verdict="same") == []
    record(conn, kind="file", a=A, file_id=7, verdict="same", score=0.7, now=NOW)
    record(conn, kind="file", a=B, file_id=7, verdict="different", score=0.5, now=NOW)
    got = replaced_by(conn, kind="file", a=C, file_id=7, verdict="same")
    assert {(r["a_dir"], r["verdict"]) for r in got} == {("A", "same")}


def test_persons_join_in_memory_matches_a_reload():
    from pmm.people.decisions import Persons
    A, B, C, D, E = (("r", x) for x in "ABCDE")
    p = Persons([(A, B)], [(B, D), (C, E)])
    p.join(C, B)
    p.join(D, E)
    q = Persons([(A, B), (C, B), (D, E)], [(B, D), (C, E)])
    for k in (A, B, C, D, E):
        assert p.person_of(k) == q.person_of(k) and p.folders_of(p.person_of(k)) == q.folders_of(q.person_of(k))
    assert p.different(p.person_of(A), p.person_of(E)) and q.different(q.person_of(A), q.person_of(E))
    assert p.people() == q.people()
