from __future__ import annotations

import pytest

from pmm.db import open_db
from pmm.structure.tree import TreeError, create, delete, move, path_of, rename, subtree, tree


@pytest.fixture
def conn(tmp_path):
    c = open_db(tmp_path / "pmm.sqlite")
    yield c
    c.close()


def person(conn, cat, number):
    conn.execute("INSERT INTO persons(number, category_id, created_at) VALUES (?, ?, 'now')", (number, cat))
    conn.commit()


def test_create_and_tree_counts(conn):
    a = create(conn, "A", None)
    a1 = create(conn, "A-1", a)
    b = create(conn, "B", None)
    person(conn, a1, 1)
    person(conn, a1, 2)
    person(conn, a, 3)
    rows = {r["name"]: r for r in tree(conn)}
    assert rows["A"]["persons"] == 1 and rows["A"]["persons_total"] == 3
    assert rows["A-1"]["depth"] == 1 and rows["A-1"]["parent_id"] == a
    assert rows["B"]["persons_total"] == 0 and b


def test_same_name_under_same_parent_refused(conn):
    a = create(conn, "A", None)
    with pytest.raises(TreeError):
        create(conn, "a", None)
    create(conn, "Ａ", None)  # full width is another name
    create(conn, "A", a)  # another parent
    b = create(conn, "B", None)
    with pytest.raises(TreeError):
        rename(conn, b, "A")


def test_bad_names_refused(conn):
    with pytest.raises(TreeError):
        create(conn, "a/b", None)
    with pytest.raises(TreeError):
        create(conn, "末尾.", None)


def test_cannot_move_under_itself(conn):
    a = create(conn, "A", None)
    a1 = create(conn, "A-1", a)
    with pytest.raises(TreeError):
        move(conn, a, a1)
    with pytest.raises(TreeError):
        move(conn, a, a)
    b = create(conn, "B", None)
    move(conn, a1, b)
    assert path_of(conn, a1) == ["B", "A-1"]


def test_move_into_a_name_clash_refused(conn):
    a = create(conn, "A", None)
    b = create(conn, "B", None)
    create(conn, "X", a)
    x2 = create(conn, "X", b)
    with pytest.raises(TreeError):
        move(conn, x2, a)


def test_delete_only_when_empty(conn):
    a = create(conn, "A", None)
    a1 = create(conn, "A-1", a)
    with pytest.raises(TreeError):
        delete(conn, a)
    person(conn, a1, 1)
    with pytest.raises(TreeError):
        delete(conn, a1)
    c = create(conn, "C", None)
    delete(conn, c)
    assert "C" not in {r["name"] for r in tree(conn)}


def test_path_and_subtree(conn):
    a = create(conn, "A", None)
    a1 = create(conn, "A-1", a)
    a11 = create(conn, "A-1-1", a1)
    assert path_of(conn, a11) == ["A", "A-1", "A-1-1"]
    assert sorted(subtree(conn, a)) == sorted([a, a1, a11])
