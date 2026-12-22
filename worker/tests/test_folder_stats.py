"""folder-stats (design doc 4.3): a folder tree of made-up files under tmp_path, with made-up face vectors written
straight into the DB and the face feature store (no pictures, no models)."""

import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest
from conftest import run_worker
from pmm_worker import config, db, folder_stats, scan
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import FACE_DIM
from pmm_worker.errors import Cancelled
from pmm_worker.people.cluster import condense_videos
from pmm_worker.people.faces import FaceSet

ROOT = "人物"
RNG = np.random.default_rng(7)
PEOPLE: dict[str, np.ndarray] = {}


def person_vec(name: str) -> np.ndarray:
    """One made-up person: a random direction (random directions in 512 dimensions are nearly orthogonal)."""
    if name not in PEOPLE:
        v = RNG.standard_normal(FACE_DIM)
        PEOPLE[name] = v / np.linalg.norm(v)
    return PEOPLE[name]


def face_of(name: str) -> np.ndarray:
    """A face of `name`: the person's direction with noise of length about 0.5 (two faces about 0.8 alike)."""
    v = person_vec(name) + RNG.standard_normal(FACE_DIM) * 0.5 / np.sqrt(FACE_DIM)
    return (v / np.linalg.norm(v)).astype(np.float32)


