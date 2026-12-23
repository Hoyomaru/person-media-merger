"""`match-people` (design doc 4.3): the candidates of the files to sort (`--what pre`), each person's
representative faces (`person_reps`, made whenever `pairs` or `outliers` is asked for: they are compared by them),
the merge candidates (`--what pairs`) and the outlier candidates (`--what outliers`).

The reference, read once for both: every face (past the floor) of the files under each person's folders. A file
belongs to the folder row nearest above it that is not a content folder; a `person` folder with a person gives the
file to that person (merged persons count as the one they were merged into). Group folders are never a reference
(#26). Faces are compared by the vectors of `meta.face_model` (read once, for both sides); a face without one is no
reference and gets no candidate.

`pre`, rebuilt whole each run:

- the files to sort: the photos and videos in the `unsorted` roots and under `sort` folders the owner no longer has
  to check (`needs_check=0`: a folder still to be checked may be a group to keep, #26).
- for each file to sort, the top 3 persons: first each person that has a file of the same content (`full_hash` or
  `fp`) as `via='same_content'` with score 1.0, then the persons its faces are nearest, by points
  (`file_people_by_points`: how alike, and how far ahead of the next person).
- with `scene`, an analysed file without a face to compare gets, in the place of the latter, the persons one of whose
  pictures or video frames is nearest any of its own (SigLIP2), as `via='scene'`: at least `[lookup] scene_min` alike.
  Its q_face_id and ref_face_id are the most alike pair of `frames.id`. A hint only: wrong too often to count as a face.
- a file the owner said is not a person (`not_member`, not revoked, and the file's content as when decided) never
  gets that person. A passed-over file (`skip`) keeps its candidates: the screens leave it out of "has candidates".

`person_reps`, rebuilt whole each run that makes them: each person's reference faces (in each video, at most
`VIDEO_FACES_PER_PERSON` faces of each one seen in it, `condense_videos`) are grouped (`group_faces`), and up to
`reps_per_person` faces are picked from the largest group (`pick_reps`: the best-quality face is rank 1, then each
time the face least like those chosen, one per file). A person without faces gets no rows.

`person_pairs`, rebuilt whole each run that makes them: the pairs of persons whose representatives come among each
other's `knn_k` nearest, scored by `pair_score` (the old pmm's), at least `review_threshold`, at most
`partners_per_person` pairs a person, best first. A pair the owner said are different people (`different`, not
revoked; merged persons count as the one they were merged into) never comes. Merged-away persons have no
representatives, so never come either. Whether a pair is a "normal" or an "attention" one (`propose_threshold`) is
left to the screens.

`member_outliers`, rebuilt whole each run that makes them: the files under a person's folders that do not look like
the person (`find_outliers`): `other_person` when another person is at least `[lookup] mid` alike and more than
their own, `minority` when outside the largest group and less than `review_threshold` alike to every representative.
A file the owner said is the person (`member`) or is not (`not_member`) never comes, nor is a person named that the
file was said not to be; both while not revoked and the file's content is as when decided.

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
from pmm_worker.people.faces import FaceSet, face_kind, load_faces, open_store
from pmm_worker.people.match import file_people_by_points, file_top_people
from pmm_worker.people.outliers import Limits, find_outliers
from pmm_worker.people.pairs import Unit, person_pairs
from pmm_worker.people.scenes import load_scenes
from pmm_worker.protocol import Emitter

WHAT = ("pre", "pairs", "outliers")
TOP = 3  # candidates per file
NEIGHBOURS = 64  # reference faces looked at per query face
SCENE_NEIGHBOURS = 192  # reference pictures and frames looked at per picture or frame: one video has up to 120
# the faces of one person that take part in grouping, best quality first (as folder-stats does for a folder)
MAX_FACES_PER_PERSON = 3000
# in each video, at most this many faces of each person seen in it (as folder-stats)
VIDEO_FACES_PER_PERSON = 5


@dataclass
class MatchReport:
    pre: dict[str, int] | None = None
    scene: dict[str, int] | None = None
    reps: dict[str, int] | None = None
    pairs: dict[str, int] | None = None
    outliers: dict[str, int] | None = None
    persons: int = 0
    ref_faces: int = 0
    query_faces: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "pre": self.pre,
            "scene": self.scene,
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


def _file_verdicts(conn: sqlite3.Connection, final: dict[int, int], kind: str) -> set[tuple[int, int]]:
    """(file id, person) pairs the owner said are the person (`member`) or not (`not_member`), while the file is as
    it was when decided."""
    out: set[tuple[int, int]] = set()
    for file_id, person, file_fp, fp in conn.execute(
        "SELECT v.file_id, v.a_person, v.file_fp, f.fp FROM verdicts v JOIN files f ON f.id = v.file_id"
        " WHERE v.kind = ? AND v.revoked_at IS NULL AND v.a_person IS NOT NULL",
        (kind,),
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


def file_persons(conn: sqlite3.Connection, settings: Settings) -> dict[int, int]:
    """Each file of a person's folders -> the person (as the reference of `pre` has them; `serve`'s search too)."""
    return _read_files(conn, settings).ref_person


def match_people(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    what: set[str],
    use_gpu: bool = True,
    scene: bool = False,
) -> MatchReport:
    report = MatchReport()
    make_pre = "pre" in what
    make_reps = bool(what & {"pairs", "outliers"})
    if not (make_pre or make_reps):
        return report

    version = _data_version(conn)  # before reading anything: a change made from here on makes these stale
    emit.phase("read", "ファイルと顔を読む", None)
    files = _read_files(conn, settings)
    cancel.check()
    with open_store(conn, data_dir, face_kind(conn)) as store:
        ref = load_faces(conn, store, settings.faces, [f for f in files.ref_person if f in files.done])
        cancel.check()
        qry = (
            load_faces(conn, store, settings.faces, [f for f in files.queries if f in files.done]) if make_pre else None
        )
    cancel.check()
    report.persons = len(set(files.ref_person.values()))
    report.ref_faces = len(ref)
    report.query_faces = 0 if qry is None else len(qry)

    pre_rows = None
    if qry is not None:
        scenes = _scenes(conn, data_dir, files, qry, settings, emit, cancel, use_gpu, report) if scene else None
        pre_rows = _pre(conn, files, ref, qry, emit, cancel, run_id, use_gpu, report, scenes)
    reps_rows = pair_rows = outlier_rows = None
    if make_reps:
        reps = _reps(files, ref, settings, emit, cancel, run_id, report)
        reps_rows = reps.rows
        if "pairs" in what:
            pair_rows = _pairs(conn, files, reps.units, settings, emit, cancel, run_id, use_gpu, report)
        if "outliers" in what:
            outlier_rows = _outliers(conn, files, reps, settings, emit, cancel, run_id, use_gpu, report)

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
        if pair_rows is not None:
            conn.execute("DELETE FROM person_pairs")
            conn.executemany(
                "INSERT INTO person_pairs (a_person, b_person, score, n_matched, n_reps, a_face_id, b_face_id, run_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                pair_rows,
            )
        if outlier_rows is not None:
            conn.execute("DELETE FROM member_outliers")
            conn.executemany(
                "INSERT INTO member_outliers (file_id, person_id, own_score, best_other_person, best_other_score,"
                " reason, run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                outlier_rows,
            )
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return report


def _same_content(files: _Files, not_member: set[tuple[int, int]]) -> dict[int, list[int]]:
    """Each file to sort: the persons holding a file of the same fp or full_hash."""
    same_of: dict[tuple[str, str], set[int]] = {}
    for fid, person in files.ref_person.items():
        for key in _content_keys(*files.content[fid]):
            same_of.setdefault(key, set()).add(person)
    same: dict[int, list[int]] = {}
    for fid in files.queries:
        holders = {p for key in _content_keys(*files.content[fid]) for p in same_of.get(key, ())}
        holders = {p for p in holders if (fid, p) not in not_member}
        if holders:
            same[fid] = sorted(holders)
    return same


# file id -> (person, likeness, the file's frames.id, the person's frames.id), most alike first
_Scenes = dict[int, list[tuple[int, float, int, int]]]


def _scenes(
    conn: sqlite3.Connection,
    data_dir: Path,
    files: _Files,
    qry: FaceSet,
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    use_gpu: bool,
    report: MatchReport,
) -> _Scenes:
    """The scene candidates of the analysed files to sort that have no face in `qry`."""
    faceless = {f for f in files.queries if f in files.done} - set(qry.file_ids.tolist())
    emit.phase("scene", "顔のないファイルの候補を探す", None)
    out: _Scenes = {}
    mine = load_scenes(conn, data_dir, faceless)
    if len(mine):
        theirs = load_scenes(conn, data_dir, files.ref_person.keys() & files.done)
        cancel.check()
        persons = sorted(set(files.ref_person.values()))
        index = {p: i for i, p in enumerate(persons)}
        not_member = _file_verdicts(conn, files.final, "not_member")
        away = not_member | {(f, p) for f, ps in _same_content(files, not_member).items() for p in ps}

        def progress(done: int, total: int) -> None:
            cancel.check()
            emit.progress("scene", done, total, force=done == total)

        top = file_top_people(
            mine.vecs,
            mine.file_ids,
            theirs.vecs,
            np.array([index[files.ref_person[f]] for f in theirs.file_ids.tolist()], np.int64),
            top=TOP,
            k=SCENE_NEIGHBOURS,
            use_gpu=use_gpu,
            exclude={(f, index[p]) for f, p in away if p in index},
            progress=progress,
        )
        for fid, found in top.items():
            near = [
                (persons[pi], score, int(mine.frame_ids[q]), int(theirs.frame_ids[r]))
                for pi, score, q, r in found
                if score >= settings.lookup.scene_min
            ]
            if near:
                out[fid] = near
    cancel.check()
    report.scene = {"files": len(faceless), "files_with_rows": len(out)}
    return out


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
    scenes: _Scenes | None = None,
) -> list[tuple[Any, ...]]:
    not_member = _file_verdicts(conn, files.final, "not_member")
    same = _same_content(files, not_member)
    persons = sorted(set(files.ref_person.values()))
    index = {p: i for i, p in enumerate(persons)}
    emit.phase("match", "候補を探す", len(qry))
    exclude = {(f, index[p]) for f, p in not_member if p in index}
    holders = {(f, index[p]) for f, ps in same.items() for p in ps if p in index}
    top = file_people_by_points(
        qry.vecs,
        qry.file_ids,
        ref.vecs,
        np.array([index[files.ref_person[int(f)]] for f in ref.file_ids.tolist()], np.int64),
        files.videos,
        top=TOP,
        k=NEIGHBOURS,
        use_gpu=use_gpu,
        exclude=exclude,
        leave_out=holders,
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
        if scenes is not None:
            ranked += [(p, score, "scene", q, r) for p, score, q, r in scenes.get(fid, [])]
        for rank, (p, score, via, q_id, ref_id) in enumerate(ranked[:TOP], 1):
            rows.append((fid, rank, p, float(score), via, q_id, ref_id, run_id))
    report.pre = {"files": len(files.queries), "files_with_rows": len({r[0] for r in rows})}
    return rows


def largest_group(faces: FaceSet, sim: float) -> np.ndarray:
    """The rows of one person's largest group of faces (by the files in it; the lower label on a tie)."""
    if len(faces) == 0:
        return np.zeros(0, np.int64)
    rows = np.arange(len(faces))
    if len(rows) > MAX_FACES_PER_PERSON:
        rows = rows[np.argsort(-faces.quality, kind="stable")[:MAX_FACES_PER_PERSON]]
    labels = group_faces(faces.vecs[rows], sim)
    files_of: dict[int, set[int]] = {}
    for r, lab in zip(rows.tolist(), labels.tolist(), strict=True):
        files_of.setdefault(lab, set()).add(int(faces.file_ids[r]))
    largest = min(files_of, key=lambda lab: (-len(files_of[lab]), lab))
    return rows[labels == largest]


