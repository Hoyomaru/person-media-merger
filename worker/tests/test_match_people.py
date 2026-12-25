"""match-people (design doc 4.3), all it makes: made-up files under tmp_path, with made-up face vectors written straight
into the DB and the face feature store (no pictures, no models), and the folder roles set by hand."""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
from conftest import run_worker
from pmm_worker import config, db, match_people, scan
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import FACE_DIM
from pmm_worker.errors import Cancelled
from pmm_worker.knn import cpu_top_k, top_k
from pmm_worker.people.faces import FaceSet
from pmm_worker.people.match import PICTURE_OFF, VIDEO_OFF, file_people_by_points, file_top_people
from pmm_worker.people.outliers import Limits, find_outliers
from pmm_worker.people.pairs import Unit, pair_score

PERSON_ROOT, PRE = "人物", "Pre"
RNG = np.random.default_rng(11)
PEOPLE: dict[str, np.ndarray] = {}


def person_vec(name: str) -> np.ndarray:
    if name not in PEOPLE:
        v = RNG.standard_normal(FACE_DIM)
        PEOPLE[name] = v / np.linalg.norm(v)
    return PEOPLE[name]


def face_of(name: str) -> np.ndarray:
    """A face of `name`: the person's direction with noise of length about 0.5 (two faces about 0.8 alike)."""
    v = person_vec(name) + RNG.standard_normal(FACE_DIM) * 0.5 / np.sqrt(FACE_DIM)
    return (v / np.linalg.norm(v)).astype(np.float32)


class Env:
    def __init__(self, tmp: Path, data_dir: Path, out):
        self.data_dir, self.out = data_dir, out
        self.roots = {PERSON_ROOT: tmp / PERSON_ROOT, PRE: tmp / PRE}
        self.settings = config.load(
            {
                "roots": [
                    {"name": PERSON_ROOT, "path": str(self.roots[PERSON_ROOT]), "kind": "person"},
                    {"name": PRE, "path": str(self.roots[PRE]), "kind": "unsorted"},
                ]
            }
        )
        self.conn = db.open_db(data_dir)
        self.faces: dict[tuple[str, str], list[str]] = {}
        self.unanalysed: set[tuple[str, str]] = set()

    def file(self, root: str, rel: str, *people: str, analysed: bool = True) -> None:
        path = self.roots[root] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8 made-up " + rel.encode())
        self.faces[(root, rel)] = list(people)
        if not analysed:
            self.unanalysed.add((root, rel))

    def analyse(self) -> None:
        scan.scan_roots(self.conn, self.settings, self.out.emit, CancelWatch())
        with FeatureStore(self.conn, self.data_dir / "features" / "face_kprpe", "face_kprpe", FACE_DIM) as store:
            for (root, rel), people in self.faces.items():
                if (root, rel) in self.unanalysed:
                    continue
                fid = self.id(root, rel)
                self.conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (fid,))
                frame = self.conn.execute("INSERT INTO frames (file_id, idx) VALUES (?, 0)", (fid,)).lastrowid
                if not people:
                    continue
                locs = store.append(np.stack([face_of(p) for p in people]))
                for shard, row in locs:
                    face = self.conn.execute(
                        "INSERT INTO faces (file_id, frame_id, det_score, face_px) VALUES (?, ?, 0.9, 120)", (fid, frame)
                    ).lastrowid
                    self.conn.execute("INSERT INTO face_vecs VALUES (?, 'face_kprpe', ?, ?)", (face, shard, row))
            store.commit()

    def id(self, root: str, rel: str) -> int:
        return self.conn.execute("SELECT id FROM files WHERE root=? AND rel_path=?", (root, rel)).fetchone()[0]

    def role(self, rel: str, role: str, needs_check: int = 0) -> None:
        self.conn.execute(
            "UPDATE folders SET role=?, needs_check=? WHERE root=? AND rel_dir=?", (role, needs_check, PERSON_ROOT, rel)
        )

    def person(self, rel: str, name: str) -> int:
        pid = self.conn.execute("INSERT INTO persons (name, created_at) VALUES (?, 't')", (name,)).lastrowid
        self.conn.execute(
            "UPDATE folders SET role='person', person_id=?, is_primary=1 WHERE root=? AND rel_dir=?",
            (pid, PERSON_ROOT, rel),
        )
        return pid

    def run(self, what=frozenset({"pre"}), cancel: CancelWatch | None = None) -> match_people.MatchReport:
        run_id = db.start_run(self.conn, "match-people", {})
        self.run_id = run_id
        return match_people.match_people(
            self.conn, self.settings, self.data_dir, self.out.emit, cancel or CancelWatch(), run_id, set(what), False
        )

    def cands(self, root: str, rel: str) -> list[tuple[int, str, float]]:
        """(person, via, score) of a file, by rank."""
        return [
            (p, via, score)
            for p, via, score in self.conn.execute(
                "SELECT person_id, via, score FROM match_candidates WHERE file_id=? ORDER BY rank",
                (self.id(root, rel),),
            )
        ]

    def persons_of(self, root: str, rel: str) -> list[int]:
        return [p for p, _, _ in self.cands(root, rel)]


@pytest.fixture
def env(tmp_path, data_dir, out):
    e = Env(tmp_path, data_dir, out)
    yield e
    e.conn.close()


