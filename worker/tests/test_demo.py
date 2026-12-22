"""`demo --to <empty folder>` (M1 plan 1.17): made-up data only, never into a folder that has anything in it, and a
scan of what it made changes nothing."""

import os
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from conftest import run_worker
from pmm_worker import config, db, demo, demo_faces, serve


@pytest.fixture(scope="module")
def made(protocol, tmp_path_factory) -> tuple[Path, list[dict[str, Any]]]:
    to = tmp_path_factory.mktemp("demo")
    code, lines, err = run_worker(protocol, "demo", "--to", to)
    assert code == 0, err
    return to, lines


def connect(to: Path) -> sqlite3.Connection:
    return sqlite3.connect(to / "data" / db.DB_NAME)


def test_demo_runs_from_hello_to_bye(made):
    to, lines = made
    assert lines[0]["t"] == "hello" and lines[0]["cmd"] == "demo" and lines[0]["run_id"] is None
    assert lines[-1] == {**lines[-1], "t": "bye", "status": "done"}
    result = lines[-2]
    assert result["t"] == "result"
    assert result["data_dir"] == str((to / "data").resolve())
    assert result["persons"] == len(demo.PERSONS)
    assert result["roots"].keys() == {name for name, _k in demo.ROOTS}
    conn = connect(to)
    try:
        # the demo's own run, and the match-people run that made the candidates
        assert conn.execute("SELECT id, command, status FROM worker_runs ORDER BY id").fetchall() == [
            (result["run_id"], "demo", "done"),
            (result["run_id"] + 1, "match-people", "done"),
        ]
        assert {p.name for p in to.iterdir()} == {"data", "nas"}
    finally:
        conn.close()


def test_scanning_the_demo_again_changes_nothing(protocol, made):
    """The plan's check: the folders and `present` agree with the demo folder after a scan."""
    to, _ = made
    code, lines, err = run_worker(protocol, "scan", "--data-dir", to / "data")
    assert code == 0, err
    result = lines[-2]
    files_on_disk = [Path(d, f) for d, _dirs, files in os.walk(to / "nas") for f in files]
    assert result == {
        **result,
        "new": 0,
        "changed": 0,
        "missing": 0,
        "moved": 0,
        "renamed": 0,
        "errors": 0,
        "unchanged": len(files_on_disk),
        "folders": {"new": 0, "gone": 0},
    }
    person_root = to / "nas" / demo.PERSON_ROOT
    dirs_on_disk = {""} | {
        str(Path(d, x).relative_to(person_root)) for d, dirs, _files in os.walk(person_root) for x in dirs
    }
    conn = connect(to)
    try:
        assert {r for (r,) in conn.execute("SELECT rel_dir FROM folders WHERE present = 1")} == dirs_on_disk
        assert conn.execute("SELECT COUNT(*) FROM folders WHERE present = 0").fetchone() == (0,)
        rows = conn.execute("SELECT root, rel_path FROM files WHERE present = 1").fetchall()
        assert sorted(to / "nas" / r / p for r, p in rows) == sorted(files_on_disk)
        assert conn.execute("SELECT COUNT(*) FROM files WHERE present = 0").fetchone() == (0,)
    finally:
        conn.close()


def test_the_settings_point_at_the_demo_roots(made):
    to, _ = made
    raw = tomllib.loads((to / "data" / "pmm.toml").read_text(encoding="utf-8"))
    assert set(raw) == {"data_dir", "analysis", "roots"}  # keys pmm-core's settings type knows
    assert raw["data_dir"] == str((to / "data").resolve())
    settings = config.load(raw)
    assert [(r.name, r.kind) for r in settings.roots] == list(demo.ROOTS)
    for r in settings.roots:
        assert Path(r.path) == (to / "nas" / r.name).resolve()


