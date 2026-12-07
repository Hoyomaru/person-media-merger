"""pmm tags: scene and look features, the tags of each unit, and resuming. A fake model, made-up thumbnails and
made-up originals (solid colours): no real media. Red reads as "blonde", green as "outdoors", blue as "black"."""
from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pytest
from PIL import Image

from pmm.analysis.thumbs import image_thumb_jpeg, video_grid_jpeg, write_thumb
from pmm.config import TagsSettings
from tests.fixtures.make_media import make_video
from pmm.structure.members import refresh
from pmm.structure.persons import assign_keys
from pmm.structure.tree import create
from pmm.tags import run as tags_run
from pmm.tags.hidden import hide, unit_folders
from pmm.tags.run import crop_look, run_tags, tag_stats
from pmm.tags.vocab import load_vocab
from tests.structure_fixtures import NOW, StructureEnv
from tests.tag_fixtures import FakeTagModel

RED, GREEN, BLUE = (255, 0, 0), (0, 255, 0), (0, 0, 255)
VOCAB_TOML = """
[[tag]]
id = "lk_blonde"
name = "金色"
kind = "look"
group = "色"
prompts = ["blonde"]

[[tag]]
id = "lk_black"
name = "黒色"
kind = "look"
group = "色"
prompts = ["black"]

[[tag]]
id = "sc_out"
name = "屋外のシーン"
kind = "scene"
group = "場所"
prompts = ["outdoors"]

[[tag]]
id = "sc_beach"
name = "浜のシーン"
kind = "scene"
group = "場所"
prompts = ["beach"]
"""


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    e.world()
    off = "".join(f'[[tag]]\nid = "{t.id}"\nenabled = false\n' for t in load_vocab("").tags)
    vocab = tmp_path / "vocab.toml"
    vocab.write_text(off + VOCAB_TOML, encoding="utf-8")
    e.settings = replace(e.settings, tags=TagsSettings(vocab_file=str(vocab), threshold=0.5))
    e.model = FakeTagModel()
    e.reads = []
    e.paint_all()
    yield e
    e.face_store.close()


def _paint(self, fid, orig=RED, thumb=GREEN):
    """An original (a solid image at its path, with the size and mtime the files row says) and a thumbnail."""
    row = self.conn.execute("SELECT * FROM files WHERE id=?", (fid,)).fetchone()
    path = tags_run.abs_path(self.settings, row["root"], row["rel_path"])
    import os
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if row["kind"] == "image":
        Image.fromarray(np.full((200, 200, 3), orig, np.uint8)).save(path, "JPEG")
        st = os.stat(path)
        self.conn.execute("UPDATE files SET size=?, mtime_ns=? WHERE id=?", (st.st_size, st.st_mtime_ns, fid))
        write_thumb(self.settings.data_dir, fid, image_thumb_jpeg(np.full((64, 64, 3), thumb, np.uint8)))
    self.conn.commit()
    return path


def _paint_all(self):
    for r in self.conn.execute("SELECT id, rel_path FROM files").fetchall():
        self.paint(r["id"], BLUE if r["rel_path"].startswith("C") else RED, GREEN)


StructureEnv.paint = _paint
StructureEnv.paint_all = _paint_all


def read_bytes(env):
    def rb(path):
        env.reads.append(path)
        with open(path, "rb") as f:
            return f.read()
    return rb


def run(env, **kw):
    return run_tags(env.conn, env.settings, env.model, read_bytes=read_bytes(env), note=lambda s: None, **kw)


def rep_files(env):
    from pmm.tags.units import tag_units
    return {env.conn.execute("SELECT file_id FROM faces WHERE id=?", (f,)).fetchone()[0]
            for u in tag_units(env.conn, env.settings) for f in u.rep_faces}


def unit_rows(env):
    return sorted((tuple(r) for r in env.conn.execute(
        "SELECT person_id, root, rel_dir, tag_id, kind, in_name, name FROM unit_tags")), key=str)