def build(env: Env) -> dict[str, int]:
    """Persons A, B and C (C merged into A), a group, a sort folder checked and one not, and the Pre files."""
    for i in range(4):
        env.file(PERSON_ROOT, f"女優\\A\\a{i}.jpg", "A")
        env.file(PERSON_ROOT, f"女優\\B\\b{i}.jpg", "B")
        env.file(PERSON_ROOT, f"C\\c{i}.jpg", "C")
        env.file(PERSON_ROOT, f"集合\\g{i}.jpg", "G")
    env.file(PERSON_ROOT, "女優\\A\\2023\\a.jpg", "A2")  # content: A's, though another face
    env.file(PERSON_ROOT, "箱\\x.jpg", "B")
    env.file(PERSON_ROOT, "確かめ\\y.jpg", "A")
    env.file(PRE, "撮影\\p0.jpg", "A")
    env.file(PRE, "撮影\\p1.jpg", "B")
    env.file(PRE, "撮影\\p2.jpg", "B", "A")
    env.file(PRE, "撮影\\p3.jpg")  # no face
    env.file(PRE, "撮影\\c.jpg", "C")
    env.file(PRE, "撮影\\g.jpg", "G")
    env.file(PRE, "撮影\\a2.jpg", "A2")
    env.file(PRE, "撮影\\same.jpg", "B")  # the same content as a file of A's
    env.file(PRE, "未\\u.jpg", analysed=False)  # the same content as a file of B's
    env.analyse()
    env.role("", "category")
    env.role("女優", "category")
    env.role("女優\\A\\2023", "content")
    ids = {"A": env.person("女優\\A", "A"), "B": env.person("女優\\B", "B"), "C": env.person("C", "C")}
    env.conn.execute("UPDATE persons SET merged_into=? WHERE id=?", (ids["A"], ids["C"]))
    env.role("集合", "group")
    env.role("箱", "sort")
    env.role("確かめ", "sort", needs_check=1)
    env.conn.execute(
        "UPDATE files SET fp='b2:aaa' WHERE id IN (?, ?)",
        (env.id(PERSON_ROOT, "女優\\A\\a0.jpg"), env.id(PRE, "撮影\\same.jpg")),
    )
    env.conn.execute(
        "UPDATE files SET full_hash='bbb' WHERE id IN (?, ?)",
        (env.id(PERSON_ROOT, "女優\\B\\b1.jpg"), env.id(PRE, "未\\u.jpg")),
    )
    return ids


def test_each_file_to_sort_gets_its_nearest_persons(env):
    ids = build(env)
    a, b = ids["A"], ids["B"]
    report = env.run()
    assert env.persons_of(PRE, "撮影\\p0.jpg")[0] == a
    assert env.persons_of(PRE, "撮影\\p1.jpg")[0] == b
    assert set(env.persons_of(PRE, "撮影\\p2.jpg")) == {a, b}
    assert env.cands(PRE, "撮影\\p2.jpg")[0][2] > 0.6 and env.cands(PRE, "撮影\\p2.jpg")[1][2] > 0.6
    assert env.persons_of(PRE, "撮影\\p3.jpg") == []
    # a merged person's faces are the person it was merged into; content folders are their person's
    assert env.persons_of(PRE, "撮影\\c.jpg")[0] == a
    assert env.persons_of(PRE, "撮影\\a2.jpg")[0] == a
    # the sort folder the owner no longer checks is sorted; the one still to check is not (#26)
    assert env.persons_of(PERSON_ROOT, "箱\\x.jpg")[0] == b
    assert env.persons_of(PERSON_ROOT, "確かめ\\y.jpg") == []
    # a group is never a reference, and no person is ever a candidate of their own files
    persons = {r[0] for r in env.conn.execute("SELECT DISTINCT person_id FROM match_candidates")}
    assert persons <= {a, b}
    ref_files = {env.id(PERSON_ROOT, rel) for (root, rel) in env.faces if root == PERSON_ROOT and "箱" not in rel}
    assert not ref_files & {r[0] for r in env.conn.execute("SELECT file_id FROM match_candidates")}
    # at most 3 a file, ranks from 1
    for n, low, high in env.conn.execute(
        "SELECT COUNT(*), MIN(rank), MAX(rank) FROM match_candidates GROUP BY file_id"
    ):
        assert n <= 3 and low == 1 and high == n
    # the faces shown side by side: one of the file's and one of the person's
    q_face, ref_face = env.conn.execute(
        "SELECT q_face_id, ref_face_id FROM match_candidates WHERE file_id=? AND rank=1", (env.id(PRE, "撮影\\p0.jpg"),)
    ).fetchone()
    (q_file,) = env.conn.execute("SELECT file_id FROM faces WHERE id=?", (q_face,)).fetchone()
    (ref_rel,) = env.conn.execute(
        "SELECT f.rel_path FROM faces fc JOIN files f ON f.id=fc.file_id WHERE fc.id=?", (ref_face,)
    ).fetchone()
    assert q_file == env.id(PRE, "撮影\\p0.jpg") and ref_rel.startswith(("女優\\A\\", "C\\"))
    assert report.summary()["pre"] == {"files": 10, "files_with_rows": 9}  # 9 Pre + 箱; p3 has no face
    assert report.persons == 2


