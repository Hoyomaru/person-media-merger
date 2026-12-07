"""The owner's stage 1b decisions, and the people they make.

A person is not stored: it is the set of folders joined by "same" decisions (union-find), worked out again from
the decisions whenever needed, so undoing a decision is just deleting it. Every decision is about one folder pair,
or one file and a folder, or one folder's kind; deciding the same subject again replaces the earlier decision.
"""
from __future__ import annotations

import sqlite3

from pmm.people.source import FolderKey

PAIR_VERDICTS = ("same", "different")
MIX_VERDICTS = ("member", "outsider")
KIND_VERDICTS = ("single", "multi", "mixed")
_VERDICTS = {"pair": PAIR_VERDICTS, "file": PAIR_VERDICTS, "mix": MIX_VERDICTS, "kind": KIND_VERDICTS}


class Conflict(Exception):
    """Saving this "same" would join two people already decided to be different. str() is shown to the owner."""


def _fixed_links(conn: sqlite3.Connection) -> list[tuple[FolderKey, FolderKey]]:
    """Stage 1c: the folders of one fixed person (person_folders, merges followed) are one person in 1b too."""
    try:
        rows = conn.execute("SELECT person_id, root, rel_dir FROM person_folders ORDER BY person_id, root, rel_dir").fetchall()
        merged = dict(conn.execute("SELECT id, merged_into FROM persons WHERE merged_into IS NOT NULL").fetchall())
    except sqlite3.OperationalError:  # a database from before stage 1c
        return []

    def top(pid):
        seen = set()
        while pid in merged and pid not in seen:
            seen.add(pid)
            pid = merged[pid]
        return pid

    first: dict[int, FolderKey] = {}
    links = []
    for pid, root, rel in rows:
        p = top(pid)
        if p in first:
            links.append((first[p], (root, rel)))
        else:
            first[p] = (root, rel)
    return links


class Persons:
    """Folders joined by "same" pair decisions. The person's key is its smallest folder key."""

    def __init__(self, same: list[tuple[FolderKey, FolderKey]], different: list[tuple[FolderKey, FolderKey]]):
        self._parent: dict[FolderKey, FolderKey] = {}
        for a, b in same:
            self._union(a, b)
        self._members: dict[FolderKey, list[FolderKey]] = {}
        for k in list(self._parent):
            self._members.setdefault(self.person_of(k), []).append(k)
        self._against: dict[FolderKey, set[FolderKey]] = {}  # person -> the people decided different from it
        for a, b in different:
            pa, pb = self.person_of(a), self.person_of(b)
            self._against.setdefault(pa, set()).add(pb)
            self._against.setdefault(pb, set()).add(pa)

    @classmethod
    def load(cls, conn: sqlite3.Connection, skip: int | None = None) -> Persons:
        same, diff = [], []
        for did, a_root, a_dir, b_root, b_dir, verdict in conn.execute(
                "SELECT id, a_root, a_dir, b_root, b_dir, verdict FROM people_decisions WHERE kind='pair'"):
            if did == skip:
                continue
            (same if verdict == "same" else diff).append(((a_root, a_dir), (b_root, b_dir)))
        return cls(same + _fixed_links(conn), diff)

    def _find(self, k: FolderKey) -> FolderKey:
        p = self._parent.setdefault(k, k)
        if p != k:
            p = self._parent[k] = self._find(p)
        return p

    def _union(self, a: FolderKey, b: FolderKey) -> None:
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            lo, hi = min(ra, rb), max(ra, rb)
            self._parent[hi] = lo

    def person_of(self, key: FolderKey) -> FolderKey:
        return self._find(key) if key in self._parent else key

    def folders_of(self, person: FolderKey) -> list[FolderKey]:
        return sorted(self._members.get(person, [person]))

    def join(self, a: FolderKey, b: FolderKey) -> None:
        """What a "same" decision on a and b just saved does, in memory (no reload from the database)."""
        ra, rb = self.person_of(a), self.person_of(b)
        if ra == rb:
            return
        members = self._members.pop(ra, [ra]) + self._members.pop(rb, [rb])
        self._union(a, b)
        root = self._find(a)
        self._members[root] = members
        against = (self._against.pop(ra, set()) | self._against.pop(rb, set())) - {ra, rb}
        for other in against:
            mine = self._against[other]
            mine -= {ra, rb}
            mine.add(root)
        if against:
            self._against[root] = against

    def different(self, p1: FolderKey, p2: FolderKey) -> bool:
        return p2 in self._against.get(p1, ())

    def people(self) -> dict[FolderKey, list[FolderKey]]:
        """Persons of two or more folders."""
        return {p: sorted(m) for p, m in self._members.items() if len(m) > 1}