def test_scene_feats_for_photo_and_video_cells(env):
    video = env.add_media("genre", "V\\v.mp4", "video", [])
    grid = np.full((60, 90, 3), GREEN, np.uint8)
    write_thumb(env.settings.data_dir, video, video_grid_jpeg([grid] * 9))
    report = run(env)
    cells = [r[0] for r in env.conn.execute("SELECT cell FROM tag_scene_feats WHERE file_id=? ORDER BY cell", (video,))]
    assert cells == list(range(9))
    photo = env.conn.execute("SELECT id FROM files WHERE kind='image' LIMIT 1").fetchone()[0]
    assert [r[0] for r in env.conn.execute("SELECT cell FROM tag_scene_feats WHERE file_id=?", (photo,))] == [-1]
    n_images = env.conn.execute("SELECT COUNT(*) FROM files WHERE kind='image'").fetchone()[0]
    assert report.scene_new == n_images + 1
    assert env.conn.execute("SELECT COUNT(*) FROM tag_scene_feats").fetchone()[0] == n_images + 9
    rows = env.conn.execute("SELECT SUM(committed_rows) FROM feature_shards WHERE kind='siglip'").fetchone()[0]
    assert rows >= n_images + 9


def test_look_reads_only_rep_files(env):
    report = run(env)
    reps = rep_files(env)
    assert len(env.reads) == len(reps) and 0 < len(reps) < env.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    assert report.look_new >= len(reps)
    assert report.look_failed == 0


def test_second_run_reads_nothing_new(env):
    run(env)
    env.reads.clear()
    before = unit_rows(env)
    report = run(env)
    assert env.reads == [] and report.scene_new == 0 and report.look_new == 0 and report.look_failed == 0
    assert unit_rows(env) == before
    assert env.conn.execute("SELECT COUNT(*) FROM tag_runs").fetchone()[0] == 2


def test_new_file_and_new_rep_only(env):
    run(env)
    env.reads.clear()
    fid = env.add_media("person", "E\\new.jpg", "image", [env.vec(3)], px=500.0)
    env.paint(fid)
    face = env.conn.execute("SELECT id FROM faces WHERE file_id=?", (fid,)).fetchone()[0]
    folder = env.conn.execute("SELECT id FROM people_folders WHERE root='person' AND rel_dir='E'").fetchone()[0]
    env.conn.execute("INSERT INTO people_reps(folder_id, face_id) VALUES (?,?)", (folder, face))
    env.conn.commit()
    report = run(env)
    assert report.scene_new == 1 and report.look_new == 1
    assert len(env.reads) == 1 and env.reads[0].endswith("new.jpg")


def test_changed_or_missing_original_is_counted_not_named(env):
    from pmm.tags.units import tag_units
    reps = {}
    for u in tag_units(env.conn, env.settings):
        for f in u.rep_faces:
            fid = env.conn.execute("SELECT file_id FROM faces WHERE id=?", (f,)).fetchone()[0]
            reps.setdefault(fid, []).append(f)
    changed, missing, garbage = list(reps)[:3]
    paths = {k: env.conn.execute("SELECT root, rel_path FROM files WHERE id=?", (k,)).fetchone() for k in (changed, missing, garbage)}
    import os
    os.remove(tags_run.abs_path(env.settings, *tuple(paths[missing])))
    p = tags_run.abs_path(env.settings, *tuple(paths[changed]))
    with open(p, "ab") as f:
        f.write(b"x")  # a different size
    p = tags_run.abs_path(env.settings, *tuple(paths[garbage]))
    with open(p, "wb") as f:
        f.write(b"not an image")
    st = os.stat(p)
    env.conn.execute("UPDATE files SET size=?, mtime_ns=? WHERE id=?", (st.st_size, st.st_mtime_ns, garbage))
    env.conn.commit()
    lines: list[str] = []
    report = run_tags(env.conn, env.settings, env.model, read_bytes=read_bytes(env), note=lines.append)
    kinds = {fid: sorted({r[0] for r in env.conn.execute("SELECT failed FROM tag_look_feats WHERE file_id=?", (fid,))})
             for fid in (changed, missing, garbage)}
    assert kinds == {changed: ["changed"], missing: [], garbage: ["decode"]}  # a missing original is not stored
    assert report.look_failed == sum(len(reps[k]) for k in (changed, missing, garbage))
    text = "\n".join(lines)
    assert "jpg" not in text and "\\" not in text
    # the second run reads nothing again; a new fingerprint makes it look again
    env.reads.clear()
    again = run(env)
    assert env.reads == [] and again.look_new == 0
    assert again.look_failed == len(reps[missing])  # counted again, still not stored
    env.paint(missing)  # the original is back (a NAS that was off): it is read now
    env.reads.clear()
    back = run(env)
    assert len(env.reads) == 1 and back.look_new == len(reps[missing]) and back.look_failed == 0
    env.paint(garbage)
    env.conn.execute("UPDATE files SET fp='new-fp' WHERE id=?", (garbage,))
    env.conn.commit()
    env.reads.clear()
    last = run(env)
    assert len(env.reads) == 1 and last.look_new == len(reps[garbage]) and last.look_failed == 0
    assert last.scene_new == 1  # its scene feature goes with the fingerprint, too