def test_the_files_to_sort_are_the_apps(env):
    """tests/golden/files_to_sort.json: the app's list (pmm-db's tests/db.rs reads the same file) and the candidates
    are of the same files."""
    data = json.loads((Path(__file__).parents[2] / "tests/golden/files_to_sort.json").read_text(encoding="ascii"))
    env.conn.executemany(
        "INSERT INTO folders (root, rel_dir, role, needs_check, present) VALUES (?, ?, ?, ?, ?)",
        [(PERSON_ROOT, f["rel_dir"], f["role"], f["needs_check"], f["present"]) for f in data["folders"]],
    )
    env.conn.executemany(
        "INSERT INTO files (root, rel_path, kind) VALUES (?, ?, 'image')",
        [(PERSON_ROOT, c["rel_path"]) for c in data["cases"]],
    )
    got = set(match_people._read_files(env.conn, env.settings).queries)
    assert got == {env.id(PERSON_ROOT, c["rel_path"]) for c in data["cases"] if c["to_sort"]}


def test_the_same_content_comes_first(env):
    ids = build(env)
    env.run()
    same = env.cands(PRE, "撮影\\same.jpg")
    assert same[0] == (ids["A"], "same_content", 1.0)
    assert same[1][:2] == (ids["B"], "face")
    row = env.conn.execute(
        "SELECT q_face_id, ref_face_id FROM match_candidates WHERE file_id=? AND rank=1",
        (env.id(PRE, "撮影\\same.jpg"),),
    ).fetchone()
    assert tuple(row) == (None, None)
    # not analysed yet, but the content is known
    assert env.cands(PRE, "未\\u.jpg") == [(ids["B"], "same_content", 1.0)]


def test_not_member_keeps_the_person_away_while_the_file_is_the_same(env):
    ids = build(env)
    p0, u = env.id(PRE, "撮影\\p0.jpg"), env.id(PRE, "未\\u.jpg")
    env.conn.execute(
        "INSERT INTO verdicts (kind, a_person, file_id, file_fp, decided_at) VALUES ('not_member', ?, ?, NULL, 't')",
        (ids["A"], p0),
    )
    # merged away since: stands for the person it was merged into
    env.conn.execute(
        "INSERT INTO verdicts (kind, a_person, file_id, file_fp, decided_at) VALUES ('not_member', ?, ?, NULL, 't')",
        (ids["B"], u),
    )
    env.run()
    assert ids["A"] not in env.persons_of(PRE, "撮影\\p0.jpg")
    assert env.persons_of(PRE, "撮影\\p0.jpg")  # the others still come
    assert env.cands(PRE, "未\\u.jpg") == []
    # revoked, or the file changed since: the decision lapses
    env.conn.execute("UPDATE verdicts SET revoked_at='t' WHERE file_id=?", (p0,))
    env.conn.execute("UPDATE verdicts SET file_fp='old' WHERE file_id=?", (u,))
    env.run()
    assert env.persons_of(PRE, "撮影\\p0.jpg")[0] == ids["A"]
    assert env.persons_of(PRE, "未\\u.jpg") == [ids["B"]]


def test_rebuilt_whole_with_the_data_version_it_read(env):
    build(env)
    env.conn.execute(
        "INSERT INTO match_candidates VALUES (999, 1, 1, 0.9, 'face', NULL, NULL, ?)",
        (db.start_run(env.conn, "match-people", {}),),
    )
    env.conn.execute("UPDATE meta SET value='5' WHERE key='data_version'")
    env.run()
    first = env.conn.execute("SELECT * FROM match_candidates ORDER BY file_id, rank").fetchall()
    assert not [r for r in first if r[0] == 999]
    assert {r[7] for r in first} == {env.run_id}
    (version,) = env.conn.execute("SELECT data_version FROM worker_runs WHERE id=?", (env.run_id,)).fetchone()
    assert version == 5
    env.run()
    again = env.conn.execute("SELECT * FROM match_candidates ORDER BY file_id, rank").fetchall()
    assert [r[:7] for r in again] == [r[:7] for r in first]


def test_cancel_writes_nothing(env):
    build(env)
    env.run()
    before = env.conn.execute("SELECT * FROM match_candidates ORDER BY file_id, rank").fetchall()
    env.conn.execute("DELETE FROM verdicts")
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        env.run(cancel=cancel)
    assert env.conn.execute("SELECT * FROM match_candidates ORDER BY file_id, rank").fetchall() == before


def test_what_is_asked_for_is_made_and_the_rest_left(env):
    build(env)
    report = env.run(what={"pre", "pairs", "outliers"})
    assert env.out.items("warn") == []
    assert report.pre["files"] == 10 and None not in (report.reps, report.pairs, report.outliers)
    only = env.run(what={"pairs"})
    assert only.pre is None and only.outliers is None and only.reps is not None
    assert env.conn.execute("SELECT COUNT(*) FROM match_candidates").fetchone()[0] > 0  # left as they were


def reps_of(env: Env, person: int) -> list[tuple[int, str]]:
    """(rank, the file's rel_path) of a person's representative faces."""
    return [
        (rank, rel)
        for rank, rel in env.conn.execute(
            "SELECT r.rank, f.rel_path FROM person_reps r JOIN faces fc ON fc.id = r.face_id"
            " JOIN files f ON f.id = fc.file_id WHERE r.person_id=? ORDER BY r.rank",
            (person,),
        )
    ]