def person_reps(faces: FaceSet, group: np.ndarray, n: int) -> list[int]:
    """The rows of one person's representative faces, rank order: picked from `group` (rows), at most one per
    file."""
    sel = group
    return [int(sel[i]) for i in pick_reps(faces.vecs[sel], faces.quality[sel], faces.file_ids[sel], n)]


@dataclass
class _Reps:
    faces: FaceSet  # the reference, videos condensed
    rows: list[tuple[int, int, int, int]] = field(default_factory=list)  # of person_reps
    units: list[Unit] = field(default_factory=list)
    main_files: set[int] = field(default_factory=set)  # the files in their person's largest group


def _reps(
    files: _Files,
    ref: FaceSet,
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    report: MatchReport,
) -> _Reps:
    people = settings.people
    faces = condense_videos(ref, files.videos, VIDEO_FACES_PER_PERSON, people.cluster_sim)
    rows_of: dict[int, list[int]] = {}
    for row, fid in enumerate(faces.file_ids.tolist()):
        rows_of.setdefault(files.ref_person[fid], []).append(row)
    emit.phase("reps", "人物ごとの代表の顔", len(rows_of))
    out = _Reps(faces)
    for i, person in enumerate(sorted(rows_of), start=1):
        cancel.check()
        own = faces.take(rows_of[person])
        group = largest_group(own, people.cluster_sim)
        out.main_files.update(own.file_ids[group].tolist())
        picked = person_reps(own, group, people.reps_per_person)
        for rank, r in enumerate(picked, start=1):
            out.rows.append((person, rank, int(own.face_ids[r]), run_id))
        out.units.append(Unit(person, own.vecs[picked], [int(own.face_ids[r]) for r in picked]))
        emit.progress("reps", i, len(rows_of), force=i == len(rows_of))
    report.reps = {"persons": len(rows_of), "faces": len(out.rows)}
    return out


