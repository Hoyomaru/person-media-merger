"""serve (design doc 4.5): made-up face models and vectors, made-up files in tmp_path."""

import base64
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pytest
from conftest import parse_lines, worker_cmd
from make_media import make_image, make_video
from pmm_worker import config, db, probe, scan, serve
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import FACE_DIM
from pmm_worker.fs.fingerprint import full_hash, video_fp

PERSON_ROOT, PRE = "人物", "Pre"
RNG = np.random.default_rng(5)
DIRS: dict[str, np.ndarray] = {}


def direction(name: str) -> np.ndarray:
    if name not in DIRS:
        v = RNG.standard_normal(FACE_DIM)
        DIRS[name] = v / np.linalg.norm(v)
    return DIRS[name]


def face_of(name: str) -> np.ndarray:
    """A face of `name`: about 0.8 alike to another face of the same name, about 0 to anyone else's."""
    v = direction(name) + RNG.standard_normal(FACE_DIM) * 0.5 / np.sqrt(FACE_DIM)
    return (v / np.linalg.norm(v)).astype(np.float32)


@dataclass
class FakeFace:
    name: str
    box: tuple[float, float, float, float]  # share of the frame's width and height
    det_score: float = 0.9


@dataclass
class FakeModels:
    device: str
    model: str
    source: FakeLoader  # the faces it finds in every frame: those of source.faces_in now
    fail: bool = False  # every call fails (a GPU that went bad)
    calls: int = 0

    def faces(self, rgb: np.ndarray) -> list[serve.Found]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("CUDA failure")
        h, w = rgb.shape[:2]
        return [
            serve.Found((f.box[0] * w, f.box[1] * h, f.box[2] * w, f.box[3] * h), f.det_score, 0.0, face_of(f.name))
            for f in self.source.faces_in
        ]


@dataclass
class FakeLoader:
    faces_in: list[FakeFace] = field(default_factory=list)
    gpu_ok: bool = True
    gpu_fails_later: bool = False
    loaded: list[tuple[str, bool]] = field(default_factory=list)

    def __call__(self, models_dir: Path, model: str, gpu: bool) -> FakeModels:
        if gpu and not self.gpu_ok:
            raise RuntimeError("CUDA not available")
        self.loaded.append((model, gpu))
        return FakeModels("gpu" if gpu else "cpu", model, self, fail=gpu and self.gpu_fails_later)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


SETTINGS = {
    "faces": {"min_det_score": 0.6, "min_face_px": 48, "max_abs_yaw": 60.0, "min_blur": 0.0},
    "people": {"cluster_sim": 0.45},
    "analysis": {"frame_interval_s": 5.0, "max_frames_per_video": 10, "models_dir": ""},
}


class Env:
    def __init__(self, tmp: Path, data_dir: Path, out):
        self.tmp, self.data_dir, self.out = tmp, data_dir, out
        self.roots = {PERSON_ROOT: tmp / PERSON_ROOT, PRE: tmp / PRE}
        for p in self.roots.values():
            p.mkdir()
        self.raw = {
            **SETTINGS,
            "roots": [
                {"name": PERSON_ROOT, "path": str(self.roots[PERSON_ROOT]), "kind": "person"},
                {"name": PRE, "path": str(self.roots[PRE]), "kind": "unsorted"},
            ],
        }
        self.settings = config.load(self.raw)
        self.conn = db.open_db(data_dir)
        self.loader = FakeLoader()
        self.clock = Clock()
        self.server = serve.Server(self.conn, self.settings, data_dir, self.loader, clock=self.clock, idle_s=600.0)
        self.persons: dict[str, int] = {}
        self._id = 0

    def file(self, root: str, rel: str) -> Path:
        path = self.roots[root] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8 made-up " + rel.encode())
        return path

    def scan(self) -> None:
        scan.scan_roots(self.conn, self.settings, self.out.emit, CancelWatch())

    def id(self, root: str, rel: str) -> int:
        return self.conn.execute("SELECT id FROM files WHERE root=? AND rel_path=?", (root, rel)).fetchone()[0]

    def analysed(self, root: str, rel: str, *names: str, det_score: float = 0.9) -> list[int]:
        """The file analysed with a face of each name; returns the face ids."""
        fid = self.id(root, rel)
        self.conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (fid,))
        frame = self.conn.execute("INSERT INTO frames (file_id, idx) VALUES (?, 0)", (fid,)).lastrowid
        out = []
        with FeatureStore(self.conn, self.data_dir / "features" / "face_kprpe", "face_kprpe", FACE_DIM) as store:
            for shard, row in store.append(np.stack([face_of(n) for n in names])):
                face = self.conn.execute(
                    "INSERT INTO faces (file_id, frame_id, det_score, face_px) VALUES (?, ?, ?, 120)",
                    (fid, frame, det_score),
                ).lastrowid
                self.conn.execute("INSERT INTO face_vecs VALUES (?, 'face_kprpe', ?, ?)", (face, shard, row))
                out.append(face)
            store.commit()
        return out

    def person(self, rel: str, name: str) -> int:
        pid = self.conn.execute("INSERT INTO persons (name, created_at) VALUES (?, 't')", (name,)).lastrowid
        self.conn.execute(
            "UPDATE folders SET role='person', person_id=?, is_primary=1 WHERE root=? AND rel_dir=?",
            (pid, PERSON_ROOT, rel),
        )
        self.persons[name] = pid
        return pid

    def ask(self, method: str, **params) -> dict:
        self._id += 1
        reply = self.server.handle({"id": self._id, "method": method, "params": params})
        self.out.emit.emit("reply", **reply)  # every reply is checked against the protocol schema
        assert reply["id"] == self._id
        return reply

    def ok(self, method: str, **params) -> dict:
        reply = self.ask(method, **params)
        assert "error" not in reply, reply
        return reply["result"]

    def error(self, method: str, **params) -> str:
        reply = self.ask(method, **params)
        assert "result" not in reply, reply
        return reply["error"]["message"]


