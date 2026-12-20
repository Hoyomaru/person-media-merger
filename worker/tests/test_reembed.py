"""reembed (models plan 3.18), with test_pipeline's fake models and made-up media: files analyzed with the old face model
only get the newer models' vectors, and nothing else about them changes."""

import dataclasses
import os
from pathlib import Path

import numpy as np
import pytest
import test_pipeline as tp
from conftest import run_worker
from make_media import make_image, make_video
from PIL import Image
from pmm_worker import cli, db, probe
from pmm_worker.analysis import pipeline, reembed
from pmm_worker.analysis.reembed import match_boxes
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import FACE_VEC_DIMS, FRAME_VEC_DIMS, KIND_DIMS
from pmm_worker.errors import Cancelled

env = tp.env
models_dir = tp.models_dir
NEW = (*FACE_VEC_DIMS, *FRAME_VEC_DIMS)


def new_models(face=None, siglip2=None) -> pipeline.Models:
    return tp.fakes(face=face or tp.BareFace(), siglip2=siglip2, old_face=False)


def run(env, models=None, settings=None, cancel=None, limit=None) -> reembed.ReembedReport:
    return reembed.reembed(
        env.conn,
        settings or env.settings,
        env.data_dir,
        models or new_models(),
        env.out.emit,
        cancel or CancelWatch(),
        limit,
    )


def rows(env) -> dict[str, list[tuple]]:
    """Everything reembed must leave as it is."""
    return {
        t: [tuple(r) for r in env.conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
        for t in ("files", "frames", "faces", "persons", "folders", "meta")
    }


def counts(env) -> dict[str, int]:
    """How many vectors the rows point at; the stores hold exactly those (nothing twice, nothing left over)."""
    got = {k: len(v) for k, v in tp.vectors(env).items()}
    for kind, dim in KIND_DIMS.items():
        assert tp.committed_rows(env.conn, kind) == got[kind], kind
        assert tp.shard_bytes(env.data_dir, kind) == got[kind] * dim * 2, kind
    return got


def old_files(env, n=3) -> None:
    """Grey pictures analyzed before the new models were there."""
    for i in range(n):
        Image.new("RGB", (640, 480), (40 + 30 * i,) * 3).save(env.root / f"i{i}.png")
    tp.scan_and_analyze(env, models=tp.fakes(new=False))


def test_only_the_missing_vectors_are_added(env):
    root, _, conn = env
    make_image(root / "wide.jpg", (2560, 1440), seed=5)  # shrunk for the models: its box is scaled back
    make_image(root / "noface.png", (320, 240), seed=6)
    make_video(root / "v.mp4", seconds=10, fps=15, size=(640, 360), gop=30)
    old_files(env)
    conn.execute(
        "INSERT INTO persons (id, name, cover_face_id, created_at) SELECT 1, 'x', MIN(id), '2026-01-01' FROM faces"
    )
    before, media = rows(env), {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}
    assert counts(env) == {"face": 6, "face_kprpe": 0, "siglip2": 0, "dinov3": 0}
    rep = run(env)
    assert (rep.done, rep.errors, rep.retried, rep.unmatched) == (6, 0, 0, 0) and env.out.items() == []
    assert rows(env) == before
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()} == media
    assert counts(env) == {"face": 6, "face_kprpe": 6, "siglip2": 7, "dinov3": 7}
    got = tp.vectors(env)
    for i in range(3):  # each row got the vector of its own picture
        fid, grey = tp.frow(conn, f"i{i}.png")["id"], 40 + 30 * i
        (frame_id,) = conn.execute("SELECT id FROM frames WHERE file_id=?", (fid,)).fetchone()
        (face_id,) = conn.execute("SELECT id FROM faces WHERE file_id=?", (fid,)).fetchone()
        np.testing.assert_allclose(got["siglip2"][frame_id], tp._unit(grey, 1, 768)[0], atol=1e-3)
        np.testing.assert_allclose(got["face_kprpe"][face_id], tp._unit(1000 + grey, 1, 512)[0], atol=1e-3)
    lines = [x for x in env.out.lines if x.get("phase") == "reembed" or x.get("id") == "reembed"]
    assert lines[0]["t"] == "phase" and lines[0]["total"] == 6
    assert lines[-1]["done"] == 6 and lines[-1]["counts"] == {"ok": 6, "error": 0, "retry": 0, "unmatched": 0}
    # nothing is left: the next run reads no file
    again = run(env)
    assert again.done == 0 and counts(env)["siglip2"] == 7


def test_mixed_with_analysis_nothing_is_written_twice(env):
    old_files(env, 2)
    make_image(env.root / "new.jpg", (640, 480), seed=9)
    assert tp.scan_and_analyze(env).done == 1  # with the new models
    env.conn.execute("DELETE FROM face_vecs")  # and a file that lacks only one kind
    rep = run(env)
    assert rep.done == 3
    got = {k: len(v) for k, v in tp.vectors(env).items()}
    assert got == {"face": 3, "face_kprpe": 3, "siglip2": 3, "dinov3": 3}
    assert tp.committed_rows(env.conn, "siglip2") == 3