def _subject_id(conn: sqlite3.Connection, a: FolderKey, b: FolderKey) -> int | None:
    a, b = min(a, b), max(a, b)
    row = conn.execute("SELECT id FROM people_decisions WHERE kind='pair' AND a_root=? AND a_dir=? AND b_root=?"
                       " AND b_dir=?", (a[0], a[1], b[0], b[1])).fetchone()
    return row[0] if row else None


def would_conflict(conn: sqlite3.Connection, a: FolderKey, b: FolderKey,
                   persons: Persons | None = None) -> tuple[int, int] | None:
    """Folder counts of the two people, when making a and b the same would join two people decided different.
    An earlier decision on this very pair does not count: deciding the pair again replaces it. `persons`: the
    people as saved now, from a caller that keeps them in memory and knows there is no decision on this pair."""
    if persons is not None:
        pa, pb = persons.person_of(a), persons.person_of(b)
        if pa != pb and persons.different(pa, pb):
            return len(persons.folders_of(pa)), len(persons.folders_of(pb))
        return None
    p = Persons.load(conn, skip=_subject_id(conn, a, b))
    pa, pb = p.person_of(a), p.person_of(b)
    if pa == pb:
        return None
    ma, mb = set(p.folders_of(pa)), set(p.folders_of(pb))
    for x_root, x_dir, y_root, y_dir in conn.execute(
            "SELECT a_root, a_dir, b_root, b_dir FROM people_decisions WHERE kind='pair' AND verdict='different'"):
        x, y = (x_root, x_dir), (y_root, y_dir)
        if {x, y} == {a, b}:
            continue
        if (x in ma and y in mb) or (x in mb and y in ma):
            return len(ma), len(mb)
    return None


def record(conn: sqlite3.Connection, *, kind: str, a: FolderKey, b: FolderKey | None = None, file_id: int = 0,
           file_fp: str | None = None, verdict: str, score: float | None, person_level: bool = False,
           now: str, persons: Persons | None = None) -> int:
    """Save one decision (replacing an earlier one on the same subject) and commit. Returns its id.
    `persons`: see would_conflict (a pair's "same" only)."""
    if kind not in _VERDICTS or verdict not in _VERDICTS[kind]:
        raise ValueError(f"verdict {verdict!r} does not fit a {kind!r} decision")
    if kind == "pair":
        if b is None or a == b:
            raise ValueError("a pair decision needs two different folders")
        a, b = min(a, b), max(a, b)
        if verdict == "same":
            sizes = would_conflict(conn, a, b, persons)
            if sizes:
                raise Conflict(
                    f"この2つの人物は、前に別の人と決めています（フォルダ {sizes[0]} と {sizes[1]}）。"
                    "判断の一覧で、どちらかの判断を取り消してから決めてください"
                )
        else:
            p = Persons.load(conn, skip=_subject_id(conn, a, b))
            if p.person_of(a) == p.person_of(b):
                raise Conflict(
                    "この2つのフォルダは、ほかの判断ですでに同じ人にしています。別の人なら、判断の一覧で"
                    "つないでいる「同じ」を取り消してから決めてください"
                )
    b = b or ("", "")
    # a mix-in decision and a file's "same" are one per file; a file's "different" is kept per folder, so the
    # file is next compared with the other people
    for old in _others_of_file(conn, kind, a, file_id, verdict):
        conn.execute("DELETE FROM people_decisions WHERE id=?", (old["id"],))
    cur = conn.execute(
        "INSERT INTO people_decisions(kind, a_root, a_dir, b_root, b_dir, file_id, file_fp, verdict, score,"
        " person_level, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(kind, a_root, a_dir, b_root, b_dir, file_id) DO UPDATE SET verdict=excluded.verdict,"
        " score=excluded.score, person_level=excluded.person_level, file_fp=excluded.file_fp,"
        " decided_at=excluded.decided_at RETURNING id",
        (kind, a[0], a[1], b[0], b[1], file_id, file_fp, verdict, score, int(person_level), now),
    )
    did = cur.fetchone()[0]
    if kind == "pair" and verdict == "same":
        from pmm.structure.persons import on_same  # stage 1c: fixed people follow 1b's "same"
        on_same(conn, a, b)
    conn.commit()
    return did


def _rows(conn: sqlite3.Connection, sql: str, args: tuple) -> list[dict]:
    cur = conn.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]