@pytest.fixture
def env(tmp_path, data_dir, out):
    e = Env(tmp_path, data_dir, out)
    yield e
    e.conn.close()


def build(env: Env) -> None:
    """Persons A (two files) and B, a Pre file with A's face, and a file of A's not analysed."""
    for rel in ("A\\a0.jpg", "A\\a1.jpg", "B\\b0.jpg", "A\\new.jpg"):
        env.file(PERSON_ROOT, rel)
    env.file(PRE, "p0.jpg")
    env.scan()
    env.analysed(PERSON_ROOT, "A\\a0.jpg", "A")
    env.analysed(PERSON_ROOT, "A\\a1.jpg", "A", "B")
    env.analysed(PERSON_ROOT, "B\\b0.jpg", "B")
    env.analysed(PRE, "p0.jpg", "A")
    env.person("A", "A")
    env.person("B", "B")


def picture(env: Env, name: str = "drop.png", size: tuple[int, int] = (2560, 1440)) -> Path:
    return make_image(env.tmp / name, size)


def test_faces_of_a_picture_biggest_first_then_the_persons_and_files_most_alike(env):
    build(env)
    env.loader.faces_in = [FakeFace("B", (0.1, 0.1, 0.2, 0.25)), FakeFace("A", (0.5, 0.2, 0.8, 0.7))]
    got = env.ok("extract_faces", path=str(picture(env)))
    assert [f["idx"] for f in got["faces"]] == [0, 1]
    # the picture is 2560 wide and was looked at 1280 wide: the boxes are in the picture's own pixels
    assert got["faces"][0]["bbox"] == [1280.0, 288.0, 2048.0, 1008.0]
    assert got["faces"][1]["bbox"] == [256.0, 144.0, 512.0, 360.0]
    assert got["faces"][0]["det_score"] == 0.9
    assert base64.b64decode(got["faces"][0]["crop_jpeg_b64"])[:2] == b"\xff\xd8"
    assert env.loader.loaded == [("face_kprpe", True)]

    found = env.ok("search", handle=got["handle"], face_idx=0, top_k=10, floor=0.5)
    a, b = env.persons["A"], env.persons["B"]
    assert [(p["person_id"], p["n_matched"]) for p in found["persons"]] == [(a, 2)]
    assert 0.5 <= found["persons"][0]["score"] <= 1.0
    a_files = {env.id(PERSON_ROOT, "A\\a0.jpg"), env.id(PERSON_ROOT, "A\\a1.jpg"), env.id(PRE, "p0.jpg")}
    assert {f["file_id"] for f in found["files"]} == a_files
    scores = [f["score"] for f in found["files"]]
    assert scores == sorted(scores, reverse=True)

    # B's face is in b0.jpg, and in a1.jpg of A's folder: that one counts for A
    found = env.ok("search", handle=got["handle"], face_idx=1, top_k=10, floor=0.5)
    assert {(p["person_id"], p["n_matched"]) for p in found["persons"]} == {(a, 1), (b, 1)}
    best = found["persons"][0]["score"]
    assert env.ok("search", handle=got["handle"], face_idx=1, top_k=1, floor=0.5)["persons"] == found["persons"][:1]
    assert found["persons"][1]["score"] <= best
    found = env.ok("search", handle=got["handle"], face_idx=1, top_k=1, floor=0.5)
    assert len(found["files"]) == 1
    # each face id is one of the person's
    face_files = dict(env.conn.execute("SELECT id, file_id FROM faces"))
    assert face_files[found["files"][0]["face_id"]] == found["files"][0]["file_id"]