def build_reps(env: Env) -> dict[str, int]:
    """P: 6 files of P's face, 2 of another face (Q) and 1 with both. R: 3 files, and M (merged into R) 2 more.
    E: no faces."""
    for i in range(6):
        env.file(PERSON_ROOT, f"P\\p{i}.jpg", "P")
    env.file(PERSON_ROOT, "P\\q0.jpg", "Q")
    env.file(PERSON_ROOT, "P\\q1.jpg", "Q")
    env.file(PERSON_ROOT, "P\\pq.jpg", "Q", "P")
    for i in range(3):
        env.file(PERSON_ROOT, f"R\\r{i}.jpg", "R")
    env.file(PERSON_ROOT, "M\\m0.jpg", "R")
    env.file(PERSON_ROOT, "M\\m1.jpg", "R")
    env.file(PERSON_ROOT, "E\\e.jpg")
    env.file(PRE, "p.jpg", "P")
    env.analyse()
    env.role("", "category")
    ids = {name: env.person(name, name) for name in ("P", "R", "M", "E")}
    env.conn.execute("UPDATE persons SET merged_into=? WHERE id=?", (ids["R"], ids["M"]))
    return ids


def test_reps_come_from_the_persons_largest_group(env):
    ids = build_reps(env)
    # the best-quality face of P's comes first
    best = env.conn.execute(
        "SELECT fc.id FROM faces fc JOIN files f ON f.id = fc.file_id WHERE f.rel_path='P\\p3.jpg'"
    ).fetchone()[0]
    env.conn.execute("UPDATE faces SET det_score=0.99 WHERE id=?", (best,))
    report = env.run(what={"pairs"})
    p = reps_of(env, ids["P"])
    assert [r for r, _ in p] == list(range(1, 8))  # one per file of P's group: 6 + pq
    assert p[0][1] == "P\\p3.jpg"
    assert {rel for _, rel in p} == {f"P\\p{i}.jpg" for i in range(6)} | {"P\\pq.jpg"}
    # the face of pq.jpg picked is P's, not Q's
    pq_face = env.conn.execute(
        "SELECT r.face_id FROM person_reps r JOIN faces fc ON fc.id = r.face_id JOIN files f ON f.id = fc.file_id"
        " WHERE f.rel_path='P\\pq.jpg'"
    ).fetchone()[0]
    first_pq = env.conn.execute(
        "SELECT MIN(fc.id) FROM faces fc JOIN files f ON f.id = fc.file_id WHERE f.rel_path='P\\pq.jpg'"
    ).fetchone()[0]
    assert pq_face == first_pq + 1  # pq.jpg's faces were written Q then P
    # a merged person's files are the person it was merged into; a person without faces gets nothing
    assert {rel for _, rel in reps_of(env, ids["R"])} == {"R\\r0.jpg", "R\\r1.jpg", "R\\r2.jpg", "M\\m0.jpg", "M\\m1.jpg"}
    assert reps_of(env, ids["M"]) == [] and reps_of(env, ids["E"]) == []
    assert report.reps == {"persons": 2, "faces": 12} and report.pre is None
    assert {r[0] for r in env.conn.execute("SELECT run_id FROM person_reps")} == {env.run_id}
    assert env.conn.execute("SELECT COUNT(*) FROM match_candidates").fetchone()[0] == 0  # pre not asked for


def test_reps_per_person_caps_them_and_a_run_rebuilds_them_whole(env):
    ids = build_reps(env)
    env.run(what={"outliers"})
    env.conn.execute("INSERT INTO person_reps VALUES (999, 1, 1, ?)", (env.run_id,))
    env.settings = replace(env.settings, people=replace(env.settings.people, reps_per_person=3))
    env.run(what={"pairs", "outliers"})
    assert [r for r, _ in reps_of(env, ids["P"])] == [1, 2, 3]
    assert [r for r, _ in reps_of(env, ids["R"])] == [1, 2, 3]
    assert env.conn.execute("SELECT COUNT(*) FROM person_reps WHERE person_id=999").fetchone()[0] == 0
    # pre alone leaves them as they are
    before = env.conn.execute("SELECT * FROM person_reps ORDER BY person_id, rank").fetchall()
    report = env.run(what={"pre"})
    assert report.reps is None
    assert env.conn.execute("SELECT * FROM person_reps ORDER BY person_id, rank").fetchall() == before


def test_cancel_writes_no_reps(env):
    build_reps(env)
    env.run(what={"pairs"})
    before = env.conn.execute("SELECT * FROM person_reps ORDER BY person_id, rank").fetchall()
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        env.run(what={"pre", "pairs"}, cancel=cancel)
    assert env.conn.execute("SELECT * FROM person_reps ORDER BY person_id, rank").fetchall() == before


def test_person_reps_picks_from_the_largest_group():
    a, b = unit((0, 1)), unit((1, 1))
    vecs = np.stack([b, a, unit((0, 1), (2, 0.1)), unit((0, 1), (3, 0.1)), b]).astype(np.float32)
    faces = FaceSet(
        np.arange(10, 15, dtype=np.int64),
        np.array([1, 2, 3, 4, 5], np.int64),
        np.array([0.99, 0.5, 0.6, 0.7, 0.4], np.float32),
        vecs,
    )
    # the a-like rows (1, 2, 3) outnumber the b-like ones (0, 4) though row 0 is the best face of all; within them the
    # best first (3), then the one least like it (2)
    group = match_people.largest_group(faces, 0.5)
    assert group.tolist() == [1, 2, 3]
    assert match_people.person_reps(faces, group, 8) == [3, 2, 1]
    assert match_people.person_reps(faces, group, 1) == [3]
    none = faces.take([])
    assert match_people.person_reps(none, match_people.largest_group(none, 0.5), 8) == []


