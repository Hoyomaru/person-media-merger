from __future__ import annotations

import numpy as np
import pytest

from pmm.people.source import face_stats, folder_of, load_faces, load_targets
from tests.people_fixtures import PeopleEnv


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    yield e
    e.face_store.close()


def test_folder_of_handles_both_separators_and_top_level():
    assert folder_of("a\\b\\c.jpg") == "a\\b"
    assert folder_of("a/b/c.jpg") == "a\\b"
    assert folder_of("c.jpg") == ""


def test_case_different_folders_stay_apart(env):
    a = env.add_media("person", "A\\x.jpg")
    b = env.add_media("person", "a\\y.jpg")
    folders = {t.file_id: t.folder for t in load_targets(env.conn)}
    assert folders[a] == ("person", "A") and folders[b] == ("person", "a")


def test_targets_skip_retreated_and_decided_retreat(env):
    moved = env.add_media("person", "d\\moved.jpg")
    decided = env.add_media("person", "d\\decided.jpg")
    undone = env.add_media("person", "d\\undone.jpg")
    plain = env.add_media("person", "d\\plain.jpg")
    env.conn.execute("INSERT INTO batches(id, kind, state) VALUES (1, 'dup_retreat', 'done')")
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, state) VALUES (1, 1, ?, 'done')", (moved,))
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, state) VALUES (1, 2, ?, 'undone')", (undone,))
    env.group([decided], keep=[plain])
    assert {t.file_id for t in load_targets(env.conn)} == {undone, plain}


def test_targets_skip_unanalysed_missing_and_other_kinds(env):
    ok = env.add_media("person", "d\\ok.jpg")
    pending = env.add_media("person", "d\\p.jpg")
    gone = env.add_media("person", "d\\g.jpg")
    side = env.add_media("person", "d\\s.srt", kind="sidecar")
    env.conn.execute("UPDATE files SET analysis_state='pending' WHERE id=?", (pending,))
    env.conn.execute("UPDATE files SET present=0 WHERE id=?", (gone,))
    env.conn.commit()
    assert {t.file_id for t in load_targets(env.conn)} == {ok}
    assert side not in {t.file_id for t in load_targets(env.conn)}


def test_faces_filtered_by_quality(env):
    good = env.add_media("person", "d\\good.jpg", faces=[env.vec(1)], det=0.9, px=100, yaw=10)
    env.add_media("person", "d\\low.jpg", faces=[env.vec(1)], det=0.5)
    env.add_media("person", "d\\small.jpg", faces=[env.vec(1)], px=30)
    env.add_media("person", "d\\side.jpg", faces=[env.vec(1)], yaw=80)
    no_yaw = env.add_media("person", "d\\noyaw.jpg", faces=[env.vec(1)], yaw=None, blur=None)
    ids = {t.file_id for t in load_targets(env.conn)}
    fs = load_faces(env.conn, env.face_store, env.settings.people, ids)
    assert sorted(fs.file_ids.tolist()) == sorted([good, no_yaw])
    assert np.allclose(np.linalg.norm(fs.vecs, axis=1), 1.0, atol=1e-3)
    assert fs.vecs.shape == (2, 512)


def test_faces_only_for_asked_files(env):
    a = env.add_media("person", "d\\a.jpg", faces=[env.vec(1)])
    env.add_media("person", "d\\b.jpg", faces=[env.vec(2)])
    fs = load_faces(env.conn, env.face_store, env.settings.people, {a})
    assert fs.file_ids.tolist() == [a]


def test_no_face_store_gives_empty_faceset(env):
    a = env.add_media("person", "d\\a.jpg", faces=[env.vec(1)])
    fs = load_faces(env.conn, None, env.settings.people, {a})
    assert len(fs.face_ids) == 0 and fs.vecs.shape == (0, 512)


def test_face_stats_numbers_only(env):
    env.add_media("person", "d\\a.jpg", faces=[env.vec(1), env.vec(2)])
    env.add_media("person", "d\\b.jpg")
    st = face_stats(env.conn)
    assert st["faces"] == 2 and st["files_with_faces"] == 1
    assert all(isinstance(v, (int, float)) for v in st.values())
    assert "det_score_p50" in st and "blur_p95" in st


def test_faces_across_several_shards(tmp_path):
    from pmm.analysis.store import FeatureStore
    e = PeopleEnv(tmp_path)
    e.face_store.close()
    e.face_store = FeatureStore(e.conn, e.face_dir, "face", 512, shard_rows=3)  # a new shard every 3 faces
    want = {}
    for i in range(8):
        v = e.vec(i)
        fid = e.add_media("person", f"d/{i}.jpg", faces=[v])
        want[fid] = v
    e.add_media("person", "d/skip.jpg", faces=[e.vec(1)], det=0.1)
    ids = {t.file_id for t in load_targets(e.conn)}
    fs = load_faces(e.conn, e.face_store, e.settings.people, ids)
    assert sorted(fs.file_ids.tolist()) == sorted(want)
    for fid, v in zip(fs.file_ids.tolist(), fs.vecs, strict=True):
        assert float(v @ want[fid]) > 0.999
    assert e.conn.execute("SELECT COUNT(DISTINCT emb_shard) FROM faces").fetchone()[0] >= 3
    e.face_store.close()
