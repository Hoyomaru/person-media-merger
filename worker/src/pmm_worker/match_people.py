"""`match-people` (design doc 4.3): the candidates of the files to sort (`--what pre`), and each person's
representative faces (`person_reps`, made whenever `pairs` or `outliers` is asked for: they are compared by them).
The merge and outlier candidates themselves (`pairs`, `outliers`) come later in M3.

The reference, read once for both: every face (past the floor) of the files under each person's folders. A file
belongs to the folder row nearest above it that is not a content folder; a `person` folder with a person gives the
file to that person (merged persons count as the one they were merged into). Group folders are never a reference
(#26).

`pre`, rebuilt whole each run:

- the files to sort: the photos and videos in the `unsorted` roots and under `sort` folders the owner no longer has
  to check (`needs_check=0`: a folder still to be checked may be a group to keep, #26).
- for each file to sort, the top 3 persons: first each person that has a file of the same content (`full_hash` or
  `fp`) as `via='same_content'` with score 1.0, then the persons its faces are nearest (`file_top_people`).
- a file the owner said is not a person (`not_member`, not revoked, and the file's content as when decided) never
  gets that person. A passed-over file (`skip`) keeps its candidates: the screens leave it out of "has candidates".

`person_reps`, rebuilt whole each run that makes them: each person's reference faces (in each video, at most
`VIDEO_FACES_PER_PERSON` faces of each one seen in it, `condense_videos`) are grouped (`group_faces`), and up to
`reps_per_person` faces are picked from the largest group (`pick_reps`: the best-quality face is rank 1, then each
time the face least like those chosen, one per file). A person without faces gets no rows.

Everything is written in one transaction at the end (a cancelled run writes nothing), and a run that makes `pre`
records the `meta.data_version` read when it started, so the screens can tell how far the candidates are behind.
"""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.people.cluster import condense_videos, group_faces, pick_reps
from pmm_worker.people.faces import FaceSet, load_faces, open_store
from pmm_worker.people.match import file_top_people
from pmm_worker.protocol import Emitter

WHAT = ("pre", "pairs", "outliers")
TOP = 3  # candidates per file
NEIGHBOURS = 64  # reference faces looked at per query face
# the faces of one person that take part in grouping, best quality first (as folder-stats does for a folder)
MAX_FACES_PER_PERSON = 3000
# in each video, at most this many faces of each person seen in it (as folder-stats)
VIDEO_FACES_PER_PERSON = 5
_NOT_YET = {"pairs": "統合候補（pairs）", "outliers": "混入候補（outliers）"}


@dataclass
class MatchReport:
    pre: dict[str, int] | None = None
    reps: dict[str, int] | None = None
    pairs: Any = None
    outliers: Any = None
    persons: int = 0
    ref_faces: int = 0
    query_faces: int = 0
    skipped: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "pre": self.pre,
            "reps": self.reps,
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


@dataclass
class _Files:
    """The files read at the start: the reference and the files to sort."""

    final: dict[int, int]
    ref_person: dict[int, int] = field(default_factory=dict)  # file id -> person
    queries: list[int] = field(default_factory=list)
    done: set[int] = field(default_factory=set)
    videos: set[int] = field(default_factory=set)
    content: dict[int, tuple[str | None, str | None]] = field(default_factory=dict)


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