def build_pairs(env: Env, split: int = 2) -> dict[str, int]:
    """One person's faces (S) split over `split` persons S1, S2, ...; T another person's."""
    names = [f"S{i}" for i in range(1, split + 1)]
    for name in names:
        for i in range(3):
            env.file(PERSON_ROOT, f"{name}\\s{i}.jpg", "S")
    for i in range(3):
        env.file(PERSON_ROOT, f"T\\t{i}.jpg", "T")
    env.analyse()
    env.role("", "category")
    return {name: env.person(name, name) for name in [*names, "T"]}


def pairs_of(env: Env) -> list[tuple[int, int]]:
    return [tuple(r) for r in env.conn.execute("SELECT a_person, b_person FROM person_pairs ORDER BY a_person, b_person")]


def different(env: Env, a: int, b: int) -> None:
    env.conn.execute(
        "INSERT INTO verdicts (kind, a_person, b_person, decided_at) VALUES ('different', ?, ?, 't')", (a, b)
    )


def test_one_person_split_in_two_is_a_merge_candidate(env):
    ids = build_pairs(env)
    s1, s2 = ids["S1"], ids["S2"]
    report = env.run(what={"pairs"})
    assert pairs_of(env) == [(min(s1, s2), max(s1, s2))]
    score, n_matched, n_reps, a_face, b_face, run = env.conn.execute(
        "SELECT score, n_matched, n_reps, a_face_id, b_face_id, run_id FROM person_pairs"
    ).fetchone()
    assert score > 0.6 and n_matched == n_reps == 3 and run == env.run_id
    # the faces shown side by side: a's and b's
    owner = {
        face: rel.split("\\")[0]
        for face, rel in env.conn.execute("SELECT fc.id, f.rel_path FROM faces fc JOIN files f ON f.id = fc.file_id")
    }
    assert (owner[a_face], owner[b_face]) == ("S1", "S2")
    assert report.pairs == {"pairs": 1, "propose": 1}


def test_different_people_and_merged_persons_are_not_candidates(env):
    ids = build_pairs(env, split=3)
    s1, s2, s3 = ids["S1"], ids["S2"], ids["S3"]
    env.run(what={"pairs"})
    assert pairs_of(env) == [(s1, s2), (s1, s3), (s2, s3)]
    different(env, s1, s2)
    env.run(what={"pairs"})
    assert pairs_of(env) == [(s1, s3), (s2, s3)]
    # merged: S3 into S2. S3 never comes, and S1-S3 "different" now stands for S1-S2
    env.conn.execute("UPDATE verdicts SET a_person=?, b_person=? WHERE kind='different'", (s1, s3))
    env.conn.execute("UPDATE persons SET merged_into=? WHERE id=?", (s2, s3))
    env.run(what={"pairs"})
    assert pairs_of(env) == []
    # revoked: the pair comes back
    env.conn.execute("UPDATE verdicts SET revoked_at='t'")
    env.run(what={"pairs"})
    assert pairs_of(env) == [(s1, s2)]


def test_partners_per_person_and_rebuilt_whole(env):
    build_pairs(env, split=4)
    env.run(what={"pairs"})
    assert len(pairs_of(env)) == 6
    env.settings = replace(env.settings, people=replace(env.settings.people, partners_per_person=1))
    env.run(what={"pairs"})
    got = pairs_of(env)
    persons = [p for pair in got for p in pair]
    assert len(got) == 2 and len(set(persons)) == 4  # each person in one pair at most
    # outliers or pre alone leave them as they are
    env.run(what={"outliers", "pre"})
    assert pairs_of(env) == got
    # a review threshold above every score: none
    env.settings = replace(env.settings, people=replace(env.settings.people, review_threshold=0.99, propose_threshold=0.99))
    env.run(what={"pairs"})
    assert pairs_of(env) == []


def test_pair_score():
    a = np.stack([unit((0, 1)), unit((1, 1))])
    b = np.stack([unit((0, 1), (2, 0.1)), unit((3, 1)), unit((4, 1))])
    score, n_matched, n_reps, matches = pair_score(a, b, 0.5)
    best = float(a[0] @ b[0])
    # m = 2: the two best of the "best match" similarities (a0-b0 seen from both sides)
    assert abs(score - best) < 1e-6
    assert n_reps == 2 and n_matched == 1  # a has fewer faces: each of a's with its best partner
    assert matches[0][:2] == (0, 0)


def build_outliers(env: Env) -> dict[str, int]:
    """V's folder: 5 files of V's, one of W's, one of V and W together, one of a stranger, one without a face.
    W: 4 files of W's. X: 2 files unlike each other."""
    for i in range(5):
        env.file(PERSON_ROOT, f"V\\v{i}.jpg", "V")
    env.file(PERSON_ROOT, "V\\w.jpg", "W")
    env.file(PERSON_ROOT, "V\\vw.jpg", "W", "V")
    env.file(PERSON_ROOT, "V\\stranger.jpg", "nobody")
    env.file(PERSON_ROOT, "V\\none.jpg")
    for i in range(4):
        env.file(PERSON_ROOT, f"W\\w{i}.jpg", "W")
    env.file(PERSON_ROOT, "X\\x0.jpg", "X")
    env.file(PERSON_ROOT, "X\\x1.jpg", "X'")
    env.analyse()
    env.role("", "category")
    return {name: env.person(name, name) for name in ("V", "W", "X")}