def test_limit_and_going_on_after_a_stop(env):
    old_files(env, 6)
    before = rows(env)
    assert run(env, limit=1).done == 1
    cancel = CancelWatch()

    class Canceller(tp.FakeScene):
        calls = 0

        def embed(self, batch):
            Canceller.calls += 1
            if Canceller.calls == 3:
                cancel.cancel()
            return super().embed(batch)

    with pytest.raises(Cancelled):
        run(env, new_models(siglip2=Canceller()), tp.with_analysis(env.settings, io_threads=1), cancel)
    n = counts(env)["siglip2"]
    assert 1 < n < 6 and not env.conn.in_transaction
    assert run(env).done == 6 - n
    assert counts(env) == {"face": 6, "face_kprpe": 6, "siglip2": 6, "dinov3": 6} and rows(env) == before


class MovedFace(tp.BareFace):
    def detect(self, rgb):
        return [dataclasses.replace(f, bbox=tuple(v + 100 for v in f.bbox)) for f in super().detect(rgb)]


class TwoFaces(tp.BareFace):
    def detect(self, rgb):
        return [f for a in super().detect(rgb) for f in (a, dataclasses.replace(a, bbox=tuple(v / 8 for v in a.bbox)))]


class NoFace:
    def detect(self, rgb):
        return []


@pytest.mark.parametrize("face", [MovedFace, TwoFaces, NoFace])
def test_a_file_whose_faces_do_not_match_is_left_alone(env, face):
    make_image(env.root / "noface.png", (320, 240), seed=6)
    old_files(env, 2)
    before = rows(env)
    rep = run(env, new_models(face()))
    assert (rep.done, rep.unmatched, rep.errors, rep.retried) == (1, 2, 0, 0)  # the one without a face matches
    assert rep.summary()["unmatched"] == 2
    assert rows(env) == before and counts(env) == {"face": 2, "face_kprpe": 0, "siglip2": 1, "dinov3": 1}
    assert [(i["level"], "顔" in i["message"]) for i in env.out.items()] == [("warn", True)] * 2


@pytest.mark.parametrize("sql", ["UPDATE frames SET pts=pts+1", "DELETE FROM frames WHERE idx=1"])
def test_a_video_whose_frames_do_not_match_is_left_alone(env, sql):
    make_video(env.root / "v.mp4", seconds=10, fps=15, size=(320, 180), gop=30)
    tp.scan_and_analyze(env, models=tp.fakes(new=False))
    env.conn.execute(sql)
    rep = run(env)
    assert (rep.done, rep.unmatched) == (0, 1) and counts(env)["siglip2"] == 0
    assert "コマ" in env.out.items()[0]["message"]


def test_a_file_changed_since_its_analysis_is_left_alone(env):
    old_files(env, 1)
    make_video(env.root / "v.mp4", seconds=3, fps=10, size=(320, 180))
    tp.scan_and_analyze(env, models=tp.fakes(new=False))
    Image.new("RGB", (640, 480), (200,) * 3).save(env.root / "i0.png")  # the same box, other content; not scanned
    make_video(env.root / "v.mp4", seconds=4, fps=10, size=(320, 180))
    rep = run(env)
    assert (rep.done, rep.retried, rep.unmatched) == (0, 2, 0) and counts(env)["siglip2"] == 0
    assert all(i["retry"] and "変わって" in i["message"] for i in env.out.items())


def test_a_new_time_alone_is_not_a_change(env):
    """The scan's times come from directory listings, which can lag behind the files."""
    old_files(env, 1)
    make_video(env.root / "v.mp4", seconds=3, fps=10, size=(320, 180))
    tp.scan_and_analyze(env, models=tp.fakes(new=False))
    for p in env.root.iterdir():
        os.utime(p, ns=(10**18, 10**18))
    assert run(env).done == 2


def test_a_file_rewritten_while_it_is_read_is_left_alone(env):
    make_image(env.root / "a.jpg", (800, 600), seed=1)
    tp.scan_and_analyze(env, models=tp.fakes(new=False))
    rep = run(env, new_models(tp.RewritingFace(env.root / "a.jpg")))
    assert (rep.done, rep.retried) == (0, 1) and counts(env)["siglip2"] == 0


def test_a_file_that_cannot_be_read_keeps_its_analysis(env, monkeypatch):
    old_files(env, 2)
    before = rows(env)
    (env.root / "i0.png").unlink()
    real = pipeline._decode_fn
    monkeypatch.setattr(
        pipeline,
        "_decode_fn",
        lambda job: pipeline.DecodeOut("error", "made up") if job.path.endswith("i1.png") else real(job),
    )
    rep = run(env)
    assert (rep.done, rep.errors, rep.retried) == (0, 1, 1) and rows(env) == before