def _others_of_file(conn: sqlite3.Connection, kind: str, a: FolderKey, file_id: int, verdict: str) -> list[dict]:
    """Decisions on the same file that this one supersedes: any other mix-in decision; for a file's "same",
    the file's "same" against another folder ("different" decisions stay, one per folder)."""
    if kind == "mix":
        return _rows(conn, "SELECT * FROM people_decisions WHERE kind='mix' AND file_id=? AND NOT (a_root=? AND a_dir=?)",
                     (file_id, a[0], a[1]))
    if kind == "file" and verdict == "same":
        return _rows(conn, "SELECT * FROM people_decisions WHERE kind='file' AND verdict='same' AND file_id=?"
                     " AND NOT (a_root=? AND a_dir=?)", (file_id, a[0], a[1]))
    return []


def replaced_by(conn: sqlite3.Connection, *, kind: str, a: FolderKey, b: FolderKey | None = None, file_id: int = 0,
                verdict: str) -> list[dict]:
    """The saved decisions that recording this one would overwrite or delete (for undo to put them back)."""
    if kind == "pair" and b is not None:
        a, b = min(a, b), max(a, b)
    bb = b or ("", "")
    same = _rows(conn, "SELECT * FROM people_decisions WHERE kind=? AND a_root=? AND a_dir=? AND b_root=? AND b_dir=?"
                 " AND file_id=?", (kind, a[0], a[1], bb[0], bb[1], file_id))
    return same + _others_of_file(conn, kind, a, file_id, verdict)


def restore(conn: sqlite3.Connection, row: dict) -> int:
    """Put back a decision returned by replaced_by (same subject, verdict, score and time)."""
    b = (row["b_root"], row["b_dir"]) if row.get("b_root") else None
    return record(conn, kind=row["kind"], a=(row["a_root"], row["a_dir"]), b=b, file_id=row.get("file_id") or 0,
                  file_fp=row.get("file_fp"), verdict=row["verdict"], score=row.get("score"),
                  person_level=bool(row.get("person_level")), now=row["decided_at"])


def undo(conn: sqlite3.Connection, decision_id: int) -> dict | None:
    """Delete one decision; return what it was, or None when there is no such decision."""
    cur = conn.execute("SELECT * FROM people_decisions WHERE id=?", (decision_id,))
    row = cur.fetchone()
    if row is None:
        return None
    out = dict(zip([d[0] for d in cur.description], row, strict=True))
    if out["kind"] == "pair" and out["verdict"] == "same":
        from pmm.structure.persons import splits_fixed
        if splits_fixed(conn, (out["a_root"], out["a_dir"]), (out["b_root"], out["b_dir"])):
            raise Conflict("この人物は番号を付けたので、ここでは分けられません。新しい構成の人物の詳細で直してください")
    conn.execute("DELETE FROM people_decisions WHERE id=?", (decision_id,))
    conn.commit()
    return out


def split_preview(conn: sqlite3.Connection, decision_id: int) -> tuple[int, int] | None:
    """When undoing this "same" splits a person: the folder counts of the two parts. Otherwise None."""
    row = conn.execute(
        "SELECT a_root, a_dir, b_root, b_dir FROM people_decisions WHERE id=? AND kind='pair' AND verdict='same'",
        (decision_id,),
    ).fetchone()
    if row is None:
        return None
    a, b = (row[0], row[1]), (row[2], row[3])
    after = Persons.load(conn, skip=decision_id)
    if after.person_of(a) == after.person_of(b):
        return None
    return len(after.folders_of(after.person_of(a))), len(after.folders_of(after.person_of(b)))


def _by_file(conn: sqlite3.Connection, kind: str) -> dict[int, tuple[str, FolderKey]]:
    return {fid: (v, (r, d)) for fid, v, r, d in conn.execute(
        "SELECT file_id, verdict, a_root, a_dir FROM people_decisions WHERE kind=?", (kind,))}


def file_verdicts(conn: sqlite3.Connection) -> dict[int, tuple[str, FolderKey]]:
    """Files decided to belong to a person: file id -> ("same", that folder)."""
    return {fid: (v, (r, d)) for fid, v, r, d in conn.execute(
        "SELECT file_id, verdict, a_root, a_dir FROM people_decisions WHERE kind='file' AND verdict='same'")}


def file_rejections(conn: sqlite3.Connection) -> dict[int, set[FolderKey]]:
    """Folders a file was decided not to belong to."""
    out: dict[int, set[FolderKey]] = {}
    for fid, r, d in conn.execute(
            "SELECT file_id, a_root, a_dir FROM people_decisions WHERE kind='file' AND verdict='different'"):
        out.setdefault(fid, set()).add((r, d))
    return out


def mix_verdicts(conn: sqlite3.Connection) -> dict[int, tuple[str, FolderKey]]:
    return _by_file(conn, "mix")


def kind_overrides(conn: sqlite3.Connection) -> dict[FolderKey, str]:
    return {(r, d): v for r, d, v in conn.execute(
        "SELECT a_root, a_dir, verdict FROM people_decisions WHERE kind='kind'")}