def outliers_of(env: Env) -> dict[str, tuple[int, int | None, str]]:
    """rel_path -> (person, best other person, reason)."""
    return {
        rel: (p, other, reason)
        for rel, p, other, reason in env.conn.execute(
            "SELECT f.rel_path, o.person_id, o.best_other_person, o.reason FROM member_outliers o"
            " JOIN files f ON f.id = o.file_id"
        )
    }


def verdict(env: Env, kind: str, person: int, rel: str) -> int:
    """The owner's verdict on a file as it is now."""
    return env.conn.execute(
        "INSERT INTO verdicts (kind, a_person, file_id, file_fp, decided_at)"
        " SELECT ?, ?, id, fp, 't' FROM files WHERE root=? AND rel_path=?",
        (kind, person, PERSON_ROOT, rel),
    ).lastrowid


def test_another_persons_file_and_a_strangers_are_outliers(env):
    ids = build_outliers(env)
    report = env.run(what={"outliers"})
    # not the photo of both, the file without a face, nor X's (too few files to tell which is X)
    assert outliers_of(env) == {
        "V\\w.jpg": (ids["V"], ids["W"], "other_person"),
        "V\\stranger.jpg": (ids["V"], None, "minority"),
    }
    rows = env.conn.execute(
        "SELECT own_score, best_other_score, run_id FROM member_outliers ORDER BY reason DESC"
    ).fetchall()
    (w_own, w_other, run), (s_own, s_other, _) = rows
    assert w_own < 0.35 and w_other > 0.6 and s_own < 0.35 and s_other is None and run == env.run_id
    assert report.outliers == {"files": 2, "other_person": 1, "minority": 1} and report.pairs is None


def test_member_holds_while_the_file_is_the_same(env):
    ids = build_outliers(env)
    env.conn.execute("UPDATE files SET fp='now' WHERE rel_path='V\\w.jpg'")
    v = verdict(env, "member", ids["V"], "V\\w.jpg")
    env.run(what={"outliers"})
    assert set(outliers_of(env)) == {"V\\stranger.jpg"}
    # the file changed since, or the verdict revoked: it comes back
    env.conn.execute("UPDATE files SET fp='changed' WHERE rel_path='V\\w.jpg'")
    env.run(what={"outliers"})
    assert "V\\w.jpg" in outliers_of(env)
    env.conn.execute("UPDATE files SET fp='now' WHERE rel_path='V\\w.jpg'")
    env.run(what={"outliers"})
    assert "V\\w.jpg" not in outliers_of(env)
    env.conn.execute("UPDATE verdicts SET revoked_at='t' WHERE id=?", (v,))
    env.run(what={"outliers"})
    assert "V\\w.jpg" in outliers_of(env)


def test_not_member_is_left_out_of_outliers(env):
    ids = build_outliers(env)
    # not W: W is not named, and the file is like nobody else
    verdict(env, "not_member", ids["W"], "V\\w.jpg")
    verdict(env, "not_member", ids["V"], "V\\stranger.jpg")
    env.run(what={"outliers"})
    assert outliers_of(env) == {"V\\w.jpg": (ids["V"], None, "minority")}


LIMITS = Limits(mid=0.6, review=0.35, same_person=0.5, min_files=1)


def ask_outliers(vecs, reps1, reps2, different=()) -> list[tuple[int, int | None, str]]:
    """(file, other, reason): files 1, 2, ... of person 1, one face each; persons 1 and 2 with the given
    representatives."""
    n = len(vecs)
    faces = FaceSet(np.arange(n), np.arange(1, n + 1), np.full(n, 0.9, np.float32), np.stack(vecs).astype(np.float32))
    units = [Unit(p, np.stack(r).astype(np.float32), list(range(len(r)))) for p, r in ((1, reps1), (2, reps2))]
    found = find_outliers(
        faces, dict.fromkeys(range(1, n + 1), 1), set(), units, set(), set(), set(different), LIMITS, False
    )
    return [(o.file_id, o.other, o.reason) for o in found]


def test_one_person_split_in_two_is_no_outlier():
    one, two = unit((0, 1)), unit((0, 1), (1, 0.5))  # about 0.9 alike: a merge candidate
    near_two = unit((0, 1), (1, 0.6))
    assert ask_outliers([one, near_two], [one], [two]) == []
    # like the other half only: still the same person, as far as can be told
    assert ask_outliers([unit((1, 1), (0, 0.1))], [one], [two]) == []
    # said to be different people: each file goes by whom it is more alike
    assert ask_outliers([one, near_two], [one], [two], {(1, 2)}) == [(2, 2, "other_person")]


def test_outlier_limits():
    one, two = unit((0, 1)), unit((1, 1))
    cases = [
        unit((0, 0.65), (1, 0.7), (2, 0.3)),  # more like the other, past mid
        unit((0, 0.7), (1, 0.65), (2, 0.3)),  # more like its own
        unit((0, 0.4), (1, 0.55), (2, 0.73)),  # more like the other, but under mid
        unit((0, 0.3), (1, 0.55), (2, 0.78)),  # under review, and the other under mid
    ]
    assert ask_outliers(cases, [one], [two]) == [(1, 2, "other_person"), (4, None, "minority")]