def _different(conn: sqlite3.Connection, final: dict[int, int]) -> set[tuple[int, int]]:
    """The pairs of persons (lower id first) the owner said are different people, as the persons stand now."""
    out: set[tuple[int, int]] = set()
    for a, b in conn.execute(
        "SELECT a_person, b_person FROM verdicts WHERE kind = 'different' AND revoked_at IS NULL"
        " AND a_person IS NOT NULL"
    ):
        fa, fb = final.get(a, a), final.get(b, b)
        if fa != fb:
            out.add((min(fa, fb), max(fa, fb)))
    return out


def _pairs(
    conn: sqlite3.Connection,
    files: _Files,
    units: list[Unit],
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    use_gpu: bool,
    report: MatchReport,
) -> list[tuple[Any, ...]]:
    people = settings.people
    emit.phase("pairs", "統合候補を探す", None)
    found = person_pairs(
        units,
        _different(conn, files.final),
        people.knn_k,
        people.partners_per_person,
        people.review_threshold,
        use_gpu,
    )
    cancel.check()
    report.pairs = {
        "pairs": len(found),
        "propose": sum(1 for p in found if p.score >= people.propose_threshold),
    }
    return [(p.a, p.b, p.score, p.n_matched, p.n_reps, p.a_face, p.b_face, run_id) for p in found]


def _outliers(
    conn: sqlite3.Connection,
    files: _Files,
    reps: _Reps,
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
    use_gpu: bool,
    report: MatchReport,
) -> list[tuple[Any, ...]]:
    people = settings.people
    emit.phase("outliers", "混入候補を探す", None)
    not_member = _file_verdicts(conn, files.final, "not_member")
    decided = _file_verdicts(conn, files.final, "member") | not_member
    found = find_outliers(
        reps.faces,
        files.ref_person,
        reps.main_files,
        reps.units,
        {f for f, p in decided if files.ref_person.get(f) == p},
        not_member,
        _different(conn, files.final),
        Limits(settings.lookup.mid, people.review_threshold, people.propose_threshold, people.min_faced_files),
        use_gpu,
    )
    cancel.check()
    report.outliers = {
        "files": len(found),
        "other_person": sum(1 for o in found if o.reason == "other_person"),
        "minority": sum(1 for o in found if o.reason == "minority"),
    }
    return [(o.file_id, o.person, o.own_score, o.other, o.other_score, o.reason, run_id) for o in found]
