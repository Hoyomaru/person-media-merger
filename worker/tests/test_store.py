"""analysis/store.py's reading of many vectors at once, and what people/faces.py does with them."""

import tracemalloc

import numpy as np
import pytest
from pmm_worker import db
from pmm_worker.analysis import store as store_module
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.people import faces
from pmm_worker.people.faces import found_rows, unit_rows

KIND, DIM = "dinov3", 768


@pytest.fixture
def conn(tmp_path):
    c = db.create_db(tmp_path / db.DB_NAME)
    yield c
    c.close()


def fill(conn, root, vecs, shard_rows):
    """The vectors written as analyze does; their places, and the store to read."""
    with FeatureStore(conn, root / KIND, KIND, DIM, shard_rows=shard_rows) as store:
        conn.execute("BEGIN")
        places = store.append(vecs)
        store.commit()
        conn.execute("COMMIT")
    return places, FeatureStore(conn, root / KIND, KIND, DIM, read_only=True)


def test_vectors_of_several_shards_come_back_in_the_order_asked(tmp_path, conn, monkeypatch):
    monkeypatch.setattr(store_module, "BLOCK_ROWS", 3)
    vecs = np.random.default_rng(1).normal(size=(25, DIM)).astype(np.float16)
    places, store = fill(conn, tmp_path, vecs, shard_rows=10)
    assert len({shard for shard, _ in places}) == 3
    order = np.random.default_rng(2).permutation(25)
    nowhere = [(places[0][0], 10), (places[0][0], -1), (99, 0)]
    got, found = store.gather([places[i] for i in order] + nowhere)
    assert got.dtype == np.float32 and found.tolist() == [True] * 25 + [False] * 3
    np.testing.assert_array_equal(got[:25], vecs[order].astype(np.float32))
    assert not got[25:].any()
    one, there = store.rows(places[0][0], [4, 12])
    np.testing.assert_array_equal(one[0], vecs[4].astype(np.float32))
    assert there.tolist() == [True, False]
    none, there = store.gather([])
    assert none.shape == (0, DIM) and there.shape == (0,)


def test_unit_rows_scales_every_block(monkeypatch):
    monkeypatch.setattr(faces, "BLOCK_ROWS", 4)
    vecs = np.random.default_rng(3).normal(size=(11, DIM)).astype(np.float32)
    vecs[5] = 0
    want = vecs / np.where(np.arange(11) == 5, 1, np.linalg.norm(vecs, axis=1))[:, None]
    got = unit_rows(vecs)
    assert got is vecs
    np.testing.assert_allclose(got, want, rtol=1e-6)


def test_all_the_vectors_are_read_without_a_second_copy(tmp_path, conn):
    """Of a large library they are gigabytes: frame grabs, candidates and scenes read them all."""
    vecs = np.random.default_rng(4).normal(size=(40_000, DIM)).astype(np.float16)
    places, store = fill(conn, tmp_path, vecs, shard_rows=262_144)
    tracemalloc.start()
    try:
        got, found = store.gather(iter(places))
        got = unit_rows(found_rows(got, found))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(got) == len(vecs)
    assert peak < 1.6 * got.nbytes, f"{peak / got.nbytes:.2f} times the vectors"