def test_outliers_rebuilt_whole_and_cancel_writes_none(env):
    build_outliers(env)
    env.conn.execute(
        "INSERT INTO member_outliers (file_id, person_id, reason, run_id) VALUES (999, 1, 'minority', ?)",
        (db.start_run(env.conn, "match-people", {}),),
    )
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        env.run(what={"outliers"}, cancel=cancel)
    env.run(what={"pre", "pairs"})
    assert [r[0] for r in env.conn.execute("SELECT file_id FROM member_outliers")] == [999]
    env.run(what={"outliers"})
    assert len(outliers_of(env)) == env.conn.execute("SELECT COUNT(*) FROM member_outliers").fetchone()[0] == 2


def test_nothing_to_compare(env):
    env.file(PRE, "p.jpg", "A")
    env.analyse()
    report = env.run()
    assert report.summary()["pre"] == {"files": 1, "files_with_rows": 0}


# ----- file_top_people and the search (the old tests/test_lookup_match.py) -----

D = 16


def unit(*parts: tuple[int, float]) -> np.ndarray:
    v = np.zeros(D, np.float32)
    for i, x in parts:
        v[i] = x
    return v / np.linalg.norm(v)


def ask(q, qf, ref, ref_person, **kw):
    return file_top_people(
        np.stack(q).astype(np.float32), np.array(qf), np.stack(ref).astype(np.float32), np.array(ref_person), **kw
    )


def test_best_person_first():
    ref = [unit((0, 1)), unit((0, 1), (2, 0.2)), unit((0, 1), (3, 0.2)), unit((1, 1)), unit((1, 1), (2, 0.3))]
    q = unit((1, 1), (4, 0.4))
    got = ask([q], [7], ref, [0, 0, 0, 1, 1])
    assert got[7][0][0] == 1
    assert abs(got[7][0][1] - max(float(q @ r) for r in ref[3:])) < 1e-5


def test_a_file_takes_the_best_of_its_faces():
    ref = [unit((0, 1)), unit((1, 1))]
    a = unit((0, 0.5), (5, 0.866))  # 0.5 alike person 0
    b = unit((1, 0.9), (6, 0.436))  # 0.9 alike person 1
    got = ask([a, b], [3, 3], ref, [0, 1])
    assert [t[0] for t in got[3]] == [1, 0]
    assert abs(got[3][0][1] - 0.9) < 1e-3 and abs(got[3][1][1] - 0.5) < 1e-3


def test_at_most_top_people_and_exclude():
    ref = [unit((i, 1)) for i in range(5)]
    q = unit(*[(i, 1) for i in range(5)])
    got = ask([q], [1], ref, [0, 1, 2, 3, 4])
    assert len(got[1]) == 3
    left = ask([q], [1], ref, [0, 1, 2, 3, 4], exclude={(1, 0), (1, 1), (9, 2)})
    assert [t[0] for t in left[1]] == [2, 3, 4]
    assert ask([q], [1], ref[:1], [0], exclude={(1, 0)}) == {}


def test_no_reference():
    assert file_top_people(np.zeros((1, D), np.float32), np.array([1]), np.zeros((0, D), np.float32), np.zeros(0)) == {}


def test_face_rows_of_the_best_pair():
    ref = [unit((0, 1)), unit((0, 1), (2, 0.5)), unit((1, 1))]
    a = unit((0, 1), (2, 0.45))  # nearest ref row 1
    b = unit((1, 1), (3, 0.2))  # nearest ref row 2 (another person)
    got = ask([b, a], [9, 9], ref, [1, 1, 0])
    best = {p: (s, q, r) for p, s, q, r in got[9]}
    assert best[1][1:] == (1, 1)
    assert best[0][1:] == (0, 2)


# ----- the points of a file's persons (file_people_by_points) -----


def by_points(q, qf, ref, ref_person, videos=(), **kw):
    return file_people_by_points(
        np.stack(q).astype(np.float32),
        np.array(qf),
        np.stack(ref).astype(np.float32),
        np.array(ref_person),
        set(videos),
        **kw,
    )


def test_points_are_the_likeness_and_the_lead_over_the_next_person():
    ref = [unit((0, 1)), unit((1, 1))]
    q = unit((0, 0.7), (1, 0.5), (2, np.sqrt(1 - 0.49 - 0.25)))
    [(first, a, _, _), (second, b, _, _)] = by_points([q], [1], ref, [0, 1])[1]
    assert (first, second) == (0, 1)
    assert abs(a - (0.7 + 0.2 - PICTURE_OFF)) < 1e-5 and abs(b - 0.5) < 1e-5
    # as alike to somebody else: no lead, so fewer points though the likeness is the same; the next has no more
    twins = by_points([q], [1], [ref[0], ref[0]], [0, 1])[1]
    assert [round(x[1], 5) for x in twins] == [round(0.7 - PICTURE_OFF, 5)] * 2
    # a video has its own amount taken off; the points stay within 0 and 1
    assert abs(by_points([q], [1], ref, [0, 1], videos=[1])[1][0][1] - (a + PICTURE_OFF - VIDEO_OFF)) < 1e-5
    assert by_points([ref[0]], [1], ref, [0, 1])[1][0][1] == 1.0 and by_points([ref[0]], [1], ref, [0, 1])[1][1][1] == 0.0


