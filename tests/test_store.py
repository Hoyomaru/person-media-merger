from __future__ import annotations

import sqlite3

import numpy as np
import pytest

from pmm.analysis.store import FeatureStore
from pmm.db import open_db


@pytest.fixture
def conn(tmp_path):
    c = open_db(tmp_path / "pmm.sqlite")
    yield c
    c.close()


def _vecs(n, dim=4, start=0.0):
    return (np.arange(n * dim, dtype=np.float32).reshape(n, dim) + start) / 8.0


def _f16(v):
    return v.astype(np.float16).astype(np.float32)


def _shards(conn):
    return [tuple(r) for r in conn.execute("SELECT id, path, dim, committed_rows FROM feature_shards ORDER BY id")]


def test_store_append_get_roundtrip_fp16(conn, tmp_path):
    root = tmp_path / "features" / "dino"
    s = FeatureStore(conn, root, "dino", 4)
    v = _vecs(3)
    refs = s.append(v)
    s.commit()
    conn.commit()
    sid = refs[0][0]
    assert refs == [(sid, 0), (sid, 1), (sid, 2)]
    got = s.get(*refs[1])
    assert got.dtype == np.float32 and got.shape == (4,)
    np.testing.assert_array_equal(got, _f16(v)[1])
    shards = list(s.iter_shards())
    assert [(a, b.shape) for a, b in shards] == [(sid, (3, 4))]
    assert (root / f"{sid:05d}.f16").stat().st_size == 3 * 4 * 2
    assert _shards(conn) == [(sid, f"{sid:05d}.f16", 4, 3)]


def test_store_accepts_float16_input(conn, tmp_path):
    s = FeatureStore(conn, tmp_path / "face", "face", 4)
    refs = s.append(_vecs(2).astype(np.float16))
    s.commit()
    np.testing.assert_array_equal(s.get(*refs[0]), _vecs(2)[0])


def test_store_rejects_bad_shape_and_dtype(conn, tmp_path):
    s = FeatureStore(conn, tmp_path / "dino", "dino", 4)
    with pytest.raises(ValueError):
        s.append(np.zeros((2, 5), np.float32))
    with pytest.raises(ValueError):
        s.append(np.zeros(4, np.float32))
    with pytest.raises(ValueError):
        s.append(np.zeros((2, 4), np.int32))
    with pytest.raises(ValueError):
        FeatureStore(conn, tmp_path / "dino", "dino", 0)


def test_store_truncates_uncommitted_tail(conn, tmp_path):
    root = tmp_path / "dino"
    s = FeatureStore(conn, root, "dino", 4)
    s.append(_vecs(2))
    s.commit()
    conn.commit()
    s.append(_vecs(3, start=100))  # written, never committed (crash)
    sid = _shards(conn)[0][0]
    assert (root / f"{sid:05d}.f16").stat().st_size == 5 * 8
    s.close()  # the crashed process is gone
    s2 = FeatureStore(conn, root, "dino", 4)
    assert (root / f"{sid:05d}.f16").stat().st_size == 2 * 8
    assert sum(a.shape[0] for _, a in s2.iter_shards()) == 2
    with pytest.raises(IndexError):
        s2.get(sid, 2)
    # new appends continue right after the committed rows
    assert s2.append(_vecs(1)) == [(sid, 2)]


def test_store_rolls_to_new_shard(conn, tmp_path):
    root = tmp_path / "dino"
    s = FeatureStore(conn, root, "dino", 4, shard_rows=4)
    v = _vecs(6)
    refs = s.append(v)
    s.commit()
    conn.commit()
    a, b = refs[0][0], refs[4][0]
    assert a != b
    assert refs == [(a, 0), (a, 1), (a, 2), (a, 3), (b, 0), (b, 1)]
    assert [(sid, arr.shape) for sid, arr in s.iter_shards()] == [(a, (4, 4)), (b, (2, 4))]
    np.testing.assert_array_equal(s.get(b, 1), _f16(v)[5])
    assert [(r[0], r[3]) for r in _shards(conn)] == [(a, 4), (b, 2)]
    s.close()
    # a reopened store keeps filling the partial last shard, then rolls again
    s2 = FeatureStore(conn, root, "dino", 4, shard_rows=4)
    assert s2.append(_vecs(3)) == [(b, 2), (b, 3), (b + 1, 0)]