class Env:
    def __init__(self, root: Path, data_dir: Path, out):
        self.root, self.data_dir, self.out = root, data_dir, out
        self.settings = config.load({"roots": [{"name": ROOT, "path": str(root), "kind": "person"}]})
        self.conn = db.open_db(data_dir)
        self.conn.row_factory = sqlite3.Row
        self.faces: dict[str, list[tuple[str, float]]] = {}  # rel path -> (person, det_score)

    def file(self, rel: str, *people: str, det_score: float = 0.9) -> None:
        """A made-up photo at `rel` with one face of each of `people`."""
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8 made-up " + rel.encode())
        self.faces[rel.replace("/", "\\")] = [(p, det_score) for p in people]

    def folder(self, rel: str) -> None:
        (self.root / rel).mkdir(parents=True, exist_ok=True)

    def analyse(self) -> None:
        """scan, then mark every file analysed with its made-up faces (a frame row and face rows per file)."""
        scan.scan_roots(self.conn, self.settings, self.out.emit, CancelWatch())
        with FeatureStore(self.conn, self.data_dir / "features" / "face_kprpe", "face_kprpe", FACE_DIM) as store:
            for rel, faces in self.faces.items():
                fid = self.conn.execute("SELECT id FROM files WHERE rel_path=?", (rel,)).fetchone()[0]
                self.conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (fid,))
                frame = self.conn.execute("INSERT INTO frames (file_id, idx) VALUES (?, 0)", (fid,)).lastrowid
                if not faces:
                    continue
                locs = store.append(np.stack([face_of(p) for p, _ in faces]))
                for (_, score), (shard, row) in zip(faces, locs, strict=True):
                    face = self.conn.execute(
                        "INSERT INTO faces (file_id, frame_id, det_score, face_px) VALUES (?, ?, ?, 120)",
                        (fid, frame, score),
                    ).lastrowid
                    self.conn.execute("INSERT INTO face_vecs VALUES (?, 'face_kprpe', ?, ?)", (face, shard, row))
            store.commit()

    def own(self, rel: str, role: str, needs_check: int = 0) -> None:
        """The owner decides a folder's role."""
        self.conn.execute(
            "UPDATE folders SET role=?, role_source='owner', needs_check=? WHERE root=? AND rel_dir=?",
            (role, needs_check, ROOT, rel),
        )

    def run(self, cancel: CancelWatch | None = None) -> folder_stats.FolderStatsReport:
        return folder_stats.folder_stats(
            self.conn, self.settings, self.data_dir, self.out.emit, cancel or CancelWatch()
        )

    def row(self, rel: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM folders WHERE root=? AND rel_dir=?", (ROOT, rel)).fetchone()

    def roles(self) -> dict[str, tuple[str, int]]:
        return {
            r["rel_dir"]: (r["role"], r["needs_check"])
            for r in self.conn.execute("SELECT rel_dir, role, needs_check FROM folders WHERE root=?", (ROOT,))
        }


@pytest.fixture
def env(tmp_path, data_dir, out):
    root = tmp_path / ROOT
    root.mkdir()
    e = Env(root, data_dir, out)
    yield e
    e.conn.close()


def build_tree(env: Env) -> None:
    """Categories two deep, people (one split into subfolders by year), content, two people together, scattered
    faces, a folder without faces, a category with a stray file, and the owner's rows."""
    for i in range(4):
        env.file(f"女優\\A\\a{i}.jpg", "A")
        env.file(f"女優\\B\\b{i}.jpg", "B")
        env.file(f"男優\\国内\\C\\c{i}.jpg", "C")
        env.file(f"男優\\国内\\D\\d{i}.jpg", "D")
        env.file(f"男優\\E\\e{i}.jpg", "E")
        env.file(f"二人組\\y{i}.jpg", "V", "W")  # always together
        env.file(f"決めた\\中\\i{i}.jpg", "I")
        env.file(f"Jさん\\j{i}.jpg", f"J{i}")  # scattered, but the owner says it is a person
    for i in range(2):
        env.file(f"女優\\A\\2023\\a2023_{i}.jpg", "A")
        env.file(f"女優\\A\\a_low{i}.jpg", "Z", det_score=0.2)  # below the floor: not a face at all
    for year in ("2022", "2023"):
        for i in range(3):
            env.file(f"女優\\K\\{year}\\k{year}_{i}.jpg", "K")
    for i, people in enumerate((("F",), ("G",), ("F", "G"), ("F",), ("G",)) * 2):
        env.file(f"共演\\x{i}.jpg", *people)  # F and G in 6 of 10 files each
    for i in range(6):
        env.file(f"寄せ集め\\m{i}.jpg", f"M{i}")
    env.file("名前だけ\\n0.jpg")
    env.file("名前だけ\\n1.jpg")
    env.file("女優\\stray.jpg")
    env.folder("空")
    env.analyse()
    env.own("決めた", "group")
    env.own("Jさん", "person", needs_check=1)


EXPECTED = {
    "": ("category", 0),
    "女優": ("category", 1),  # a file right in it
    "女優\\A": ("person", 0),
    "女優\\A\\2023": ("content", 0),
    "女優\\B": ("person", 0),
    "女優\\K": ("person", 0),  # split by year: the same person below
    "女優\\K\\2022": ("content", 0),
    "女優\\K\\2023": ("content", 0),
    "男優": ("category", 0),
    "男優\\国内": ("category", 0),
    "男優\\国内\\C": ("person", 0),
    "男優\\国内\\D": ("person", 0),
    "男優\\E": ("person", 0),
    "共演": ("person", 0),  # two people: the name stands for the person (a group is the owner's to set, #26)
    "二人組": ("person", 0),  # two people in every file: the same
    "寄せ集め": ("person", 0),  # scattered: the name stands for the person, as in the old pmm
    "名前だけ": ("person", 0),  # no faces: the name stands for the person
    "空": ("person", 0),
    "決めた": ("group", 0),  # the owner's row
    "決めた\\中": ("content", 0),  # below a group: not estimated, though one person is in it
    "Jさん": ("person", 1),  # the owner's row, as the owner left it
}


def test_roles_are_estimated_from_the_tree(env):
    build_tree(env)
    report = env.run()
    assert env.roles() == EXPECTED
    by_role = {r: sum(1 for v in EXPECTED.values() if v[0] == r) for r in folder_stats.ROLES}
    assert report.summary() == {
        "folders": len(EXPECTED),
        "by_role": by_role,
        "needs_check": sum(v[1] for v in EXPECTED.values()),
    }
    # the owner's rows are still the owner's
    assert env.row("決めた")["role_source"] == "owner" and env.row("Jさん")["role_source"] == "owner"


def test_statistics_cover_everything_below(env):
    build_tree(env)
    env.run()
    a = env.row("女優\\A")
    # 4 + 2 low-score files directly, 2 in 2023; the low-score faces do not count
    assert (a["n_direct"], a["n_tree"], a["n_faced_tree"]) == (6, 8, 6)
    assert a["top_share"] == 1.0 and a["second_share"] == 0.0 and a["n_clusters"] == 1
    assert len(json.loads(a["top_face_ids"])) == 1 and a["stats_at"]
    pair = env.row("共演")
    assert pair["top_share"] == 0.6 and pair["second_share"] == 0.6 and pair["n_clusters"] == 2
    assert len(json.loads(pair["top_face_ids"])) == 2
    duo = env.row("二人組")
    assert duo["top_share"] == 1.0 and duo["second_share"] == 1.0
    mixed = env.row("寄せ集め")
    assert mixed["n_clusters"] == 0 and mixed["top_share"] == pytest.approx(1 / 6)
    assert len(json.loads(mixed["top_face_ids"])) == 3  # the top 3 groups only
    none = env.row("名前だけ")
    assert (none["n_tree"], none["n_faced_tree"], none["top_share"], none["top_face_ids"]) == (2, 0, None, "[]")
    root = env.row("")
    assert root["n_direct"] == 0 and root["n_tree"] == sum(1 for _ in env.faces)
    # the cover face is one of the folder's good faces
    a_faces = {
        r[0]
        for r in env.conn.execute(
            "SELECT fc.id FROM faces fc JOIN files f ON f.id=fc.file_id WHERE f.rel_path LIKE '女優\\A\\%'"
            " AND fc.det_score > 0.5"
        )
    }
    assert set(json.loads(a["top_face_ids"])) <= a_faces


def test_a_second_run_keeps_what_the_owner_decided_since(env):
    build_tree(env)
    env.run()
    env.own("女優\\B", "group")
    env.own("共演", "sort")
    env.conn.execute("UPDATE folders SET role='sort', needs_check=1 WHERE rel_dir='男優\\E'")  # a stale estimate
    env.run()
    roles = env.roles()
    assert roles["女優\\B"] == ("group", 0) and roles["共演"] == ("sort", 0)
    assert roles["男優\\E"] == ("person", 0)
    assert {k: v for k, v in roles.items() if k not in ("女優\\B", "共演")} == {
        k: v for k, v in EXPECTED.items() if k not in ("女優\\B", "共演")
    }


def test_a_role_decided_while_it_runs_leads_the_estimate_below(env, monkeypatch):
    build_tree(env)
    env.run()
    assert env.roles()["男優\\国内\\C"] == ("person", 0)
    real, calls = folder_stats._write, []

    def write(conn, nodes):
        if not calls:  # as the app does on `G`: the folder, and what is below it
            env.own("男優\\国内", "group")
            conn.execute("UPDATE folders SET role='content' WHERE rel_dir LIKE '男優\\国内\\%'")
        calls.append(1)
        return real(conn, nodes)

    monkeypatch.setattr(folder_stats, "_write", write)
    env.run()
    roles = env.roles()
    assert roles["男優\\国内"] == ("group", 0)
    assert roles["男優\\国内\\C"] == roles["男優\\国内\\D"] == ("content", 0)
    assert roles["男優"] == ("person", 0)  # only E is left as a person below it
    assert len(calls) == 2


def test_owner_rows_above_lead_the_estimate_below(env):
    for i in range(4):
        env.file(f"P\\p{i}.jpg", "P")
        env.file(f"P\\Q\\q{i}.jpg", "Q")
        env.file(f"S\\T\\t{i}.jpg", "T")
    env.analyse()
    env.own("P", "person")  # the owner: one person's, though Q's subfolder is in it
    env.own("S", "category")
    env.run()
    roles = env.roles()
    assert roles["P"] == ("person", 0) and roles["P\\Q"] == ("content", 0)
    assert roles["S"] == ("category", 0) and roles["S\\T"] == ("person", 0)


def test_another_persons_subfolder_in_a_person_folder(env):
    for i in range(8):
        env.file(f"R\\r{i}.jpg", "R")
        env.file(f"S\\2023\\s{i}.jpg", "S")
    for i in range(3):
        env.file(f"R\\with U\\u{i}.jpg", "U")
        env.file(f"S\\with U\\u{i}.jpg", "U")
    env.analyse()
    env.run()
    roles = env.roles()
    # one person below it, and its own faces mostly R's: R's folder, the subfolder its content
    assert roles["R"] == ("person", 0) and roles["R\\with U"] == ("content", 0)
    # two people below it: a category, but checked, since one person holds most of its faces
    assert roles["S"] == ("category", 1)
    assert roles["S\\2023"] == ("person", 0) and roles["S\\with U"] == ("person", 0)


def link(env: Env) -> dict[str, int]:
    """As the app does after the estimate (sync_persons): each person's folder gets its person."""
    out = {}
    for fid, rel in env.conn.execute("SELECT id, rel_dir FROM folders WHERE role='person'").fetchall():
        pid = env.conn.execute("INSERT INTO persons (name, created_at) VALUES (?, 't')", (rel,)).lastrowid
        env.conn.execute("UPDATE folders SET person_id=?, is_primary=1 WHERE id=?", (pid, fid))
        out[rel] = pid
    return out


@pytest.mark.parametrize("person", [None, "F"])
def test_a_folder_with_its_person_stays_one_and_is_checked(env, person):
    for i in range(4):
        env.file(f"g\\A\\a{i}.jpg", "A")
        env.file(f"g\\A\\trip\\t{i}.jpg", "A")
        env.file(f"g\\B\\b{i}.jpg", "B")
    env.analyse()
    env.run()
    link(env)
    env.run()
    assert env.roles()["g\\A"] == ("person", 0)
    # scenery, or a friend's photos, in a subfolder: it looks like a category of two people now
    env.faces = {}
    for i in range(2):
        env.file(f"g\\A\\more\\m{i}.jpg", *([person] if person else []))
    env.analyse()
    report = env.run()
    roles = env.roles()
    assert roles["g\\A"] == ("person", 1)
    assert roles["g\\A\\trip"] == roles["g\\A\\more"] == ("content", 0)
    assert roles["g"] == ("category", 0) and report.needs_check == 1
    # the owner says so: not asked again
    env.own("g\\A", "person")
    env.run()
    assert env.roles()["g\\A"] == ("person", 0)


def test_the_folder_of_the_last_person_left_stays_a_category(env):
    for i in range(4):
        env.file(f"g\\sub\\A\\a{i}.jpg", "A")
        env.file(f"g\\sub\\B\\b{i}.jpg", "B")
        env.file(f"h\\C\\c{i}.jpg", "C")
        env.file(f"h\\D\\d{i}.jpg", "D")
    env.analyse()
    env.run()
    link(env)
    env.conn.execute("UPDATE folders SET present=0 WHERE rel_dir IN ('g\\sub\\B', 'h\\D')")
    env.conn.execute("UPDATE files SET present=0 WHERE rel_path LIKE 'g\\sub\\B%' OR rel_path LIKE 'h\\D%'")
    env.run()
    roles = env.roles()
    assert roles["g\\sub\\A"] == roles["h\\C"] == ("person", 0)
    assert roles[""] == roles["g"] == roles["g\\sub"] == roles["h"] == ("category", 0)


def test_a_person_whose_faces_split_stays_a_person(env):
    # one person's folder whose faces fall into three groups (photos edited in two ways look like other faces), and
    # two photos of others: the largest group is far from cluster_majority, but no second group holds multi_share
    for i in range(4):
        env.file(f"H\\h{i}.jpg", "H")
    for i in range(3):
        env.file(f"H\\soft{i}.jpg", "H soft")
        env.file(f"H\\bright{i}.jpg", "H bright")
    for i in range(2):
        env.file(f"H\\other{i}.jpg", f"X{i}")
    for i in range(4):
        env.file(f"I\\i{i}.jpg", "I")  # a second person, so the root is a category
    env.analyse()
    env.run()
    h = env.row("H")
    assert h["n_faced_tree"] == 12 and h["top_share"] == pytest.approx(1 / 3) and h["second_share"] == 0.25
    assert env.roles()["H"] == ("person", 0)  # the estimate before took it for a sort folder to check


def test_cancel_writes_nothing(env):
    build_tree(env)
    cancel = CancelWatch()
    cancel.cancel()
    with pytest.raises(Cancelled):
        env.run(cancel)
    assert env.conn.execute("SELECT COUNT(*) FROM folders WHERE stats_at IS NOT NULL").fetchone()[0] == 0
    assert set(env.roles().values()) <= {("unset", 0), ("group", 0), ("person", 1)}


def test_no_person_root_and_folders_gone(env, tmp_path):
    build_tree(env)
    env.conn.execute("UPDATE folders SET present=0 WHERE rel_dir='寄せ集め'")
    report = env.run()
    assert report.folders == len(EXPECTED) - 1
    gone = env.row("寄せ集め")
    assert gone["role"] == "unset" and gone["stats_at"] is None
    # its files go to the nearest folder above that is there
    assert env.row("")["n_direct"] == 6
    other = config.load({"roots": [{"name": "Pre", "path": str(tmp_path / "pre"), "kind": "unsorted"}]})
    empty = folder_stats.folder_stats(env.conn, other, env.data_dir, env.out.emit, CancelWatch())
    assert empty.summary() == {"folders": 0, "by_role": dict.fromkeys(folder_stats.ROLES, 0), "needs_check": 0}


def test_condense_videos_keeps_a_few_faces_per_person_per_video():
    vecs = np.stack([face_of("V1") for _ in range(8)] + [face_of("V2") for _ in range(3)] + [face_of("V1")])
    faces = FaceSet(
        np.arange(12, dtype=np.int64),
        np.array([1] * 11 + [2], np.int64),
        np.linspace(0.1, 0.9, 12).astype(np.float32),
        vecs,
    )
    kept = condense_videos(faces, {1}, 5, 0.45)
    assert kept.face_ids.tolist() == [3, 4, 5, 6, 7, 8, 9, 10, 11]
    assert condense_videos(faces, set(), 5, 0.45).face_ids.tolist() == list(range(12))


def test_folder_stats_command(protocol, tmp_path, data_dir):
    root = tmp_path / "people"
    for name in ("A", "B"):
        for i in range(2):
            (root / name).mkdir(parents=True, exist_ok=True)
            (root / name / f"{i}.jpg").write_bytes(b"made-up")
    (data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = 'P'\npath = '{root.as_posix()}'\nkind = 'person'\n", encoding="utf-8"
    )
    assert run_worker(protocol, "scan", "--data-dir", data_dir)[0] == 0
    code, lines, err = run_worker(protocol, "folder-stats", "--data-dir", data_dir)
    assert code == 0, err
    (result,) = [x for x in lines if x["t"] == "result"]
    # not analysed: no faces, so each folder is a person by its name, and the root a category above two of them
    assert result["folders"] == 3 and result["needs_check"] == 0
    assert result["by_role"]["person"] == 2 and result["by_role"]["category"] == 1
    assert [x["id"] for x in lines if x["t"] == "phase"] == ["faces", "folder_stats"]
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    try:
        (status,) = conn.execute("SELECT status FROM worker_runs WHERE command='folder-stats'").fetchone()
    finally:
        conn.close()
    assert status == "done"