def test_one_frame_of_a_long_video_is_not_enough():
    ref = [unit((0, 1)), unit((1, 1))]
    other = unit((5, 1))
    five = by_points([ref[0], *[other] * 4], [1] * 5, ref, [0, 1], videos=[1])[1][0]
    ten = by_points([ref[0], *[other] * 9], [1] * 10, ref, [0, 1], videos=[1])[1][0]
    both = by_points([ref[0], ref[0], *[other] * 8], [1] * 10, ref, [0, 1], videos=[1])[1][0]
    assert five[0] == ten[0] == both[0] == 0
    assert five[1] == both[1] == 1.0  # 1 of 5, 2 of 10
    assert ten[1] < 1.0
    assert ten[2:] == (0, 0)  # still the most alike pair


def test_who_the_file_is_not_does_not_take_the_lead_away():
    ref = [unit((0, 1)), unit((1, 1))]
    q = unit((0, 0.7), (1, 0.6), (2, np.sqrt(1 - 0.49 - 0.36)))
    [(person, refused, _, _)] = by_points([q], [1], ref, [0, 1], exclude={(1, 0)})[1]
    assert person == 1 and refused > 0.6  # the owner said it is not person 0: person 1 leads
    [(person, held, _, _)] = by_points([q], [1], ref, [0, 1], leave_out={(1, 0)})[1]
    # person 0 has the same file: listed already, and still the likelier one, so person 1 has only its likeness
    assert person == 1 and abs(held - 0.6) < 1e-5 and refused > held + 0.1
    assert by_points([q], [1], ref[:1], [0], exclude={(1, 0)}) == {} == by_points([q], [1], ref[:1], [0], leave_out={(1, 0)})


def test_cpu_search_is_exact():
    q = RNG.standard_normal((40, D)).astype(np.float32)
    t = RNG.standard_normal((300, D)).astype(np.float32)
    sims, idx = cpu_top_k(q, t, 5)
    full = q @ t.T
    want = np.argsort(-full, axis=1, kind="stable")[:, :5]
    assert (idx == want).all()
    assert np.allclose(sims, np.take_along_axis(full, want, 1))
    few_s, few_i = top_k(q, t[:2], 5, use_gpu=False)
    assert (few_i[:, 2:] == -1).all() and np.isneginf(few_s[:, 2:]).all()


def test_a_few_queries_do_not_go_to_the_gpu(monkeypatch, capsys):
    from pmm_worker import knn

    def broken(*_a, **_k):
        raise knn.GpuSearchUnavailable("no device")

    monkeypatch.setattr(knn, "gpu_top_k", broken)
    t = RNG.standard_normal((100, D)).astype(np.float32)
    top_k(t[: knn.CPU_QUERIES], t, 3)
    assert capsys.readouterr().err == ""
    sims, idx = top_k(t, t, 3)
    assert "no device" in capsys.readouterr().err
    monkeypatch.setattr(knn, "CPU_SCORES", 700)  # 7 rows at a time
    again = cpu_top_k(t, t, 3)
    assert (again[1] == idx).all() and np.allclose(again[0], sims)


def test_the_distances_are_scipys():
    from scipy.spatial.distance import pdist

    from pmm_worker.people import cluster

    v = RNG.standard_normal((cluster._BLOCK + 40, 16)).astype(np.float32)
    v[3] = v[7]
    assert np.allclose(cluster.cosine_distances(v), pdist(v.astype(np.float64), "cosine"), atol=1e-12)


def test_match_people_command(protocol, tmp_path, data_dir):
    people, pre = tmp_path / "people", tmp_path / "pre"
    (people / "A").mkdir(parents=True)
    (people / "A" / "a.jpg").write_bytes(b"made-up a")
    pre.mkdir()
    (pre / "p.jpg").write_bytes(b"made-up a")
    (data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = 'P'\npath = '{people.as_posix()}'\nkind = 'person'\n"
        f"[[roots]]\nname = 'Pre'\npath = '{pre.as_posix()}'\nkind = 'unsorted'\n",
        encoding="utf-8",
    )
    assert run_worker(protocol, "scan", "--data-dir", data_dir)[0] == 0
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    try:
        conn.execute("INSERT INTO persons (id, name, created_at) VALUES (1, 'A', 't')")
        conn.execute("UPDATE folders SET role='person', person_id=1, is_primary=1 WHERE rel_dir='A'")
        conn.execute("UPDATE files SET full_hash='h'")
        conn.commit()
    finally:
        conn.close()
    code, lines, err = run_worker(protocol, "match-people", "--data-dir", data_dir, "--what", "pre", "--cpu")
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    assert result["pre"] == {"files": 1, "files_with_rows": 1} and result["pairs"] is None
    assert [x["id"] for x in lines if x["t"] == "phase"] == ["read", "match", "write"]
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    try:
        assert conn.execute("SELECT person_id, via FROM match_candidates").fetchall() == [(1, "same_content")]
        (status,) = conn.execute("SELECT status FROM worker_runs WHERE command='match-people'").fetchone()
    finally:
        conn.close()
    assert status == "done"
    code, lines, _ = run_worker(protocol, "match-people", "--data-dir", data_dir, "--what", "pre,nope")
    assert code == 4 and [x for x in lines if x["t"] == "error"][0]["kind"] == "config"
