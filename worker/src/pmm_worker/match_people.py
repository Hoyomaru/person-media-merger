"""`match-people` (design doc 4.3): the candidates of the files to sort (`--what pre`); the merge and outlier
candidates (`pairs`, `outliers`) come in M3.

`pre`, rebuilt whole each run:

- the reference: every face (past the floor) of the files under each person's folders. A file belongs to the folder
  row nearest above it that is not a content folder; a `person` folder with a person gives the file to that person
  (merged persons count as the one they were merged into). Group folders are never a reference (#26).
- the files to sort: the photos and videos in the `unsorted` roots and under `sort` folders the owner no longer has
  to check (`needs_check=0`: a folder still to be checked may be a group to keep, #26).
- for each file to sort, the top 3 persons: first each person that has a file of the same content (`full_hash` or
  `fp`) as `via='same_content'` with score 1.0, then the persons its faces are nearest (`file_top_people`).
- a file the owner said is not a person (`not_member`, not revoked, and the file's content as when decided) never
  gets that person. A passed-over file (`skip`) keeps its candidates: the screens leave it out of "has candidates".

The rows are written in one transaction at the end (a cancelled run writes nothing), and the run records the
`meta.data_version` read when it started, so the screens can tell how far the candidates are behind.
"""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.people.faces import load_faces, open_store
from pmm_worker.people.match import file_top_people
from pmm_worker.protocol import Emitter

WHAT = ("pre", "pairs", "outliers")
TOP = 3  # candidates per file
NEIGHBOURS = 64  # reference faces looked at per query face
_NOT_YET = {"pairs": "統合候補（pairs）", "outliers": "混入候補（outliers）"}


@dataclass
class MatchReport:
    pre: dict[str, int] | None = None
    pairs: Any = None
    outliers: Any = None
    persons: int = 0
    ref_faces: int = 0
    query_faces: int = 0
    skipped: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "pre": self.pre,
            "pairs": self.pairs,
            "outliers": self.outliers,
            "persons": self.persons,
            "ref_faces": self.ref_faces,
            "query_faces": self.query_faces,
        }


@dataclass(frozen=True)
class _Folder:
    role: str
    needs_check: bool
    person_id: int | None


def _parent_dir(rel: str) -> str | None:
    if rel == "":
        return None
    i = rel.rfind("\\")
    return rel[:i] if i >= 0 else ""


def _owner_folder(rel_path: str, tree: dict[str, _Folder]) -> _Folder | None:
    """The folder row nearest above the file that is not a content folder."""
    d = _parent_dir(rel_path.replace("/", "\\"))
    while d is not None:
        row = tree.get(d)
        if row is not None and row.role != "content":
            return row
        d = _parent_dir(d)
    return None


def _final_persons(conn: sqlite3.Connection) -> dict[int, int]:
    """Each person -> the person it stands for now (following merged_into)."""
    merged = dict(conn.execute("SELECT id, merged_into FROM persons"))
    out: dict[int, int] = {}
    for pid in merged:
        seen, cur = {pid}, pid
        while merged.get(cur) is not None and merged[cur] not in seen:
            cur = merged[cur]
            seen.add(cur)
        out[pid] = cur
    return out


def _not_members(conn: sqlite3.Connection, final: dict[int, int]) -> set[tuple[int, int]]:
    """(file id, person) pairs the owner said are not the person, while the file is as it was when decided."""
    out: set[tuple[int, int]] = set()
    for file_id, person, file_fp, fp in conn.execute(
        "SELECT v.file_id, v.a_person, v.file_fp, f.fp FROM verdicts v JOIN files f ON f.id = v.file_id"
        " WHERE v.kind = 'not_member' AND v.revoked_at IS NULL AND v.a_person IS NOT NULL"
    ):
        if file_fp is None or file_fp == fp:
            out.add((file_id, final.get(person, person)))
    return out


def _content_keys(fp: str | None, full_hash: str | None) -> list[tuple[str, str]]:
    """What tells a file's content: its fp and its full_hash, those it has."""
    return [(k, v) for k, v in (("fp", fp), ("full", full_hash)) if v is not None]


def _data_version(conn: sqlite3.Connection) -> int:
    (v,) = conn.execute("SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'data_version'").fetchone()
    return int(v)


def match_people(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    what: set[str],
    use_gpu: bool = True,
) -> MatchReport:
    report = MatchReport()
    for name in WHAT[1:]:
        if name in what:
            emit.item("warn", f"{_NOT_YET[name]}はまだ作れないので飛ばしました（M3 で足します）")
            report.skipped.append(name)
    if "pre" in what:
        _pre(conn, settings, data_dir, emit, cancel, run_id, use_gpu, report)
    return report