def test_the_database_holds_together(made):
    to, _ = made
    conn = connect(to)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        # folder-stats took each made-up person's folder for a person, and the sync gave each its person
        rows = conn.execute(
            "SELECT p.name, f.rel_dir, f.role FROM persons p JOIN folders f ON f.person_id = p.id AND f.is_primary = 1"
        ).fetchall()
        assert sorted(rows) == sorted((name, folder, "person") for name, folder, _c in demo.PERSONS)
        # the roles as estimated (and the owner's two rows); the categories are two levels deep
        roles = {
            r: (role, src, check)
            for r, role, src, check in conn.execute("SELECT rel_dir, role, role_source, needs_check FROM folders")
        }
        assert {r for r, v in roles.items() if v[0] == "category"} == set(demo.CATEGORIES)
        assert {r for r, v in roles.items() if v[0] == "content"} == set(demo.CONTENT)
        assert {r for r, v in roles.items() if v[1] == "owner"} == {r for r, _ in demo.OWNER_ROLES}
        # nothing is left to check, and the owner's group and sort folders are as set
        assert {r for r, v in roles.items() if v[2]} == set()
        assert roles[demo.GROUP][0] == "group" and roles[demo.MIXED][0] == roles[demo.SORT][0] == "sort"
        # every face has its feature vector, in the place of the model the database names
        assert conn.execute("SELECT value FROM meta WHERE key = 'face_model'").fetchone() == ("face_kprpe",)
        assert conn.execute(
            "SELECT COUNT(*) FROM faces WHERE id NOT IN (SELECT face_id FROM face_vecs WHERE kind = 'face_kprpe')"
        ).fetchone() == (0,)
        # the sidecar was taken for one by scan
        (parent,) = conn.execute("SELECT parent_id FROM files WHERE kind = 'sidecar'").fetchone()
        assert conn.execute("SELECT rel_path FROM files WHERE id = ?", (parent,)).fetchone()[0].endswith("IMG_1001.jpg")
        # every face lies inside its picture, and every person's cover face is in their own folder
        for x1, y1, x2, y2, w, h in conn.execute(
            "SELECT x1, y1, x2, y2, width, height FROM faces JOIN files ON files.id = faces.file_id"
        ):
            assert 0 <= x1 < x2 <= w and 0 <= y1 < y2 <= h
        for name, rel in conn.execute(
            "SELECT p.name, f.rel_path FROM persons p JOIN faces c ON c.id = p.cover_face_id"
            " JOIN files f ON f.id = c.file_id"
        ):
            assert f"\\{name}\\" in rel
        assert conn.execute("SELECT COUNT(*) FROM files WHERE kind IN ('image', 'video')").fetchone() == (
            conn.execute("SELECT COUNT(*) FROM files WHERE analysis_state = 'done'").fetchone()
        )
    finally:
        conn.close()


def test_candidates_are_for_files_to_sort_only(made):
    to, lines = made
    conn = connect(to)
    try:
        rows = conn.execute(
            "SELECT f.root, f.rel_path, m.rank, m.person_id, m.score, m.via, m.run_id, f.full_hash"
            " FROM match_candidates m JOIN files f ON f.id = m.file_id ORDER BY f.id, m.rank"
        ).fetchall()
        assert len(rows) == lines[-2]["candidates"]
        by_file: dict[str, list[int]] = {}
        for root, rel, rank, _person, score, _via, run_id, _h in rows:
            # the group folder is no file to sort
            assert root == demo.PRE_ROOT or rel.startswith((demo.SORT + "\\", demo.MIXED + "\\"))
            assert run_id == lines[-2]["run_id"] + 1  # the match-people run
            by_file.setdefault(rel, []).append(rank)
            if rank == 1:
                assert score >= 0.6  # [lookup] mid: each file with a face is near its own person
        assert all(ranks == list(range(1, len(ranks) + 1)) and len(ranks) <= 3 for ranks in by_file.values())
        # the Pre folder for the watch window has three persons as candidates at mid or above (M1 plan 5, step 3)
        three = {p for root, rel, _r, p, s, *_ in rows if rel.startswith(demo.PRE_THREE + "\\") and s >= 0.6}
        assert len(three) == 3
        # second persons at the mid level, as the made-up looks say
        assert len([1 for _root, _rel, r, _p, s, *_ in rows if r == 2 and 0.6 <= s < 0.7]) >= 5
        # the same-content candidate is the person whose folder has the same bytes
        same = [(p, h) for _root, _rel, _r, p, s, via, _run, h in rows if via == "same_content"]
        assert len(same) == 1
        person, full_hash = same[0]
        (folder,) = conn.execute(
            "SELECT rel_dir FROM folders WHERE person_id = ? AND is_primary = 1", (person,)
        ).fetchone()
        assert conn.execute(
            "SELECT COUNT(*) FROM files WHERE root = ? AND full_hash = ? AND rel_path LIKE ?",
            (demo.PERSON_ROOT, full_hash, folder + "\\%"),
        ).fetchone() == (1,)
        # a Pre file without a face has none
        assert conn.execute(
            "SELECT COUNT(*) FROM files f WHERE f.root = ? AND f.kind = 'image'"
            " AND NOT EXISTS (SELECT 1 FROM match_candidates m WHERE m.file_id = f.id)",
            (demo.PRE_ROOT,),
        ).fetchone() == (1,)
    finally:
        conn.close()