def test_faces_below_the_floor_are_searched_only_when_none_passes(env):
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6)), FakeFace("B", (0.6, 0.1, 0.9, 0.6), det_score=0.3)]
    got = env.ok("extract_faces", path=str(picture(env)))
    assert [f["det_score"] for f in got["faces"]] == [0.9]
    env.loader.faces_in = [FakeFace("B", (0.6, 0.1, 0.9, 0.6), det_score=0.3)]
    got = env.ok("extract_faces", path=str(picture(env, "low.png")))
    assert [f["det_score"] for f in got["faces"]] == [0.3]
    env.loader.faces_in = []
    assert env.ok("extract_faces", path=str(picture(env, "none.png")))["faces"] == []


def test_a_video_gives_one_face_per_person_seen_in_it(env):
    build(env)
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.9)), FakeFace("B", (0.6, 0.3, 0.8, 0.6))]
    clip = make_video(env.tmp / "drop.mp4", 15.0)  # frames at 2.5, 7.5 and 12.5 s
    got = env.ok("extract_faces", path=str(clip))
    assert len(got["faces"]) == 2  # two persons in every frame
    models = env.server._models
    assert models is not None and models.calls >= 2
    found = env.ok("search", handle=got["handle"], face_idx=0, top_k=5, floor=0.5)
    assert [p["person_id"] for p in found["persons"]] == [env.persons["A"]]


def test_the_cpu_when_the_gpu_cannot_be_used(env):
    env.loader.gpu_ok = False
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    assert env.ok("status")["model"] == "unloaded"
    env.ok("extract_faces", path=str(picture(env)))
    assert env.loader.loaded == [("face_kprpe", False)]
    assert env.ok("status")["model"] == "cpu"


def test_a_gpu_failing_while_finding_faces_goes_on_on_the_cpu(env):
    env.loader.gpu_fails_later = True
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    got = env.ok("extract_faces", path=str(picture(env)))
    assert len(got["faces"]) == 1
    assert env.loader.loaded == [("face_kprpe", True), ("face_kprpe", False)]
    env.ok("extract_faces", path=str(picture(env)))  # not the GPU again
    assert env.loader.loaded == [("face_kprpe", True), ("face_kprpe", False)]
    assert env.ok("status")["model"] == "cpu"


def test_the_models_go_after_600_s_without_a_request(env):
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    env.ok("extract_faces", path=str(picture(env)))
    env.clock.now += 599.0
    env.server.tick()
    assert env.server._models is not None
    env.clock.now += 1.0
    env.server.tick()
    assert env.ok("status")["model"] == "unloaded"
    env.ok("extract_faces", path=str(picture(env)))
    assert env.loader.loaded == [("face_kprpe", True), ("face_kprpe", True)]


def test_the_index_goes_with_the_models_and_is_made_again(env):
    build(env)
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    handle = env.ok("extract_faces", path=str(picture(env)))["handle"]
    found = env.ok("search", handle=handle, face_idx=0, top_k=10, floor=0.5)
    env.clock.now += 600.0
    env.server.tick()
    assert env.ok("status") == {"model": "unloaded", "index_rows": 0, "index_data_version": None}
    # the faces given before are still there to search with, and the answer is the same
    assert env.ok("search", handle=handle, face_idx=0, top_k=10, floor=0.5) == found
    # an index made without the models goes as well
    assert env.server._models is None and env.ok("status")["index_rows"] == 5
    env.clock.now += 600.0
    env.server.tick()
    assert env.ok("status")["index_rows"] == 0


