"""Test helpers for scene features: a dino FeatureStore on a StructureEnv, frames with chosen scene vectors."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from pmm.analysis.store import FeatureStore
from tests.structure_fixtures import StructureEnv

DINO = 384


def make_env(tmp_path) -> StructureEnv:
    e = StructureEnv(tmp_path)
    e.dino_store = FeatureStore(e.conn, Path(e.settings.data_dir) / "features" / "dino", "dino", DINO)
    return e


def unit(seed: int) -> np.ndarray:
    v = np.random.default_rng(1000 + seed).standard_normal(DINO)
    return (v / np.linalg.norm(v)).astype(np.float32)


def add_scene(env, file_id: int, vec: np.ndarray, idx: int = 0) -> None:
    """A frame of `file_id` (made if missing) with this scene feature."""
    env.conn.execute("INSERT OR IGNORE INTO frames(file_id, idx, pts) VALUES (?,?,?)", (file_id, idx, float(idx)))
    (shard, row), = env.dino_store.append(np.asarray(vec, np.float32)[None, :])
    env.dino_store.commit()
    env.conn.execute("UPDATE frames SET dino_shard=?, dino_row=? WHERE file_id=? AND idx=?", (shard, row, file_id, idx))
    env.conn.commit()


def alike(base: np.ndarray, sim: float, seed: int) -> np.ndarray:
    """A unit vector `sim` alike to the unit vector `base`."""
    w = np.random.default_rng(seed).standard_normal(DINO)
    w -= (w @ base) * base
    w /= np.linalg.norm(w)
    return (sim * base + np.sqrt(1 - sim * sim) * w).astype(np.float32)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    yield e
    e.dino_store.close()
    e.face_store.close()