def _read_files(conn: sqlite3.Connection, settings: Settings) -> _Files:
    kinds = {r.name: r.kind for r in settings.roots}
    out = _Files(final=_final_persons(conn))
    trees: dict[str, dict[str, _Folder]] = {}
    for root, rel, role, check, person in conn.execute(
        "SELECT root, rel_dir, role, needs_check, person_id FROM folders WHERE present = 1"
    ):
        if kinds.get(root) == "person":
            trees.setdefault(root, {})[rel] = _Folder(
                role, bool(check), None if person is None else out.final.get(person, person)
            )
    for fid, root, rel_path, kind, state, fp, full_hash in conn.execute(
        "SELECT id, root, rel_path, kind, analysis_state, fp, full_hash FROM files"
        " WHERE present = 1 AND kind IN ('image', 'video') ORDER BY id"
    ):
        root_kind = kinds.get(root)
        if root_kind == "unsorted":
            out.queries.append(fid)
        elif root_kind == "person":
            owner = _owner_folder(rel_path, trees.get(root, {}))
            if owner is None:
                continue
            if owner.role == "person" and owner.person_id is not None:
                out.ref_person[fid] = owner.person_id
            elif owner.role == "sort" and not owner.needs_check:
                out.queries.append(fid)
            else:
                continue
        else:
            continue
        out.content[fid] = (fp, full_hash)
        if state == "done":
            out.done.add(fid)
        if kind == "video":
            out.videos.add(fid)
    return out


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
    make_pre = "pre" in what
    make_reps = bool(what & {"pairs", "outliers"})
    if not (make_pre or make_reps):
        return report

    version = _data_version(conn)  # before reading anything: a change made from here on makes these stale
    emit.phase("read", "ファイルと顔を読む", None)
    files = _read_files(conn, settings)
    cancel.check()
    with open_store(conn, data_dir) as store:
        ref = load_faces(conn, store, settings.faces, [f for f in files.ref_person if f in files.done])
        cancel.check()
        qry = (
            load_faces(conn, store, settings.faces, [f for f in files.queries if f in files.done])
            if make_pre
            else None
        )
    cancel.check()
    report.persons = len(set(files.ref_person.values()))
    report.ref_faces = len(ref)
    report.query_faces = 0 if qry is None else len(qry)

    pre_rows = _pre(conn, files, ref, qry, emit, cancel, run_id, use_gpu, report) if qry is not None else None
    reps_rows = _reps(files, ref, settings, emit, cancel, run_id, report) if make_reps else None

    emit.phase("write", "候補を書く", None)
    cancel.check()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if pre_rows is not None:
            conn.execute("DELETE FROM match_candidates")
            conn.executemany(
                "INSERT INTO match_candidates (file_id, rank, person_id, score, via, q_face_id, ref_face_id, run_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                pre_rows,
            )
            conn.execute("UPDATE worker_runs SET data_version = ? WHERE id = ?", (version, run_id))
        if reps_rows is not None:
            conn.execute("DELETE FROM person_reps")
            conn.executemany(
                "INSERT INTO person_reps (person_id, rank, face_id, run_id) VALUES (?, ?, ?, ?)", reps_rows
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return report


def _pre(
    conn: sqlite3.Connection,
    files: _Files,
    ref: FaceSet,
    qry: FaceSet,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    use_gpu: bool,
    report: MatchReport,
) -> list[tuple[Any, ...]]:
    # the same content: each person holding a file of the same fp or full_hash
    same_of: dict[tuple[str, str], set[int]] = {}
    for fid, person in files.ref_person.items():
        for key in _content_keys(*files.content[fid]):
            same_of.setdefault(key, set()).add(person)
    not_member = _not_members(conn, files.final)
    same: dict[int, list[int]] = {}
    for fid in files.queries:
        holders = {p for key in _content_keys(*files.content[fid]) for p in same_of.get(key, ())}
        holders = {p for p in holders if (fid, p) not in not_member}
        if holders:
            same[fid] = sorted(holders)

    persons = sorted(set(files.ref_person.values()))
    index = {p: i for i, p in enumerate(persons)}
    emit.phase("match", "候補を探す", len(qry))
    exclude = {(f, index[p]) for f, p in not_member if p in index}
    exclude |= {(f, index[p]) for f, ps in same.items() for p in ps if p in index}
    top = file_top_people(
        qry.vecs,
        qry.file_ids,
        ref.vecs,
        np.array([index[files.ref_person[int(f)]] for f in ref.file_ids.tolist()], np.int64),
        top=TOP,
        k=NEIGHBOURS,
        use_gpu=use_gpu,
        exclude=exclude,
    )
    emit.progress("match", len(qry), len(qry), force=True)
    cancel.check()

    rows: list[tuple[Any, ...]] = []
    for fid in files.queries:
        ranked: list[tuple[int, float, str, int | None, int | None]] = [
            (p, 1.0, "same_content", None, None) for p in same.get(fid, [])
        ]
        for pi, score, qi, ri in top.get(fid, []):
            ranked.append((persons[pi], score, "face", int(qry.face_ids[qi]), int(ref.face_ids[ri])))
        for rank, (p, score, via, q_face, ref_face) in enumerate(ranked[:TOP], 1):
            rows.append((fid, rank, p, float(score), via, q_face, ref_face, run_id))
    report.pre = {"files": len(files.queries), "files_with_rows": len({r[0] for r in rows})}
    return rows


def person_reps(faces: FaceSet, sim: float, n: int) -> list[int]:
    """The rows of one person's representative faces, rank order: picked from the largest group of the faces (by
    the files in it; the lower label on a tie), at most one per file."""
    if len(faces) == 0:
        return []
    rows = np.arange(len(faces))
    if len(rows) > MAX_FACES_PER_PERSON:
        rows = rows[np.argsort(-faces.quality, kind="stable")[:MAX_FACES_PER_PERSON]]
    labels = group_faces(faces.vecs[rows], sim)
    files_of: dict[int, set[int]] = {}
    for r, lab in zip(rows.tolist(), labels.tolist(), strict=True):
        files_of.setdefault(lab, set()).add(int(faces.file_ids[r]))
    largest = min(files_of, key=lambda lab: (-len(files_of[lab]), lab))
    sel = rows[labels == largest]
    return [int(sel[i]) for i in pick_reps(faces.vecs[sel], faces.quality[sel], faces.file_ids[sel], n)]


def _reps(
    files: _Files,
    ref: FaceSet,
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    report: MatchReport,
) -> list[tuple[int, int, int, int]]:
    people = settings.people
    faces = condense_videos(ref, files.videos, VIDEO_FACES_PER_PERSON, people.cluster_sim)
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(files.ref_person[fid], []).append(row)
    emit.phase("reps", "人物ごとの代表の顔", len(rows_of))
    out: list[tuple[int, int, int, int]] = []
    for i, person in enumerate(sorted(rows_of), start=1):
        cancel.check()
        own = faces.take(rows_of[person])
        for rank, r in enumerate(person_reps(own, people.cluster_sim, people.reps_per_person), start=1):
            out.append((person, rank, int(own.face_ids[r]), run_id))
        emit.progress("reps", i, len(rows_of), force=i == len(rows_of))
    report.reps = {"persons": len(rows_of), "faces": len(out)}
    return out
