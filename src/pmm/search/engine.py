"""The search behind the search screen (spec 1c-3 3.2). Lives inside `pmm serve`.

The face model (the same InsightFace model as `pmm analyze`) is loaded by the first search, on the GPU unless the
settings say no, the GPU cannot be used, or `pmm analyze` holds the face store's writer lock (then on the CPU).
tick() (every 30 s from the web server) lets the model go after `[search] idle_unload_s` without a search, and at
once when it sits on the GPU while `pmm analyze` has started, so the two never fight over the GPU's memory.

Nothing of the given file is kept: the caller deletes it after search() returns, and nothing is written to the
database. The NAS is never read: the given file is compared with the database and the stored face features only.
"""
from __future__ import annotations

import base64
import os
import threading
import time
from pathlib import Path
from collections.abc import Callable

import cv2
import numpy as np
from PIL import Image, ImageOps

from pmm.analysis.features import face_quality, phash64
from pmm.analysis.pipeline import _downscale
from pmm.analysis.store import FeatureStore, _try_lock, _unlock
from pmm.config import Settings
from pmm.fs.fingerprint import full_hash, video_fp
from pmm.media.frames import iter_keyframes, probe_video, sample_times
from pmm.people.cluster import group_faces
from pmm.people.source import FACE_DIM
from pmm.search.index import Candidate, SearchIndex

TICK_S = 30  # how often the web server calls tick()
REPS_PER_PERSON = 5  # a video's faces per person used for the search (best quality first)


class SearchError(RuntimeError):
    """str() is shown on the screen."""


def writer_locked(face_dir: Path) -> bool:
    """True while another process (pmm analyze) holds the face store's writer lock. Taken and let go at once."""
    path = Path(face_dir) / ".writer.lock"
    if not path.exists():
        return False
    try:
        with open(path, "a+b") as f:
            if _try_lock(f):
                _unlock(f)
                return False
            return True
    except OSError:
        return True


