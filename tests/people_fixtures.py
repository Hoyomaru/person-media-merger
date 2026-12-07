"""Test helpers for stage 1b: a small database with made-up face features (no media, no models)."""
from __future__ import annotations

from pathlib import Path

import numpy as np

from pmm.analysis.store import FeatureStore
from tests.test_move import Env

DIM = 512


def person_vec(seed: int, noise: float = 0.6, rng: np.random.Generator | None = None) -> np.ndarray:
    """A unit vector near the centre of made-up person `seed`; the same seed is the same person. `noise` is the
    length of the random step from the centre (0.6: two faces of one person are about 0.7 alike, two people about 0)."""
    centre = np.random.default_rng(10_000 + seed).standard_normal(DIM)
    centre /= np.linalg.norm(centre)
    r = rng if rng is not None else np.random.default_rng()
    step = r.standard_normal(DIM)
    v = centre + noise * step / np.linalg.norm(step)
    return (v / np.linalg.norm(v)).astype(np.float32)


class PeopleEnv(Env):
    """Env plus a writable face feature store; add_media() records an analysed file with its faces."""

    def __init__(self, tmp_path: Path):
        super().__init__(tmp_path)
        self.face_dir = Path(self.settings.data_dir) / "features" / "face"
        self.face_store = FeatureStore(self.conn, self.face_dir, "face", DIM)
        self.rng = np.random.default_rng(1)
        self._n = 0

    def vec(self, seed: int, noise: float = 0.6) -> np.ndarray:
        return person_vec(seed, noise, self.rng)

    def add_media(self, root: str, rel: str, kind: str = "image", faces: list[np.ndarray] | None = None,
                  det: float = 0.9, px: float = 100.0, yaw: float | None = 0.0, blur: float | None = 100.0,
                  video_id: int | None = None) -> int:
        """One analysed image or video; each vector in `faces` becomes a face on its own frame."""
        self._n += 1
        fid = self.conn.execute(
            "INSERT INTO files(root, rel_path, kind, size, fp, analysis_state) VALUES (?,?,?,?,?, 'done')",
            (root, rel, kind, 1000 + self._n, f"fp{self._n}"),
        ).lastrowid
        for i, v in enumerate(faces or []):
            self.add_face(fid, v, idx=i, det=det, px=px, yaw=yaw, blur=blur)
        self.conn.commit()
        return fid

    def add_face(self, file_id: int, v: np.ndarray, idx: int = 0, det: float = 0.9, px: float = 100.0,
                 yaw: float | None = 0.0, blur: float | None = 100.0) -> int:
        self.conn.execute("INSERT OR IGNORE INTO frames(file_id, idx, pts) VALUES (?,?,?)", (file_id, idx, float(idx) * 5))
        frame = self.conn.execute("SELECT id FROM frames WHERE file_id=? AND idx=?", (file_id, idx)).fetchone()[0]
        (shard, row), = self.face_store.append(np.asarray(v, np.float32)[None, :])
        self.face_store.commit()
        face = self.conn.execute(
            "INSERT INTO faces(file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll,"
            " emb_shard, emb_row) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (file_id, frame, 10.0, 10.0, 10.0 + px, 10.0 + px, det, px, blur, yaw, 0.0, 0.0, shard, row),
        ).lastrowid
        self.conn.commit()
        return face

    def folder(self, root: str, rel_dir: str, seeds: list[int | None], kind: str = "image") -> list[int]:
        """One file per seed in root\\rel_dir; None makes a file without a face."""
        out = []
        for i, s in enumerate(seeds):
            faces = [] if s is None else [self.vec(s)]
            out.append(self.add_media(root, f"{rel_dir}\\f{i}.jpg" if rel_dir else f"f{i}.jpg", kind, faces))
        return out