def test_a_failed_write_leaves_nothing_of_the_file(env, monkeypatch):
    old_files(env, 2)
    real, calls = FeatureStore.commit, []

    def flaky(self):
        calls.append(self._kind)
        if len(calls) == len(NEW):  # the first file's last store
            raise OSError("disk went away")
        real(self)

    monkeypatch.setattr(FeatureStore, "commit", flaky)
    rep = run(env)
    assert (rep.done, rep.retried) == (1, 1)
    assert counts(env) == {"face": 2, "face_kprpe": 1, "siglip2": 1, "dinov3": 1}
    assert run(env).done == 1


def test_a_file_that_always_fails_the_models_is_reported_but_kept(env):
    old_files(env, 1)
    Image.new("RGB", (320, 240), (255,) * 3).save(env.root / "poison.png")
    tp.scan_and_analyze(env, models=tp.fakes(new=False))

    class Poison(tp.FakeScene):
        def embed(self, batch):
            if any(b.mean() > 250 for b in batch):
                raise RuntimeError("CUDA error on this file")
            return super().embed(batch)

    for _ in range(pipeline.MAX_MODEL_FAILURES - 1):
        with pytest.raises(pipeline.AnalysisAborted):
            run(env, new_models(siglip2=Poison()))
    rep = run(env, new_models(siglip2=Poison()))  # no abort any more
    p = tp.frow(env.conn, "poison.png")
    assert rep.errors == 1 and p["analysis_state"] == "done" and tp.count(env.conn, "frames", p["id"]) == 1
    assert run(env).done == 1 and tp.frow(env.conn, "poison.png")["model_failures"] == 0


def test_match_boxes():
    rows_ = np.array([[0, 0, 100, 100], [200, 0, 300, 100]], float)
    assert match_boxes(rows_[::-1] + 2, rows_) == [1, 0]  # in any order, a little off
    assert match_boxes(rows_[:1], rows_) is None
    assert match_boxes(rows_[[0, 0]], rows_) is None  # two on one row
    assert match_boxes(rows_, rows_[[0, 0]]) is None
    assert match_boxes(rows_, np.full((2, 4), np.nan)) is None
    assert match_boxes(np.zeros((0, 4)), np.zeros((0, 4))) == []


# ---------------------------------------------------------------- the command


def _data(data_dir: Path, tmp_path: Path, frames: int) -> None:
    (data_dir / "pmm.toml").write_text(
        f"[[roots]]\nname = 'R'\npath = '{tmp_path}'\nkind = 'unsorted'\n", encoding="utf-8"
    )
    conn = db.open_db(data_dir)
    conn.execute(
        "INSERT INTO files (id, root, rel_path, kind, analysis_state) VALUES (1, 'R', 'a.jpg', 'image', 'done')"
    )
    for idx in range(frames):
        conn.execute("INSERT INTO frames (file_id, idx) VALUES (1, ?)", (idx,))
    conn.close()


def test_cli_with_nothing_to_do_needs_no_models(protocol, data_dir, tmp_path):
    _data(data_dir, tmp_path, frames=0)
    code, lines, err = run_worker(protocol, "reembed", "--data-dir", data_dir)
    assert code == 0, err
    assert [x["t"] for x in lines] == ["hello", "phase", "result", "bye"]
    assert (lines[2]["done"], lines[2]["unmatched"]) == (0, 0)


def test_cli_without_the_new_models_is_exit_4(protocol, data_dir, tmp_path):
    _data(data_dir, tmp_path, frames=1)
    code, lines, err = run_worker(protocol, "reembed", "--data-dir", data_dir, "--limit", "5")
    assert code == 4, err
    assert "モデルファイルがありません" in lines[-2]["message"]


@pytest.mark.gpu
def test_real_models(env, models_dir):
    """The faces found without the pose and recognition models are the ones analysis found, and each vector is the one
    analysis would have made."""
    import cv2
    from insightface.data import get_image

    if probe.missing_models(models_dir):
        pytest.skip(f"PMM_MODELS_DIR lacks {sorted(probe.missing_models(models_dir))}")
    cv2.imwrite(str(env.root / "faces.jpg"), get_image("t1"))
    make_video(env.root / "v.mp4", seconds=10, fps=15, size=(320, 180), gop=30)
    full = cli._load_models(models_dir, "buffalo_l", env.out.emit)
    env.scan()
    env.analyze(full)
    want, before = tp.vectors(env), rows(env)
    env.conn.execute("DELETE FROM face_vecs")
    env.conn.execute("DELETE FROM frame_vecs")
    rep = run(env, reembed.load_models(models_dir))
    assert (rep.done, rep.unmatched) == (2, 0) and rows(env) == before and len(want["face_kprpe"]) >= 4
    got = tp.vectors(env)
    for kind in NEW:
        assert got[kind].keys() == want[kind].keys()
        for i, v in got[kind].items():
            np.testing.assert_allclose(v, want[kind][i], atol=2e-3)