def test_the_index_is_made_again_when_the_data_version_moves(env):
    build(env)
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    handle = env.ok("extract_faces", path=str(picture(env)))["handle"]
    assert env.ok("status")["index_rows"] == 0
    found = env.ok("search", handle=handle, face_idx=0, top_k=10, floor=0.5)
    assert env.ok("status") == {"model": "gpu", "index_rows": 5, "index_data_version": 0}
    assert len(found["files"]) == 3

    # the owner merged A into B: A's files are B's now, and data_version moves
    a1 = env.id(PERSON_ROOT, "A\\a1.jpg")
    env.conn.execute("UPDATE persons SET merged_into=? WHERE id=?", (env.persons["B"], env.persons["A"]))
    env.conn.execute("UPDATE meta SET value='1' WHERE key='data_version'")
    found = env.ok("search", handle=handle, face_idx=0, top_k=10, floor=0.5)
    assert env.ok("status")["index_data_version"] == 1
    assert [p["person_id"] for p in found["persons"]] == [env.persons["B"]]

    # analysis adds a file's faces without moving data_version: made again all the same
    env.analysed(PERSON_ROOT, "A\\new.jpg", "A")
    found = env.ok("search", handle=handle, face_idx=0, top_k=10, floor=0.5)
    assert env.ok("status")["index_rows"] == 6
    assert env.id(PERSON_ROOT, "A\\new.jpg") in {f["file_id"] for f in found["files"]}
    assert a1 in {f["file_id"] for f in found["files"]}


def test_same_content(env):
    pic = env.file(PRE, "same.jpg")
    other = env.file(PRE, "other.jpg")
    clip = make_video(env.roots[PRE] / "v.mp4", 2.0)
    env.scan()
    s = env.settings
    env.conn.execute("UPDATE files SET fp=? WHERE id=?", (full_hash(str(pic)), env.id(PRE, "same.jpg")))
    env.conn.execute(
        "UPDATE files SET fp=? WHERE id=?",
        (video_fp(str(clip), clip.stat().st_size, s.video_fp_points, s.video_fp_chunk_bytes), env.id(PRE, "v.mp4")),
    )
    drop = env.tmp / "drop.jpg"
    drop.write_bytes(pic.read_bytes())
    assert env.ok("same_content", path=str(drop)) == {"file_ids": [env.id(PRE, "same.jpg")]}
    drop_clip = env.tmp / "drop.mp4"
    drop_clip.write_bytes(clip.read_bytes())
    assert env.ok("same_content", path=str(drop_clip)) == {"file_ids": [env.id(PRE, "v.mp4")]}
    unknown = env.tmp / "unknown.jpg"
    unknown.write_bytes(b"\xff\xd8 nobody's")
    assert env.ok("same_content", path=str(unknown)) == {"file_ids": []}
    assert other.exists()


def test_a_request_that_cannot_be_answered_gets_an_error_and_the_next_is_answered(env):
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    reply = env.server.handle({"method": "status"})
    assert reply == {"id": None, "error": {"message": "要求に番号（id）がありません"}}
    env.out.emit.emit("reply", **reply)
    assert "知らない要求です" in env.error("find")
    assert env.error("extract_faces") == "path にファイルの場所を書いてください"
    note = env.tmp / "note.txt"
    note.write_text("x", encoding="utf-8")
    assert env.error("extract_faces", path=str(note)) == "画像か動画のファイルではありません"
    assert env.error("extract_faces", path=str(env.tmp / "gone.jpg")) == "ファイルが見つかりません"
    broken = env.tmp / "broken.jpg"
    broken.write_bytes(b"not a picture")
    assert "ファイルを読めません" in env.error("extract_faces", path=str(broken))
    handle = env.ok("extract_faces", path=str(picture(env)))["handle"]
    assert "もう覚えていません" in env.error("search", handle=handle + 1, face_idx=0, top_k=5, floor=0.5)
    assert env.error("search", handle=handle, face_idx=1, top_k=5, floor=0.5) == "その番号の顔はありません"
    assert "top_k" in env.error("search", handle=handle, face_idx=0, top_k=0, floor=0.5)
    assert "floor" in env.error("search", handle=handle, face_idx=0, top_k=5, floor=2)
    assert env.ok("status")["model"] == "gpu"


@pytest.mark.parametrize(
    "fields",
    [{"id": 1}, {"id": 1, "result": {}, "error": {"message": "x"}}, {"id": 1, "error": {}}, {"result": {}}],
)
def test_a_reply_has_its_id_and_one_of_result_or_error(protocol, fields):
    line = {"v": 1, "t": "reply", "ts": "2026-12-22T10:00:00.000", **fields}
    assert list(protocol.iter_errors(line))


