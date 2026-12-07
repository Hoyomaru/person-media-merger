"""Stage 1c-3 search (spec 3.2): the face model kept inside the web server, and the table of people to compare with.
A fake model returns fixed faces; the stored faces are the made-up vectors of the 1b fixtures."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from PIL import Image

from pmm.analysis.features import phash64
from pmm.analysis.models import RawFace
from pmm.analysis.store import FeatureStore
from pmm.db import open_db
from pmm.fs.fingerprint import full_hash
from pmm.search.engine import SearchEngine, SearchError
from pmm.search.index import SearchIndex
from pmm.structure.persons import assign_keys
from pmm.structure.tree import create
from tests.fixtures.make_media import make_image
from tests.people_fixtures import DIM, person_vec
from tests.structure_fixtures import NOW, StructureEnv
from tests.test_single_people import make_single


class FakeModel:
    def __init__(self, faces):
        self.faces = faces
        self.calls = 0

    def detect(self, rgb):
        self.calls += 1
        return list(self.faces(rgb) if callable(self.faces) else self.faces)


def face(seed, box=(100.0, 100.0, 300.0, 300.0), det=0.9):
    return RawFace(bbox=box, det_score=det, embedding=person_vec(seed, noise=0.3), pose=(0.0, 0.0, 0.0))


class Loader:
    def __init__(self, model, gpu_ok=True, cpu_ok=True):
        self.model, self.gpu_ok, self.cpu_ok, self.calls = model, gpu_ok, cpu_ok, []

    def __call__(self, models_dir, gpu=True):
        self.calls.append(gpu)
        if (gpu and not self.gpu_ok) or (not gpu and not self.cpu_ok):
            raise RuntimeError("CUDA not available" if gpu else "no model files")
        return self.model


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def world(tmp_path):
    """A: fixed person P00001 (seed 1, in a category); B: a candidate without a number (seed 2);
    S: a one-file person (seed 7)."""
    env = StructureEnv(tmp_path)
    s, spid = make_single(env)  # also makes the person folder A of seed 1
    env.folder("person", "B", [2] * 4)
    env.build()
    cat = create(env.conn, "分類", None)
    (apid,) = assign_keys(env.conn, [("person", "A")], cat, NOW)
    env.face_store.close()  # the web server only reads the store; nobody holds the writer lock
    env.ids = {"A": apid, "S": spid, "s_file": s}
    yield env


def engine(env, model, clock=None, **kw):
    loader = kw.pop("loader", None) or Loader(model)
    settings = replace(env.settings, search=replace(env.settings.search, **kw)) if kw else env.settings
    e = SearchEngine(settings, lambda: open_db(settings.data_dir / "pmm.sqlite"), model_loader=loader,
                     clock=clock or Clock())
    return e, loader


def query_image(tmp_path, seed=5):
    p = tmp_path / "q.jpg"
    make_image(p, (640, 480), seed=seed)
    return p


def test_candidates_ranked_and_floor(world, tmp_path):
    e, _ = engine(world, FakeModel([face(1)]))
    out = e.search(query_image(tmp_path), "image")
    cands = out["candidates"][0]
    assert cands[0].kind == "person" and cands[0].person_id == world.ids["A"]
    assert [c.score for c in cands] == sorted((c.score for c in cands), reverse=True)
    assert all(c.score >= world.settings.people.review_threshold for c in cands)
    assert {c.kind for c in cands} == {"person"}  # seeds 2 and 7 are other people: below the floor


def test_person_candidate_and_unfixed_and_single(world, tmp_path):
    e, _ = engine(world, FakeModel([face(2, (0, 0, 200, 200)), face(7, (300, 100, 450, 250))]))
    out = e.search(query_image(tmp_path), "image")
    assert len(out["faces"]) == 2 and {f["group"] for f in out["faces"]} == {0, 1}
    kinds = {g: out["candidates"][g][0].kind for g in (0, 1)}
    assert kinds == {0: "candidate", 1: "single"}  # the bigger face comes first
    single = out["candidates"][1][0]
    assert single.person_id == world.ids["S"] and single.key == ("person", "S")
    cand = out["candidates"][0][0]
    assert cand.person_id is None and cand.key == ("person", "B") and cand.faces


def test_same_file_by_hash(world, tmp_path):
    q = query_image(tmp_path)
    fid = world.conn.execute("SELECT id FROM files WHERE rel_path LIKE 'A%' ORDER BY id").fetchone()[0]
    world.conn.execute("UPDATE files SET full_hash=? WHERE id=?", (full_hash(str(q)), fid))
    world.conn.commit()
    e, _ = engine(world, FakeModel([face(1)]))
    same = e.search(q, "image")["same"]
    assert [(s["file_id"], s["how"]) for s in same] == [(fid, "same")]


def test_visual_same_by_phash(world, tmp_path):
    q = query_image(tmp_path)
    ph = phash64(np.asarray(Image.open(q).convert("RGB")))
    fid = world.conn.execute("SELECT id FROM files WHERE rel_path LIKE 'B%' ORDER BY id").fetchone()[0]
    world.conn.execute("UPDATE frames SET phash=? WHERE file_id=? AND idx=0", (ph ^ 0b111, fid))  # 3 bits apart
    world.conn.commit()
    e, _ = engine(world, FakeModel([face(1)]))
    same = e.search(q, "image")["same"]
    assert (fid, "visual") in [(s["file_id"], s["how"]) for s in same]


def test_no_face(world, tmp_path):
    e, _ = engine(world, FakeModel([]))
    out = e.search(query_image(tmp_path), "image")
    assert out["faces"] == [] and out["candidates"] == {}


def test_two_faces_two_groups(world, tmp_path):
    e, _ = engine(world, FakeModel([face(1, (0, 0, 100, 100)), face(1, (200, 0, 400, 200))]))
    out = e.search(query_image(tmp_path), "image")
    assert [f["group"] for f in out["faces"]] == [0, 1]
    assert out["faces"][0]["bbox"][2] - out["faces"][0]["bbox"][0] == 200  # biggest first
    assert all(f["crop_jpeg_b64"] for f in out["faces"])


def test_video_groups_faces(world, tmp_path, monkeypatch):
    from pmm.search import engine as eng
    from pmm.media.frames import VideoInfo

    frames = [np.full((360, 640, 3), i * 20, np.uint8) for i in range(6)]
    monkeypatch.setattr(eng, "probe_video", lambda p: VideoInfo(
        width=640, height=360, duration=30.0, codec="h264", avg_keyframe_interval_s=1.0, audio_bps=0))
    monkeypatch.setattr(eng, "iter_keyframes", lambda p, times: iter([(t, frames[i]) for i, t in enumerate(times[:6])]))
    # every frame shows seed 1 and seed 2: two people across six frames
    model = FakeModel([face(1, (0, 0, 120, 120)), face(2, (300, 0, 380, 80))])
    e, _ = engine(world, model)
    v = tmp_path / "v.mp4"
    v.write_bytes(b"not a real video" * 100)
    out = e.search(v, "video")
    assert model.calls == 6
    assert sorted(f["group"] for f in out["faces"]) == [0, 1]  # one face shown per person
    assert out["candidates"][0][0].person_id == world.ids["A"]


def test_lazy_load_and_idle_unload(world, tmp_path):
    clock = Clock()
    e, loader = engine(world, FakeModel([face(1)]), clock=clock, idle_unload_s=600)
    assert e.status()["model"] == "none" and loader.calls == []
    e.search(query_image(tmp_path), "image")
    assert e.status()["model"] == "gpu" and loader.calls == [True]
    clock.t += 599
    e.tick()
    assert e.status()["model"] == "gpu"
    clock.t += 2
    e.tick()
    assert e.status()["model"] == "none"
    e.search(query_image(tmp_path), "image")
    assert loader.calls == [True, True]


def test_gpu_failure_falls_back_to_cpu(world, tmp_path):
    model = FakeModel([face(1)])
    e, loader = engine(world, model, loader=Loader(model, gpu_ok=False))
    out = e.search(query_image(tmp_path), "image")
    assert out["device"] == "cpu" and e.status()["model"] == "cpu" and loader.calls == [True, False]


def test_use_gpu_false_loads_on_cpu(world, tmp_path):
    e, loader = engine(world, FakeModel([face(1)]), use_gpu=False)
    e.search(query_image(tmp_path), "image")
    assert loader.calls == [False]


def test_writer_lock_unloads_gpu(world, tmp_path):
    e, loader = engine(world, FakeModel([face(1)]))
    e.search(query_image(tmp_path), "image")
    assert e.status()["model"] == "gpu"
    conn = open_db(world.settings.data_dir / "pmm.sqlite")
    writer = FeatureStore(conn, world.face_dir, "face", DIM)  # what pmm analyze holds while it runs
    try:
        e.tick()
        assert e.status()["model"] == "none"
        out = e.search(query_image(tmp_path), "image")
        assert out["device"] == "cpu" and loader.calls == [True, False]
    finally:
        writer.close()
        conn.close()


def test_index_reloads_when_people_rebuilt(world, tmp_path):
    e, _ = engine(world, FakeModel([face(3)]))
    assert e.search(query_image(tmp_path), "image")["candidates"].get(0, []) == []
    world.face_store = FeatureStore(world.conn, world.face_dir, "face", DIM)
    world.folder("person", "N", [3] * 4)
    world.build()
    world.face_store.close()
    cands = e.search(query_image(tmp_path), "image")["candidates"][0]
    assert cands[0].key == ("person", "N")


def test_index_swap_mid_query_is_safe(world):
    conn = open_db(world.settings.data_dir / "pmm.sqlite")
    with FeatureStore(conn, world.face_dir, "face", DIM, read_only=True) as store:
        idx = SearchIndex.load(conn, store, world.settings)
    assert not idx.stale(conn)
    conn.execute("INSERT INTO people_runs(created_at, settings_json, stats_json) VALUES ('x', '{}', '{}')")
    conn.commit()
    assert idx.stale(conn)
    # the old table still answers while a new one is made
    assert idx.query(person_vec(1, 0.3)[None, :], 20, 0.35)[0].person_id == world.ids["A"]
    conn.close()


def test_model_missing_is_search_error(world, tmp_path):
    model = FakeModel([face(1)])
    e, _ = engine(world, model, loader=Loader(model, gpu_ok=False, cpu_ok=False))
    with pytest.raises(SearchError) as err:
        e.search(query_image(tmp_path), "image")
    assert "顔のモデル" in str(err.value)
    st = e.status()
    assert st["model"] == "none" and st["error"]


def test_face_size_measured_at_original_resolution(world, tmp_path):
    """A 4000-px photo is looked at downscaled; a face 30 px there is about 94 px in the photo and passes the
    48-px floor, so a weak face beside it is not searched as well (review: face size at the wrong scale)."""
    q = tmp_path / "big.jpg"
    make_image(q, (4000, 3000), seed=3)
    e, _ = engine(world, FakeModel([face(1, (100.0, 100.0, 130.0, 130.0)), face(2, (300.0, 300.0, 400.0, 400.0), det=0.5)]))
    out = e.search(q, "image")
    assert len(out["faces"]) == 1
    assert out["candidates"][0][0].person_id == world.ids["A"]


def test_gpu_inference_failure_retries_on_cpu(world, tmp_path):
    class Broken:
        def detect(self, rgb):
            raise RuntimeError("CUDA out of memory")

    good = FakeModel([face(1)])

    class TwoLoader(Loader):
        def __call__(self, models_dir, gpu=True):
            self.calls.append(gpu)
            return Broken() if gpu else good

    loader = TwoLoader(None)
    e, _ = engine(world, None, loader=loader)
    out = e.search(query_image(tmp_path), "image")
    assert out["device"] == "cpu" and loader.calls == [True, False] and e.status()["model"] == "cpu"


def test_cpu_inference_failure_is_search_error(world, tmp_path):
    class Broken:
        def detect(self, rgb):
            raise RuntimeError("bad input")

    e, _ = engine(world, None, loader=Loader(Broken(), gpu_ok=False))
    with pytest.raises(SearchError) as err:
        e.search(query_image(tmp_path), "image")
    assert "顔" in str(err.value)


def counting_engine(world, model, **kw):
    """An engine whose connections record every statement they run."""
    seen: list[str] = []

    def factory():
        c = open_db(world.settings.data_dir / "pmm.sqlite")
        c.set_trace_callback(seen.append)
        return c

    e = SearchEngine(world.settings, factory, model_loader=Loader(model), clock=Clock(), **kw)
    return e, seen


def test_phash_table_is_read_once(world, tmp_path):
    q = query_image(tmp_path)
    e, seen = counting_engine(world, FakeModel([face(1)]))
    e.search(q, "image")
    e.search(q, "image")
    assert sum(1 for s in seen if "fr.phash" in s and "SELECT" in s.upper()) == 1


def test_visual_same_skips_files_no_longer_present(world, tmp_path):
    q = query_image(tmp_path)
    ph = phash64(np.asarray(Image.open(q).convert("RGB")))
    fid = world.conn.execute("SELECT id FROM files WHERE rel_path LIKE 'B%' ORDER BY id").fetchone()[0]
    world.conn.execute("UPDATE frames SET phash=? WHERE file_id=? AND idx=0", (ph, fid))
    world.conn.commit()
    e, _ = engine(world, FakeModel([face(1)]))
    assert fid in [s["file_id"] for s in e.search(q, "image")["same"]]
    world.conn.execute("UPDATE files SET present=0 WHERE id=?", (fid,))
    world.conn.commit()
    assert fid not in [s["file_id"] for s in e.search(q, "image")["same"]]


def test_index_reads_only_representative_rows(world, monkeypatch):
    def no_full_read(self):
        raise AssertionError("the whole store was read")

    monkeypatch.setattr(FeatureStore, "iter_shards", no_full_read)
    conn = open_db(world.settings.data_dir / "pmm.sqlite")
    with FeatureStore(conn, world.face_dir, "face", DIM, read_only=True) as store:
        idx = SearchIndex.load(conn, store, world.settings)
    assert idx.query(person_vec(1, 0.3)[None, :], 20, 0.35)[0].person_id == world.ids["A"]
    conn.close()


def test_back_on_gpu_once_analyze_has_finished(world, tmp_path):
    e, loader = engine(world, FakeModel([face(1)]))
    conn = open_db(world.settings.data_dir / "pmm.sqlite")
    writer = FeatureStore(conn, world.face_dir, "face", DIM)
    assert e.search(query_image(tmp_path), "image")["device"] == "cpu"
    writer.close()
    conn.close()
    assert e.search(query_image(tmp_path), "image")["device"] == "gpu"
    assert loader.calls == [False, True]


def test_no_gpu_retry_after_the_gpu_failed_to_load(world, tmp_path):
    model = FakeModel([face(1)])
    e, loader = engine(world, model, loader=Loader(model, gpu_ok=False))
    e.search(query_image(tmp_path), "image")
    e.search(query_image(tmp_path), "image")
    assert loader.calls == [True, False]  # the GPU is not tried again on every search


def test_index_follows_numbering_in_the_web(world, tmp_path):
    e, _ = engine(world, FakeModel([face(2)]))
    assert e.search(query_image(tmp_path), "image")["candidates"][0][0].kind == "candidate"
    cat = world.conn.execute("SELECT id FROM categories").fetchone()[0]
    assign_keys(world.conn, [("person", "B")], cat, NOW)  # numbered on the assign screen, no pmm people
    top = e.search(query_image(tmp_path), "image")["candidates"][0][0]
    assert top.kind == "person" and top.label.startswith("P00003")


def test_siglip_lock_makes_search_use_cpu(world, tmp_path):
    """pmm tags holds the siglip store's writer lock while it runs: the GPU model is let go, as for pmm analyze."""
    e, loader = engine(world, FakeModel([face(1)]))
    e.search(query_image(tmp_path), "image")
    assert e.status()["model"] == "gpu"
    conn = open_db(world.settings.data_dir / "pmm.sqlite")
    writer = FeatureStore(conn, world.settings.data_dir / "features" / "siglip", "siglip", 8)
    try:
        e.tick()
        assert e.status()["model"] == "none"
        out = e.search(query_image(tmp_path), "image")
        assert out["device"] == "cpu" and loader.calls == [True, False]
    finally:
        writer.close()
    out = e.search(query_image(tmp_path), "image")  # the lock is gone: back to the GPU
    assert out["device"] == "gpu"


def test_candidates_carry_look_tags_by_unit(world, tmp_path):
    """Numbered people read their tags by person, the others by the folder of their key; most likely first, six at most."""
    from tests.test_web_structure import put_tag

    for i in range(8):
        put_tag(world, f"look_{i}", f"見た目{i}", value=0.9 - i * 0.05, person=world.ids["A"])
    put_tag(world, "scene_0", "場面", "scene", 0.7, 0, person=world.ids["A"])
    put_tag(world, "hair_long", "ロング", key=("person", "B"))
    world.conn.execute("INSERT INTO tag_runs(created_at, model, vocab_fp) VALUES ('x', 'm', 'fp')")
    world.conn.commit()
    e, _ = engine(world, FakeModel([face(1), face(2, (400, 400, 600, 600))]))
    out = e.search(query_image(tmp_path), "image")
    got = {c.key: c.tags for g in out["candidates"].values() for c in g}
    assert got[("person", "A")] == [f"見た目{i}" for i in range(6)]
    assert got[("person", "B")] == ["ロング"]