def test_pairs_and_outliers_are_as_the_made_up_faces_say(made):
    """M3 3.12: something to decide on 統合候補 (one of each level) and 混入候補 (one of each reason, and one to keep)."""
    to, lines = made
    conn = connect(to)
    try:
        pairs = conn.execute(
            "SELECT a.name, b.name, p.score FROM person_pairs p JOIN persons a ON a.id = p.a_person"
            " JOIN persons b ON b.id = p.b_person ORDER BY p.score DESC"
        ).fetchall()
        assert [{a, b} for a, b, _s in pairs] == [{"小林まい", "小林舞"}, {"高橋りな", "高橋りお"}]
        people = config.load(tomllib.loads((to / "data" / "pmm.toml").read_text(encoding="utf-8"))).people
        assert pairs[0][2] >= people.propose_threshold > pairs[1][2] >= people.review_threshold
        outliers = conn.execute(
            "SELECT p.name, f.rel_path, o.reason, b.name FROM member_outliers o JOIN files f ON f.id = o.file_id"
            " JOIN persons p ON p.id = o.person_id LEFT JOIN persons b ON b.id = o.best_other_person"
        ).fetchall()
        assert sorted((name, rel.rpartition("\\")[2], reason, other) for name, rel, reason, other in outliers) == [
            ("佐藤美咲", "IMG_2901.jpg", "other_person", "高橋りお"),
            ("山田花子", "IMG_1901.jpg", "minority", None),
            ("鈴木あや", "IMG_4901.jpg", "other_person", "高橋りお"),
        ]
        assert (lines[-2]["pairs"], lines[-2]["outliers"]) == (len(pairs), len(outliers))
        # every person has representative faces
        assert conn.execute("SELECT COUNT(DISTINCT person_id) FROM person_reps").fetchone() == (len(demo.PERSONS),)
    finally:
        conn.close()


def test_the_frame_grabs_are_stored_as_framegrab_stores_them(made):
    """M4 4.8: something to decide on 切り抜き, one of them larger than the frame."""
    to, lines = made
    conn = connect(to)
    try:
        rows = conn.execute(
            "SELECT i.root, i.rel_path, v.rel_path, m.pts, m.scale, m.not_grab, m.frame_thumb, m.status, c.matched"
            " FROM framegrab_matches m JOIN files i ON i.id = m.image_id JOIN files v ON v.id = m.video_id"
            " JOIN framegrab_checked c ON c.image_id = m.image_id ORDER BY m.id"
        ).fetchall()
        assert [r[:6] for r in rows] == [
            (demo.GENRE_ROOT, "風景\\海_0002 のコマ.jpg", demo.GRAB_VIDEO, 3.0, 1.0, 0),
            (demo.GENRE_ROOT, "風景\\海_0003.jpg", demo.GRAB_VIDEO, 6.0, 2.0, 1),
        ]
        assert all(status == "open" and matched == 1 for *_r, status, matched in rows)
        for *_r, thumb, _s, _m in rows:
            assert (to / "data" / thumb).is_file()
        assert lines[-2]["frame_grabs"] == len(rows)
        # the image is that frame of the video, as the video has it
        (w, h) = conn.execute("SELECT width, height FROM files WHERE rel_path = '風景\\海_0003.jpg'").fetchone()
        assert (w, h) == (2 * demo.VIDEO_SIZE[0], 2 * demo.VIDEO_SIZE[1])
    finally:
        conn.close()