def test_store_get_uncommitted_raises(conn, tmp_path):
    s = FeatureStore(conn, tmp_path / "dino", "dino", 4)
    [(sid, row)] = s.append(_vecs(1))
    with pytest.raises(IndexError):
        s.get(sid, row)
    s.commit()
    s.get(sid, row)
    with pytest.raises(IndexError):
        s.get(sid, 1)
    with pytest.raises(IndexError):
        s.get(sid, -1)
    with pytest.raises(IndexError):
        s.get(sid + 99, 0)


def test_store_discard_after_rolled_back_transaction(conn, tmp_path):
    root = tmp_path / "dino"
    s = FeatureStore(conn, root, "dino", 4, shard_rows=4)
    s.append(_vecs(2))
    s.commit()
    conn.commit()
    sid = _shards(conn)[0][0]
    s.append(_vecs(5, start=50))  # fills the shard and creates a second one
    s.commit()
    conn.rollback()  # the file's transaction failed
    s.discard()
    assert [(r[0], r[3]) for r in _shards(conn)] == [(sid, 2)]
    assert (root / f"{sid:05d}.f16").stat().st_size == 2 * 8
    assert sum(a.shape[0] for _, a in s.iter_shards()) == 2
    new_row = _vecs(1, start=7)
    assert s.append(new_row) == [(sid, 2)]
    s.commit()
    conn.commit()
    np.testing.assert_array_equal(s.get(sid, 2), _f16(new_row)[0])


def test_store_reopen_after_rolled_back_new_shard_does_not_reuse_orphan_bytes(conn, tmp_path):
    root = tmp_path / "dino"
    s = FeatureStore(conn, root, "dino", 4, shard_rows=4)
    s.append(_vecs(1))
    s.commit()
    conn.commit()
    first = _shards(conn)[0][0]
    s.append(_vecs(5, start=100))  # rolls into a new shard inside an uncommitted transaction
    s.commit()
    orphan = max(p.name for p in root.glob("*.f16"))
    assert orphan != f"{first:05d}.f16" and (root / orphan).stat().st_size > 0
    conn.rollback()
    s.close()
    s2 = FeatureStore(conn, root, "dino", 4, shard_rows=4)  # as after a crash
    assert (root / orphan).stat().st_size == 0
    v = _vecs(4, start=-3)
    refs = s2.append(v)  # 3 fill the first shard, 1 starts the re-created shard
    s2.commit()
    conn.commit()
    new = refs[-1][0]
    assert new == int(orphan.split(".")[0])  # same id is reused...
    arrs = dict(s2.iter_shards())
    assert arrs[new].shape == (1, 4)  # ...but holds only the new row, not stale orphan bytes
    np.testing.assert_array_equal(arrs[new][0], _f16(v)[3])


def test_store_kinds_are_independent(conn, tmp_path):
    a = FeatureStore(conn, tmp_path / "dino", "dino", 4)
    b = FeatureStore(conn, tmp_path / "face", "face", 2)
    a.append(_vecs(2))
    b.append(_vecs(3, dim=2))
    a.commit()
    b.commit()
    conn.commit()
    a.close()
    b.close()
    a2 = FeatureStore(conn, tmp_path / "dino", "dino", 4)
    b2 = FeatureStore(conn, tmp_path / "face", "face", 2)
    assert sum(x.shape[0] for _, x in a2.iter_shards()) == 2
    assert sum(x.shape[0] for _, x in b2.iter_shards()) == 3
    a2.close()
    with pytest.raises(ValueError):
        FeatureStore(conn, tmp_path / "dino", "dino", 8)


def test_store_missing_committed_file_is_an_error(conn, tmp_path):
    root = tmp_path / "dino"
    s = FeatureStore(conn, root, "dino", 4)
    [(sid, _)] = s.append(_vecs(1))
    s.commit()
    conn.commit()
    s.close()
    (root / f"{sid:05d}.f16").unlink()
    with pytest.raises(RuntimeError):
        FeatureStore(conn, root, "dino", 4)


def test_store_root_dir_name_must_equal_kind(conn, tmp_path):
    with pytest.raises(ValueError):
        FeatureStore(conn, tmp_path / "shared", "dino", 4)