def test_unit_tags_written_and_hidden_excluded(env):
    cat = create(env.conn, "c", None)
    (pid,) = assign_keys(env.conn, [("person", "A")], cat, NOW)
    refresh(env.conn, env.face_store, env.settings)
    run(env)
    rows = unit_rows(env)
    assert (pid, "", "", "lk_blonde", "look", 1, "金色") in rows
    assert (pid, "", "", "sc_out", "scene", 0, "屋外のシーン") in rows
    assert (None, "person", "C", "lk_black", "look", 1, "黒色") in rows
    assert not any(r[3] == "sc_beach" for r in rows)
    assert not any(r[3] == "lk_blonde" and r[2] == "C" for r in rows)
    hide(env.conn, unit_folders(env.conn, pid, ("person", "A")), "lk_blonde", NOW)
    hide(env.conn, [("person", "C")], "sc_out", NOW)
    run(env)
    rows = unit_rows(env)
    assert not any(r[0] == pid and r[3] == "lk_blonde" for r in rows)
    assert not any(r[2] == "C" and r[3] == "sc_out" for r in rows)
    assert (pid, "", "", "sc_out", "scene", 0, "屋外のシーン") in rows
    stats = json.loads(env.conn.execute("SELECT stats_json FROM tag_runs ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert stats["units"] == 4 and stats["tags"]["look"] > 0 and stats["tags"]["scene"] > 0
    fp = env.conn.execute("SELECT vocab_fp, model FROM tag_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert fp[0] == load_vocab(env.settings.tags.vocab_file).fingerprint() and fp[1] == "siglip2"


def test_stop_midway_keeps_previous_unit_tags(env, monkeypatch):
    run(env)
    before = unit_rows(env)
    assert before
    fid = env.add_media("person", "E\\more.jpg", "image", [env.vec(3)])
    env.paint(fid)

    def boom(*a, **k):
        raise RuntimeError("stopped")

    monkeypatch.setattr(tags_run, "scene_tags", boom)
    with pytest.raises(RuntimeError):
        run(env)
    assert unit_rows(env) == before
    assert env.conn.execute("SELECT COUNT(*) FROM tag_scene_feats WHERE file_id=?", (fid,)).fetchone()[0] == 1  # kept
    monkeypatch.undo()
    report = run(env)
    assert report.scene_new == 0  # went on from where it was
    assert env.conn.execute("SELECT COUNT(*) FROM tag_runs").fetchone()[0] == 2


def test_look_from_a_video_frame(env):
    video = env.add_media("person", "E\\clip.mp4", "video", [env.vec(3)], px=500.0)
    path = tags_run.abs_path(env.settings, "person", "E\\clip.mp4")
    make_video(path, 2.0, size=(320, 240))
    import os
    st = os.stat(path)
    env.conn.execute("UPDATE files SET size=?, mtime_ns=? WHERE id=?", (st.st_size, st.st_mtime_ns, video))
    face = env.conn.execute("SELECT id FROM faces WHERE file_id=?", (video,)).fetchone()[0]
    folder = env.conn.execute("SELECT id FROM people_folders WHERE root='person' AND rel_dir='E'").fetchone()[0]
    env.conn.execute("INSERT INTO people_reps(folder_id, face_id) VALUES (?,?)", (folder, face))
    env.conn.commit()
    run(env)
    row = env.conn.execute("SELECT failed, shard FROM tag_look_feats WHERE face_id=?", (face,)).fetchone()
    assert row["failed"] is None and row["shard"] is not None


def test_crop_look_square_and_padded():
    img = np.zeros((80, 100, 3), np.uint8)
    img[..., 0] = np.arange(100, dtype=np.uint8)[None, :] * 2  # the red value tells the column
    img[..., 1] = np.arange(80, dtype=np.uint8)[:, None] * 3
    out = crop_look(img, (0.0, 0.0, 20.0, 20.0))  # a face at the corner: padded on the left and top
    assert out.shape == (90, 90, 3)
    assert tuple(out[0, 0]) == tuple(img[0, 0])  # the corner colour is repeated outward
    mid = crop_look(img, (40.0, 20.0, 60.0, 40.0))
    assert mid.shape[0] == mid.shape[1] == 90
    far = crop_look(img, (95.0, 70.0, 140.0, 120.0))  # a box that leaves the image
    assert far.shape[0] == far.shape[1]


def test_stats_writes_nothing(env):
    def dump():
        tables = ("tag_runs", "tag_scene_feats", "tag_look_feats", "unit_tags", "tag_hidden", "feature_shards")
        return {t: [tuple(r) for r in env.conn.execute(f"SELECT * FROM {t}")] for t in tables}

    empty = tag_stats(env.conn, env.settings, env.model)  # before any run
    assert {r["name"] for r in empty} == {"金色", "黒色", "屋外のシーン", "浜のシーン"}
    assert dump()["tag_scene_feats"] == []
    run(env)
    before = dump()
    out = {r["name"]: r for r in tag_stats(env.conn, env.settings, env.model)}
    assert dump() == before
    assert out["屋外のシーン"]["kind"] == "scene" and out["屋外のシーン"]["files"] > 0 and out["屋外のシーン"]["units"] > 0
    assert out["浜のシーン"]["files"] == 0 and out["浜のシーン"]["units"] == 0
    assert out["金色"]["files"] > 0 and out["金色"]["p99"] >= out["金色"]["p50"]
    assert set(out["金色"]) == {"name", "kind", "files", "units", "p50", "p90", "p99"}


@pytest.fixture
def moved_env(tmp_path):
    from tests.test_person_move import ready
    e = StructureEnv(tmp_path)
    ids, cat, pid = ready(e)
    off = "".join(f'[[tag]]\nid = "{t.id}"\nenabled = false\n' for t in load_vocab("").tags)
    vocab = tmp_path / "vocab.toml"
    vocab.write_text(off + VOCAB_TOML, encoding="utf-8")
    e.settings = replace(e.settings, tags=TagsSettings(vocab_file=str(vocab), threshold=0.5))
    e.model = FakeTagModel()
    e.reads = []
    e.cat, e.pid = cat, pid
    yield e
    e.face_store.close()


def _hidden_rows(env):
    return {tuple(r) for r in env.conn.execute("SELECT root, rel_dir, tag_id FROM tag_hidden")}


def test_hidden_tag_survives_rename_and_undo(moved_env):
    from pmm.move.executor import execute_batch
    from pmm.move.person_plan import plan_person_move
    from pmm.move.undo import undo_batch
    from pmm.structure.persons import set_memo
    from tests.test_move import FakeSnapshot
    env = moved_env
    cat, pid = env.cat, env.pid
    execute_batch(env.conn, env.settings, plan_person_move(env.conn, env.settings, [cat]), FakeSnapshot())
    env.paint_all()
    run(env)
    assert any(r[0] == pid and r[3] == "lk_blonde" for r in unit_rows(env))
    folders = unit_folders(env.conn, pid, ("person", "A"))
    assert len(folders) == 2  # the original folder and the placed one
    hide(env.conn, folders[::-1], "lk_blonde", NOW)  # the placed folder first: the order must not matter
    set_memo(env.conn, pid, "高橋")
    bid = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    env.paint_all()
    run(env)
    assert not any(r[0] == pid and r[3] == "lk_blonde" for r in unit_rows(env))
    undo_batch(env.conn, env.settings, bid)
    env.paint_all()
    run(env)
    assert not any(r[0] == pid and r[3] == "lk_blonde" for r in unit_rows(env))
    from pmm.tags.hidden import unhide
    unhide(env.conn, unit_folders(env.conn, pid, ("person", "A")), "lk_blonde")
    assert _hidden_rows(env) == set()
    run(env)
    assert any(r[0] == pid and r[3] == "lk_blonde" for r in unit_rows(env))


def test_look_feature_of_another_file_is_not_reused(env):
    run(env)
    face = env.conn.execute("SELECT face_id, file_id FROM tag_look_feats WHERE failed IS NULL LIMIT 1").fetchone()
    other = env.conn.execute("SELECT id FROM files WHERE id<>? LIMIT 1", (face["file_id"],)).fetchone()[0]
    env.conn.execute("UPDATE tag_look_feats SET file_id=? WHERE face_id=?", (other, face["face_id"]))
    env.conn.commit()
    env.reads.clear()
    last = run(env)
    assert last.look_new == 1 and len(env.reads) == 1
    assert env.conn.execute("SELECT file_id FROM tag_look_feats WHERE face_id=?",
                            (face["face_id"],)).fetchone()[0] == face["file_id"]
