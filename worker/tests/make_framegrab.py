"""Made-up files with made-up DINOv3 vectors written straight into the DB and the feature store (no pictures, no
videos, no models), for the frame-grab tests. Each image's likeness to a frame is set exactly: the image is the frame
turned by a known angle away from it."""

import math
from pathlib import Path

import numpy as np
from pmm_worker import db
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.dims import KIND_DIMS

DIM = KIND_DIMS["dinov3"]
ROOT = "R"


class Made:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.conn = db.open_db(data_dir)
        self.store = FeatureStore(self.conn, data_dir / "features" / "dinov3", "dinov3", DIM)
        self.rng = np.random.default_rng(3)
        self.frames: dict[str, list[np.ndarray]] = {}
        self.ids: dict[str, int] = {}

    def file(self, name: str, kind: str, fp: str | None, present: int = 1) -> int:
        fid = self.conn.execute(
            "INSERT INTO files (root, rel_path, kind, fp, present, analysis_state) VALUES (?, ?, ?, ?, ?, 'done')",
            (ROOT, name, kind, fp, present),
        ).lastrowid
        self.ids[name] = fid
        return fid

    def frame(self, fid: int, idx: int, vec: np.ndarray | None) -> None:
        frame = self.conn.execute(
            "INSERT INTO frames (file_id, idx, pts) VALUES (?, ?, ?)", (fid, idx, 5.0 * idx + 2.5)
        ).lastrowid
        if vec is not None:
            ((shard, row),) = self.store.append(vec[None].astype(np.float32))
            self.conn.execute("INSERT INTO frame_vecs VALUES (?, 'dinov3', ?, ?)", (frame, shard, row))

    def unit(self) -> np.ndarray:
        v = self.rng.standard_normal(DIM)
        return v / np.linalg.norm(v)

    def video(self, name: str, n: int = 5, same_as: str | None = None, vectors: bool = True, present: int = 1) -> None:
        fid = self.file(name, "video", f"fp-{same_as or name}", present)
        self.frames[name] = self.frames[same_as] if same_as else [self.unit() for _ in range(n)]
        for i, v in enumerate(self.frames[name]):
            self.frame(fid, i, v if vectors else None)

    def image(self, name: str, near: tuple[str, int, float] | None = None, vector: bool = True) -> int:
        """An image as alike as near[2] to frame near[1] of video near[0] (else like nothing)."""
        fid = self.file(name, "image", f"fp-{name}")
        if near is None:
            vec = self.unit()
        else:
            f = self.frames[near[0]][near[1]]
            n = self.unit()
            n -= (n @ f) * f
            n /= np.linalg.norm(n)
            vec = near[2] * f + math.sqrt(1 - near[2] ** 2) * n
        self.frame(fid, 0, vec if vector else None)
        return fid

    def match(self, image: str, video: str, status: str = "open") -> None:
        self.conn.execute(
            "INSERT INTO framegrab_matches (image_id, video_id, pts, status) VALUES (?, ?, 0, ?)",
            (self.ids[image], self.ids[video], status),
        )

    def checked(self, image: str, kind: str, fp: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO framegrab_checked (image_id, fp, checked_at, matched, kind) VALUES (?, ?, 't', 0, ?)",
            (self.ids[image], fp or f"fp-{image}", kind),
        )

    def done(self) -> None:
        self.store.commit()
        self.store.close()
        self.conn.commit()