def _jpeg_b64(rgb: np.ndarray, bbox) -> str:
    h, w = rgb.shape[:2]
    x1, y1, x2, y2 = bbox
    pad = 0.2 * max(x2 - x1, y2 - y1)
    x1, y1 = max(0, int(x1 - pad)), max(0, int(y1 - pad))
    x2, y2 = min(w, int(x2 + pad)), min(h, int(y2 + pad))
    crop = rgb[y1:y2, x1:x2] if x2 > x1 and y2 > y1 else rgb
    crop = cv2.resize(crop, (128, 128), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(crop, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""


def _load_face_model(*args, **kwargs):
    # onnxruntime costs ~0.1 s to import; load it only when a search first needs the model
    from pmm.analysis.models import load_face_model

    return load_face_model(*args, **kwargs)


class SearchEngine:
    def __init__(self, settings: Settings, conn_factory: Callable, model_loader: Callable | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.settings = settings
        self.conn_factory = conn_factory
        self.model_loader = model_loader or _load_face_model
        self.clock = clock
        self.face_dir = Path(settings.data_dir) / "features" / "face"
        self.siglip_dir = Path(settings.data_dir) / "features" / "siglip"
        self._lock = threading.Lock()  # one search (and one load) at a time
        self._model = None
        self._device: str | None = None
        self._state = "none"
        self._error: str | None = None
        self._last = clock()
        self._index: SearchIndex | None = None
        self._phash: tuple | None = None  # (MAX(frames.id), file ids, phashes)
        self._gpu_failed = False  # the GPU did not work: not tried again until the model is let go when idle

    # ------------------------------------------------------------------ model

    def gpu_busy(self) -> bool:
        """pmm analyze (face store) or pmm tags (siglip store) holds the GPU."""
        return writer_locked(self.face_dir) or writer_locked(self.siglip_dir)

    def status(self) -> dict:
        return {"model": self._state, "error": self._error}

    def _load_model(self) -> None:
        self._state = "loading"
        tried: list[str] = []
        use_gpu = self.settings.search.use_gpu and not self.gpu_busy()
        for gpu in ([True, False] if use_gpu and not self._gpu_failed else [False]):
            try:
                self._model = self.model_loader(self.settings.models_dir, gpu=gpu)
            except Exception as e:  # noqa: BLE001 - any failure: try the CPU, then report
                tried.append(f"{'GPU' if gpu else 'CPU'}: {type(e).__name__}: {e}")
                self._gpu_failed = self._gpu_failed or gpu
                continue
            self._device = "gpu" if gpu else "cpu"
            self._state = self._device
            self._error = None
            return
        self._model, self._device, self._state = None, None, "none"
        self._error = "顔のモデルを読み込めません（" + "／".join(tried) + "）。モデルの置き場所（data_dir の models）を確かめてください"
        raise SearchError(self._error)

    def _unload(self) -> None:
        self._model, self._device, self._state = None, None, "none"

    def tick(self) -> None:
        """Called every TICK_S seconds: let the model go when idle, or when it is on the GPU and analyze runs."""
        if not self._lock.acquire(blocking=False):
            return  # a search is running: it is not idle
        try:
            if self._model is None:
                return
            if self.clock() - self._last >= self.settings.search.idle_unload_s:
                self._unload()
                self._gpu_failed = False  # the next search may try the GPU again
            elif self._device == "gpu" and self.gpu_busy():
                self._unload()
        finally:
            self._lock.release()

    # ------------------------------------------------------------------ index

    def _current_index(self, conn) -> SearchIndex:
        idx = self._index
        if idx is None or idx.stale(conn):
            store = FeatureStore(conn, self.face_dir, "face", FACE_DIM, read_only=True) if self.face_dir.exists() else None
            new = SearchIndex.load(conn, store, self.settings)  # made first, then put in place
            self._index = idx = new
        return idx

    # ------------------------------------------------------------------ search

    def _frames(self, path: Path, kind: str) -> list[tuple[np.ndarray, float]]:
        """(downscaled frame, scale back to the original size), as pmm analyze sees them."""
        if kind == "image":
            with Image.open(path) as im:
                rgb = np.asarray(ImageOps.exif_transpose(im).convert("RGB"))
            return [_downscale(rgb)]
        an = self.settings.analysis
        info = probe_video(str(path))
        _, times = sample_times(info.duration, an.frame_interval_s, an.max_frames_per_video)
        return [_downscale(rgb) for _, rgb in iter_keyframes(str(path), times)]

    def _detect(self, rgb: np.ndarray):
        """The model's faces; on the GPU a failure (e.g. out of memory once analyze has the GPU) moves the model
        to the CPU and tries once more there."""
        try:
            return self._model.detect(rgb)
        except Exception as e:
            if self._device != "gpu":
                raise SearchError(f"顔を探せませんでした（{type(e).__name__}）") from e
        self._gpu_failed = True
        self._unload()
        self._load_on_cpu()
        try:
            return self._model.detect(rgb)
        except Exception as e:
            raise SearchError(f"顔を探せませんでした（{type(e).__name__}）") from e

    def _load_on_cpu(self) -> None:
        self._state = "loading"
        try:
            self._model = self.model_loader(self.settings.models_dir, gpu=False)
        except Exception as e:
            self._unload()
            self._error = f"顔のモデルを CPU で読み込めません（{type(e).__name__}: {e}）"
            raise SearchError(self._error) from e
        self._device = self._state = "cpu"

    def _faces(self, frames: list[tuple[np.ndarray, float]]) -> list[dict]:
        ps = self.settings.people
        found, passed = [], []
        for i, (rgb, scale) in enumerate(frames):
            for f in self._detect(rgb):
                px, blur = face_quality(rgb, f.bbox)
                px *= scale  # in the original's pixels, like the face_px pmm analyze stores
                item = {"frame": i, "bbox": tuple(float(v) for v in f.bbox), "vec": f.embedding,
                        "quality": f.det_score * min(px, 160.0) / 160.0, "area": px * px}
                found.append(item)
                yaw = f.pose[1]
                if (f.det_score >= ps.min_det_score and px >= ps.min_face_px and abs(yaw) <= ps.max_abs_yaw
                        and blur >= ps.min_blur):
                    passed.append(item)
        return passed or found  # faces below the 1b floors are still searched rather than "no face"

    def _same(self, conn, path: Path, kind: str, frames: list[tuple[np.ndarray, float]]) -> list[dict]:
        out: list[dict] = []
        seen: set[int] = set()
        if kind == "image":
            h = full_hash(str(path))
            rows = conn.execute("SELECT id, root, rel_path FROM files WHERE present=1 AND (full_hash=? OR fp=?)"
                                " ORDER BY id", (h, h)).fetchall()
        else:
            an = self.settings.analysis
            fp = video_fp(str(path), os.path.getsize(path), an.video_fp_points, an.video_fp_chunk_bytes)
            rows = conn.execute("SELECT id, root, rel_path FROM files WHERE present=1 AND fp=? ORDER BY id",
                                (fp,)).fetchall()
        for r in rows:
            seen.add(r[0])
            out.append({"file_id": r[0], "root": r[1], "rel_path": r[2], "how": "same"})
        if kind == "image" and frames:
            ids, codes = self._phashes(conn)
            q = np.array([phash64(frames[0][0])], np.int64).view(np.uint64)[0]
            near = ids[np.bitwise_count(codes ^ q) <= self.settings.dup.image_phash_max_distance].tolist()
            near = [f for f in near if f not in seen]
            for i in range(0, len(near), 900):
                chunk = near[i:i + 900]
                for fid, root, rel in conn.execute(
                        f"SELECT id, root, rel_path FROM files WHERE present=1 AND id IN ({','.join('?' * len(chunk))})"
                        " ORDER BY id", chunk):
                    out.append({"file_id": fid, "root": root, "rel_path": rel, "how": "visual"})
        return out

    def _phashes(self, conn) -> tuple[np.ndarray, np.ndarray]:
        """(file ids, phashes as uint64) of every analysed image, read again only when frames were added."""
        key = conn.execute("SELECT MAX(id) FROM frames").fetchone()[0]
        if self._phash is None or self._phash[0] != key:
            rows = conn.execute(
                "SELECT f.id, fr.phash FROM files f JOIN frames fr ON fr.file_id=f.id AND fr.idx=0"
                " WHERE f.kind='image' AND fr.phash IS NOT NULL ORDER BY f.id").fetchall()
            ids = np.array([r[0] for r in rows], np.int64)
            codes = np.array([r[1] for r in rows], np.int64).view(np.uint64)
            self._phash = (key, ids, codes)
        return self._phash[1], self._phash[2]

    def search(self, path: Path, kind: str) -> dict:
        """kind: "image" or "video". Returns the faces found (biggest first; a video: one per person), the
        candidates per face group, the files that are the same, and where the model ran."""
        with self._lock:
            self._last = self.clock()
            if self._model is None:
                self._load_model()
            elif self._device == "gpu" and self.gpu_busy():
                self._unload()
                self._load_model()
            elif (self._device == "cpu" and self.settings.search.use_gpu and not self._gpu_failed
                  and not self.gpu_busy()):  # on the CPU only because analyze ran: back to the GPU
                self._unload()
                self._load_model()
            try:
                frames = self._frames(Path(path), kind)
            except Exception as e:
                raise SearchError(f"ファイルを読めません（{type(e).__name__}）。画像か動画のファイルか確かめてください") from e
            faces = self._faces(frames)
            groups: list[list[dict]] = []
            if kind == "video" and faces:
                labels = group_faces(np.stack([f["vec"] for f in faces]), self.settings.people.cluster_sim)
                for lab in np.unique(labels):
                    members = sorted((faces[i] for i in np.flatnonzero(labels == lab)), key=lambda f: -f["quality"])
                    groups.append(members[:REPS_PER_PERSON])
            else:
                groups = [[f] for f in faces]
            groups.sort(key=lambda g: -max(f["area"] for f in g))
            conn = self.conn_factory()
            try:
                idx = self._current_index(conn)
                same = self._same(conn, Path(path), kind, frames)
            finally:
                conn.close()
            ss, floor = self.settings.search, self.settings.people.review_threshold
            out_faces, cands = [], {}
            for g, members in enumerate(groups):
                shown = members[0]
                out_faces.append({"bbox": list(shown["bbox"]), "group": g,
                                  "crop_jpeg_b64": _jpeg_b64(frames[shown["frame"]][0], shown["bbox"])})
                cands[g] = idx.query(np.stack([m["vec"] for m in members]), ss.top_k, floor)
            self._last = self.clock()
            return {"faces": out_faces, "candidates": cands, "same": same, "device": self._device}


__all__ = ["Candidate", "SearchEngine", "SearchError", "TICK_S", "writer_locked"]