def test_only_the_last_handles_are_kept(env):
    env.loader.faces_in = [FakeFace("A", (0.1, 0.1, 0.5, 0.6))]
    path = str(picture(env))
    handles = [env.ok("extract_faces", path=path)["handle"] for _ in range(serve.HANDLES_KEPT + 1)]
    assert "もう覚えていません" in env.error("search", handle=handles[0], face_idx=0, top_k=5, floor=0.5)
    env.ok("search", handle=handles[1], face_idx=0, top_k=5, floor=0.5)


@pytest.fixture
def models_dir() -> Path:
    models = os.environ.get("PMM_MODELS_DIR")
    if not models:
        pytest.skip("PMM_MODELS_DIR (a copy of the models folder) is not set")
    if missing := probe.missing_models(Path(models)):
        pytest.skip(f"PMM_MODELS_DIR lacks {sorted(missing)}")
    return Path(models)


@pytest.mark.gpu
def test_the_real_face_models_on_the_gpu_and_on_the_cpu(models_dir):
    import cv2
    from insightface.data import get_image

    rgb = cv2.cvtColor(get_image("t1"), cv2.COLOR_BGR2RGB)
    found = {}
    for gpu in (True, False):
        m = serve.load_models(models_dir, "face_kprpe", gpu)
        assert (m.device, m.model) == ("gpu" if gpu else "cpu", "face_kprpe")
        found[gpu] = sorted(m.faces(rgb), key=lambda f: f.bbox)
    assert len(found[True]) >= 4 and len(found[True]) == len(found[False])
    for g, c in zip(found[True], found[False], strict=True):
        assert g.vec.shape == (512,) and float(g.vec @ c.vec) > 0.99


def _serve(data_dir: Path, requests: list[bytes], tmp: Path) -> subprocess.CompletedProcess:
    cfg = tmp / "pmm.toml"
    cfg.write_text(
        f'[[roots]]\nname = "Pre"\npath = {json.dumps(str(tmp / "Pre"))}\nkind = "unsorted"\n', encoding="utf-8"
    )
    return subprocess.run(
        worker_cmd("serve", "--data-dir", data_dir, "--config", cfg),
        input=b"".join(requests),
        capture_output=True,
        timeout=60,
    )


def test_serve_answers_on_stdin_until_shutdown(protocol, data_dir, tmp_path):
    drop = tmp_path / "drop.jpg"
    drop.write_bytes(b"\xff\xd8 nobody's")
    p = _serve(
        data_dir,
        [
            b'{"id":1,"method":"status","params":{}}\n',
            b"not json\n",
            b'{"id":2,"method":"same_content","params":{"path":' + json.dumps(str(drop)).encode() + b"}}\n",
            b'{"id":3,"method":"shutdown"}\n',
            b'{"id":4,"method":"status"}\n',  # after shutdown: not answered
        ],
        tmp_path,
    )
    lines = parse_lines(p.stdout, protocol)
    assert p.returncode == 0, p.stderr.decode("utf-8")
    assert [x["t"] for x in lines] == ["hello", "reply", "reply", "reply", "reply", "result", "bye"]
    assert lines[0]["cmd"] == "serve" and lines[0]["ready"] is True and lines[0]["run_id"] is None
    assert lines[1] == {
        **lines[1],
        "id": 1,
        "result": {"model": "unloaded", "index_rows": 0, "index_data_version": None},
    }
    assert lines[2]["id"] is None and "error" in lines[2]
    assert lines[3]["id"] == 2 and lines[3]["result"] == {"file_ids": []}
    assert lines[4]["id"] == 3 and lines[4]["result"] == {}
    assert lines[5]["requests"] == 4 and lines[5]["ended_by"] == "shutdown"
    assert lines[6]["status"] == "done"
    conn = db.connect(data_dir / db.DB_NAME)
    assert conn.execute("SELECT COUNT(*) FROM worker_runs").fetchone()[0] == 0  # it writes nothing
    conn.close()


def test_serve_ends_with_its_stdin(protocol, data_dir, tmp_path):
    p = _serve(data_dir, [b'{"id":1,"method":"status"}\n'], tmp_path)
    lines = parse_lines(p.stdout, protocol)
    assert p.returncode == 0, p.stderr.decode("utf-8")
    assert [x["t"] for x in lines] == ["hello", "reply", "result", "bye"]
    assert lines[2]["ended_by"] == "eof"