def test_thumbnails_are_in_the_old_layout(made):
    to, _ = made
    conn = connect(to)
    try:
        for file_id, kind, w, h in conn.execute(
            "SELECT id, kind, width, height FROM files WHERE kind IN ('image', 'video')"
        ):
            path = to / "data" / "thumbs" / str(file_id // 1000) / f"{file_id}.jpg"
            img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
            th, tw = img.shape[:2]
            if kind == "image":
                assert max(th, tw) == 256 and abs(tw / th - w / h) < 0.02
            else:
                assert (tw, th) == (3 * 160, 3 * round(160 * h / w))
                assert conn.execute("SELECT COUNT(*) FROM frames WHERE file_id = ?", (file_id,)).fetchone() == (9,)
    finally:
        conn.close()


def test_the_search_finds_the_drawn_faces_of_every_file(made):
    """M4 4.12: serve on the demo finds each file's faces, and says whose they are."""
    to, _ = made
    data = to / "data"
    settings = config.load(tomllib.loads((data / "pmm.toml").read_text(encoding="utf-8")))
    conn = db.open_db(data)
    try:
        assert demo_faces.is_demo(conn)
        server = serve.Server(conn, settings, data, demo_faces.load_models)

        def ask(method: str, **params: Any) -> dict[str, Any]:
            return server.handle({"id": 1, "method": method, "params": params})["result"]

        names = dict(conn.execute("SELECT id, name FROM persons"))
        for it in demo._items():
            if it.kind == "other":
                continue
            found = ask("extract_faces", path=str(to / "nas" / it.root / it.rel))
            assert len(found["faces"]) == len(it.faces), it.rel
            who = []
            for f in found["faces"]:
                got = ask("search", handle=found["handle"], face_idx=f["idx"], top_k=5, floor=0.7)
                who.append({names[p["person_id"]] for p in got["persons"]})
            # a face in another person's folder (the outliers) is like that person's files too, so not alone
            for p in it.faces:
                if p == demo.STRANGER:
                    assert set() in who, it.rel
                else:
                    assert any(demo.PERSONS[p][0] in w for w in who), it.rel
        # a plain area of the faces' colour is none
        assert demo_faces.DemoModels("face_kprpe").faces(np.full((300, 300, 3), demo_faces.SKIN, np.uint8)) == []
    finally:
        conn.close()


def test_only_a_demo_gets_the_drawn_faces(data_dir):
    conn = db.open_db(data_dir)
    try:
        assert not demo_faces.is_demo(conn)
    finally:
        conn.close()


def test_running_the_steps_again_gives_the_same(protocol, tmp_path):
    """The M2 plan's check (2.7): folder-stats and match-people over the demo give what the demo made."""
    code, lines, err = run_worker(protocol, "demo", "--to", tmp_path)
    assert code == 0, err

    def state():
        conn = connect(tmp_path)
        try:
            return (
                conn.execute("SELECT rel_dir, role, needs_check, person_id FROM folders ORDER BY id").fetchall(),
                conn.execute(
                    "SELECT file_id, rank, person_id, round(score, 5), via FROM match_candidates ORDER BY 1, 2"
                ).fetchall(),
                conn.execute("SELECT a_person, b_person, round(score, 5) FROM person_pairs ORDER BY 1, 2").fetchall(),
                conn.execute("SELECT file_id, person_id, reason FROM member_outliers ORDER BY 1").fetchall(),
            )
        finally:
            conn.close()

    before = state()
    data = tmp_path / "data"
    assert run_worker(protocol, "folder-stats", "--data-dir", data)[0] == 0
    code, lines, err = run_worker(protocol, "match-people", "--data-dir", data, "--cpu")
    assert code == 0, err
    assert state() == before


def test_a_folder_with_anything_in_it_is_refused(protocol, tmp_path):
    (tmp_path / "pmm.sqlite").write_bytes(b"not to be touched")
    code, lines, _ = run_worker(protocol, "demo", "--to", tmp_path)
    assert code == 4
    assert lines[-2]["t"] == "error" and lines[-2]["kind"] == "config"
    assert [p.name for p in tmp_path.iterdir()] == ["pmm.sqlite"]
    assert (tmp_path / "pmm.sqlite").read_bytes() == b"not to be touched"


def test_a_missing_folder_is_refused(protocol, tmp_path):
    code, lines, _ = run_worker(protocol, "demo", "--to", tmp_path / "nothing")
    assert code == 4 and lines[-1]["status"] == "failed"
    assert not (tmp_path / "nothing").exists()