def _pre(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    use_gpu: bool,
    report: MatchReport,
) -> None:
    version = _data_version(conn)  # before reading anything: a change made from here on makes these stale
    emit.phase("read", "ファイルと顔を読む", None)
    kinds = {r.name: r.kind for r in settings.roots}
    final = _final_persons(conn)
    trees: dict[str, dict[str, _Folder]] = {}
    for root, rel, role, check, person in conn.execute(
        "SELECT root, rel_dir, role, needs_check, person_id FROM folders WHERE present = 1"
    ):
        if kinds.get(root) == "person":
            trees.setdefault(root, {})[rel] = _Folder(
                role, bool(check), None if person is None else final.get(person, person)
            )
    ref_person: dict[int, int] = {}  # file id -> person
    queries: list[int] = []
    done: set[int] = set()
    content: dict[int, tuple[str | None, str | None]] = {}
    for fid, root, rel_path, state, fp, full_hash in conn.execute(
        "SELECT id, root, rel_path, analysis_state, fp, full_hash FROM files"
        " WHERE present = 1 AND kind IN ('image', 'video') ORDER BY id"
    ):
        kind = kinds.get(root)
        if kind == "unsorted":
            queries.append(fid)
        elif kind == "person":
            owner = _owner_folder(rel_path, trees.get(root, {}))
            if owner is None:
                continue
            if owner.role == "person" and owner.person_id is not None:
                ref_person[fid] = owner.person_id
            elif owner.role == "sort" and not owner.needs_check:
                queries.append(fid)
            else:
                continue
        else:
            continue
        content[fid] = (fp, full_hash)
        if state == "done":
            done.add(fid)
    cancel.check()

    # the same content: each person holding a file of the same fp or full_hash
    same_of: dict[tuple[str, str], set[int]] = {}
    for fid, person in ref_person.items():
        for key in _content_keys(*content[fid]):
            same_of.setdefault(key, set()).add(person)
    not_member = _not_members(conn, final)
    same: dict[int, list[int]] = {}
    for fid in queries:
        holders = {p for key in _content_keys(*content[fid]) for p in same_of.get(key, ())}
        holders = {p for p in holders if (fid, p) not in not_member}
        if holders:
            same[fid] = sorted(holders)

    persons = sorted(set(ref_person.values()))
    index = {p: i for i, p in enumerate(persons)}
    with open_store(conn, data_dir) as store:
        ref = load_faces(conn, store, settings.faces, [f for f in ref_person if f in done])
        cancel.check()
        qry = load_faces(conn, store, settings.faces, [f for f in queries if f in done])
    cancel.check()
    report.persons, report.ref_faces, report.query_faces = len(persons), len(ref), len(qry)

    emit.phase("match", "候補を探す", len(qry))
    exclude = {(f, index[p]) for f, p in not_member if p in index}
    exclude |= {(f, index[p]) for f, ps in same.items() for p in ps if p in index}
    top = file_top_people(
        qry.vecs,
        qry.file_ids,
        ref.vecs,
        np.array([index[ref_person[int(f)]] for f in ref.file_ids.tolist()], np.int64),
        top=TOP,
        k=NEIGHBOURS,
        use_gpu=use_gpu,
        exclude=exclude,
    )
    emit.progress("match", len(qry), len(qry), force=True)
    cancel.check()

    rows: list[tuple[Any, ...]] = []
    for fid in queries:
        ranked: list[tuple[int, float, str, int | None, int | None]] = [
            (p, 1.0, "same_content", None, None) for p in same.get(fid, [])
        ]
        for pi, score, qi, ri in top.get(fid, []):
            ranked.append((persons[pi], score, "face", int(qry.face_ids[qi]), int(ref.face_ids[ri])))
        for rank, (p, score, via, q_face, ref_face) in enumerate(ranked[:TOP], 1):
            rows.append((fid, rank, p, float(score), via, q_face, ref_face, run_id))
    emit.phase("write", "候補を書く", None)
    cancel.check()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM match_candidates")
        conn.executemany(
            "INSERT INTO match_candidates (file_id, rank, person_id, score, via, q_face_id, ref_face_id, run_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.execute("UPDATE worker_runs SET data_version = ? WHERE id = ?", (version, run_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    report.pre = {"files": len(queries), "files_with_rows": len({r[0] for r in rows})}