def test_store_second_writer_raises_until_first_closes(conn, tmp_path):
    root = tmp_path / "dino"
    with FeatureStore(conn, root, "dino", 4) as s:
        s.append(_vecs(2))
        with pytest.raises(RuntimeError, match="in use by another writer"):
            FeatureStore(conn, root, "dino", 4)
        assert (root / f"{_shards(conn)[0][0]:05d}.f16").stat().st_size == 2 * 8  # untouched
    FeatureStore(conn, root, "dino", 4).close()  # lock released


def test_store_read_only_does_not_touch_files_and_sees_committed_only(conn, tmp_path):
    root = tmp_path / "dino"
    db = tmp_path / "pmm.sqlite"
    w = FeatureStore(conn, root, "dino", 4, shard_rows=4)
    w.append(_vecs(2))
    w.commit()
    conn.commit()
    sid = _shards(conn)[0][0]
    w.append(_vecs(5, start=100))  # uncommitted: tail rows plus a new shard file
    before = {p.name: p.read_bytes() for p in root.glob("*.f16")}
    assert len(before) == 2
    rconn = sqlite3.connect(db)  # plain reader: open_db would try to write the schema
    try:
        r = FeatureStore(rconn, root, "dino", 4, read_only=True)
        assert {p.name: p.read_bytes() for p in root.glob("*.f16")} == before
        assert [(i, a.shape) for i, a in r.iter_shards()] == [(sid, (2, 4))]
        with pytest.raises(IndexError):
            r.get(sid, 2)
        with pytest.raises(RuntimeError):
            r.append(_vecs(1))
        with pytest.raises(RuntimeError):
            r.commit()
        # writer commits; the reader sees the new rows without reopening
        w.commit()
        conn.commit()
        assert [(i, a.shape[0]) for i, a in r.iter_shards()] == [(sid, 4), (sid + 1, 3)]
        np.testing.assert_array_equal(r.get(sid, 3), _f16(_vecs(5, start=100))[1])
    finally:
        rconn.close()
    w.close()


def test_store_commit_after_unreset_rollback_raises(conn, tmp_path):
    s = FeatureStore(conn, tmp_path / "dino", "dino", 4)
    s.append(_vecs(1))
    conn.rollback()  # shard row gone; discard() forgotten
    with pytest.raises(RuntimeError):
        s.commit()


def test_store_rows_reads_only_the_asked_rows(conn, tmp_path):
    root = tmp_path / "face"
    s = FeatureStore(conn, root, "face", 4)
    v = _vecs(5)
    refs = s.append(v)
    s.commit()
    conn.commit()
    ro = FeatureStore(conn, root, "face", 4, read_only=True)
    got, found = ro.rows(refs[0][0], [3, 7, 1])
    np.testing.assert_array_equal(got[[0, 2]], _f16(v)[[3, 1]])
    assert found.tolist() == [True, False, True]  # row 7 is past the committed rows
    assert not got[1].any()
    s.close()


def test_store_gather_reads_places_across_shards_in_the_asked_order(conn, tmp_path):
    root = tmp_path / "face"
    s = FeatureStore(conn, root, "face", 4, shard_rows=3)
    v = _vecs(5)
    refs = s.append(v)  # rows 0-2 in one shard, 3-4 in the next
    s.commit()
    conn.commit()
    assert refs[0][0] != refs[3][0]
    ro = FeatureStore(conn, root, "face", 4, read_only=True)
    got, found = ro.gather([refs[4], refs[0], (refs[3][0], 9), refs[2]])
    assert found.tolist() == [True, True, False, True]
    np.testing.assert_array_equal(got[[0, 1, 3]], _f16(v)[[4, 0, 2]])
    assert not got[2].any()
    empty, none = ro.gather([])
    assert empty.shape == (0, 4) and none.shape == (0,)
    s.close()


def test_store_writer_waits_a_moment_for_a_brief_lock(conn, tmp_path):
    """The search screen's lock probe holds the lock for an instant: a writer opening then still starts."""
    import threading

    from pmm.analysis.store import _try_lock, _unlock

    root = tmp_path / "dino"
    root.mkdir()
    f = open(root / ".writer.lock", "a+b")
    assert _try_lock(f)

    def let_go():
        _unlock(f)
        f.close()

    threading.Timer(0.15, let_go).start()
    FeatureStore(conn, root, "dino", 4).close()


def test_store_siglip_kind(conn, tmp_path):
    s = FeatureStore(conn, tmp_path / "siglip", "siglip", 768)
    s.close()
    with pytest.raises(ValueError):
        FeatureStore(conn, tmp_path / "other", "siglip", 768)
