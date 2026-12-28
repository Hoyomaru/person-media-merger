"""`serve` (design doc 4.5): stays running and answers the app's requests on stdin, one JSON object a line.

A request is `{"id": 7, "method": "...", "params": {...}}`; each gets one `reply` line on stdout with the same id and
either a `result` or an `error` (`{"message": <Japanese>}`). A request that fails never ends the worker.

- `extract_faces` (`path`: a picture or a video): the faces in it, biggest first, each with a small JPEG of it. The
  vectors stay here under the returned `handle` (the last HANDLES_KEPT are kept). A video gives one face per person
  seen in it: its faces are grouped (`[people] cluster_sim`) and up to FACES_PER_GROUP of each group, best first, are
  searched with. Faces below the `[faces]` floor are searched with only when no face passes it.
- `search` (`handle`, `face_idx`, `top_k`, `floor`): the persons and the files whose faces are most like the chosen
  face: each person's (file's) score is its most alike face, `n_matched` the person's faces at least `floor` alike
  among the NEIGHBOURS nearest of each face searched with, `face_id` the most alike face.
- `same_content` (`path`): the files of the same content (a picture by the hash of its whole bytes, as its `fp` or
  `full_hash`; a video by its `fp`).
- `status`: where the model is (`gpu`, `cpu` or `unloaded`) and how big the index is and from which data_version.
- `shutdown`: the reply, then the end. So do the end of stdin and `{"t": "cancel"}`.

The face models are InsightFace's (they find the faces) and KPRPE (`meta.face_model`: their vectors), loaded by the first
request that needs them: on the GPU, else on the CPU (also when the GPU fails while finding faces; it is tried again
once the models were let go). They are let go after IDLE_UNLOAD_S without a request. The app stops `serve` before a
GPU command starts (design doc 4.5), so the two never share the GPU. The index goes with the models: it is 2 KB a face
(1 GB for 500,000), and the app keeps this process as long as it is open.

The index is every face (past the floor) of the analysed files, with the vectors of `meta.face_model`; a file of a
person's folders counts for that person as match-people has it. It is made by the first search and made again when
the face model, or the faces and files there are change; when only `meta.data_version` does (a move, a merge), just
whose the faces are is read again.

Nothing is written: not to the DB, not under data_dir. The given file is only read; the app copied it to a
temporary folder of its own and deletes it after the reply.
"""

import base64
import json
import queue
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from pmm_worker import db
from pmm_worker.config import Settings
from pmm_worker.protocol import Emitter

IDLE_UNLOAD_S = 600.0  # the models are let go after this long without a request
POLL_S = 1.0  # how often, without requests, it looks whether the models are idle
HANDLES_KEPT = 16
FACES_PER_GROUP = 5  # of a person seen in a video, the faces searched with (best quality first)
NEIGHBOURS = 1000  # nearest index faces looked at for each face searched with
TOP_K_MAX = 500
CROP_SIDE = 128
QUALITY_FULL_PX = 160.0  # as people.faces: a face's quality is its score, scaled down below this many pixels


class RequestError(Exception):
    """A request that cannot be answered; the message (Japanese) goes back to the app."""


@dataclass(frozen=True)
class Found:
    """One face the detector found and its vector (unit length, of the detector's face model)."""

    bbox: tuple[float, float, float, float]  # in the pixels of the picture given to the detector
    det_score: float
    yaw: float | None
    vec: np.ndarray


class Detector(Protocol):
    device: str  # "gpu" or "cpu"
    model: str  # the meta.face_model its vectors are of

    def faces(self, rgb: np.ndarray) -> list[Found]: ...


# (models_dir, face_model, gpu) -> a detector; raises when it cannot be loaded there
Loader = Callable[[Path, str, bool], Detector]


class _Models:
    """InsightFace finds the faces; their vectors are KPRPE's."""

    def __init__(self, face: Any, kprpe: Any, device: str, model: str):
        self._face, self._kprpe = face, kprpe
        self.device, self.model = device, model

    def faces(self, rgb: np.ndarray) -> list[Found]:
        raw = self._face.detect(rgb)
        if not raw:
            return []
        vecs = self._kprpe.embed([(rgb, f.kps) for f in raw])
        return [
            Found(f.bbox, f.det_score, f.pose[1], np.asarray(v, np.float32))
            for f, v in zip(raw, vecs, strict=True)
        ]


def load_models(models_dir: Path, face_model: str, gpu: bool) -> Detector:
    from pmm_worker.analysis import models  # onnxruntime: only once a request needs the models

    face = models.load_face_model(models_dir, gpu=gpu)
    kprpe = models.load_kprpe(models_dir, gpu=gpu)
    return _Models(face, kprpe, "gpu" if gpu else "cpu", face_model)


@dataclass(frozen=True)
class Index:
    key: tuple[Any, ...]  # what it was made from (_index_key)
    data_version: int
    face_ids: np.ndarray  # int64 [n]
    file_ids: np.ndarray  # int64 [n]
    persons: np.ndarray  # int64 [n], -1: the file is no person's
    vecs: np.ndarray  # float32 [n, dim], unit rows

    def __len__(self) -> int:
        return len(self.face_ids)


def index_again(old: Index, conn: sqlite3.Connection, settings: Settings, key: tuple[Any, ...]) -> Index:
    """`old`, after files were moved or persons merged (data_version alone went up): the faces and their vectors are the
    same, only whose they are is read again."""
    from pmm_worker.match_people import file_persons

    owners = file_persons(conn, settings)
    persons = np.array([owners.get(f, -1) for f in old.file_ids.tolist()], np.int64)
    return replace(old, key=key, data_version=int(key[0]), persons=persons)


def _index_key(conn: sqlite3.Connection) -> tuple[Any, ...]:
    """Changes whenever the index would: data_version (the app's changes), the face model, and the faces, their
    vectors and the files there are (analysis and scans do not raise data_version)."""
    return (
        _data_version(conn),
        db.face_model(conn),
        *conn.execute("SELECT COUNT(*), MAX(id) FROM faces").fetchone(),
        conn.execute("SELECT COUNT(*) FROM face_vecs").fetchone()[0],
        *conn.execute(
            "SELECT COUNT(*), TOTAL(id) FROM files WHERE present = 1 AND analysis_state = 'done'"
            " AND kind IN ('image', 'video')"
        ).fetchone(),
    )


def _data_version(conn: sqlite3.Connection) -> int:
    (v,) = conn.execute("SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'data_version'").fetchone()
    return int(v)


def build_index(conn: sqlite3.Connection, settings: Settings, data_dir: Path, key: tuple[Any, ...]) -> Index:
    from pmm_worker.match_people import file_persons
    from pmm_worker.people.faces import face_kind, load_faces, open_store

    owners = file_persons(conn, settings)
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM files WHERE present = 1 AND analysis_state = 'done' AND kind IN ('image', 'video')"
        )
    ]
    with open_store(conn, data_dir, face_kind(conn)) as store:
        faces = load_faces(conn, store, settings.faces, ids)
    persons = np.array([owners.get(f, -1) for f in faces.file_ids.tolist()], np.int64)
    return Index(key, int(key[0]), faces.face_ids, faces.file_ids, persons, faces.vecs)


def _unit(v: np.ndarray) -> np.ndarray:
    v = np.asarray(v, np.float32)
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.where(n > 0, n, 1.0)


def _crop_b64(rgb: np.ndarray, bbox: tuple[float, float, float, float]) -> str:
    """The face with a margin, as a square JPEG of CROP_SIDE (base64)."""
    import cv2

    h, w = rgb.shape[:2]
    x1, y1, x2, y2 = bbox
    pad = 0.2 * max(x2 - x1, y2 - y1)
    x1, y1 = max(0, int(x1 - pad)), max(0, int(y1 - pad))
    x2, y2 = min(w, int(x2 + pad)), min(h, int(y2 + pad))
    crop = rgb[y1:y2, x1:x2] if x2 > x1 and y2 > y1 else rgb
    crop = cv2.resize(np.ascontiguousarray(crop), (CROP_SIDE, CROP_SIDE), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", cv2.cvtColor(crop, cv2.COLOR_RGB2BGR), [cv2.IMWRITE_JPEG_QUALITY, 85])
    return base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""


@dataclass
class _Face:
    frame: int
    bbox: tuple[float, float, float, float]  # in the frame given to the detector
    scale: float  # original px = frame px * scale
    det_score: float
    quality: float
    area: float  # in original px
    vec: np.ndarray


@dataclass(frozen=True)
class _Handle:
    model: str
    groups: list[np.ndarray]  # per face of the reply: the vectors searched with


class Server:
    def __init__(
        self,
        conn: sqlite3.Connection,
        settings: Settings,
        data_dir: Path,
        loader: Loader = load_models,
        *,
        clock: Callable[[], float] = time.monotonic,
        idle_s: float = IDLE_UNLOAD_S,
    ):
        self.conn, self.settings, self.data_dir = conn, settings, data_dir
        self._loader, self._clock, self._idle_s = loader, clock, idle_s
        self._models: Detector | None = None
        self._gpu_failed = False  # not tried again until the models were let go
        self._last = clock()
        self._index: Index | None = None
        self._handles: dict[int, _Handle] = {}
        self._next_handle = 1
        self.requests = 0

    # ---------------------------------------------------------------- models

    @property
    def models_dir(self) -> Path:
        return self.settings.models.path(self.data_dir)

    def _load(self, model: str) -> Detector:
        tried: list[str] = []
        for gpu in [True, False] if not self._gpu_failed else [False]:
            try:
                self._models = self._loader(self.models_dir, model, gpu)
            except Exception as e:  # noqa: BLE001 - the GPU failing: the CPU, then report both
                traceback.print_exc()
                tried.append(f"{'GPU' if gpu else 'CPU'}: {type(e).__name__}: {e}")
                self._gpu_failed = self._gpu_failed or gpu
                continue
            print(f"serve: face models ({model}) on the {self._models.device}", file=sys.stderr)
            return self._models
        raise RequestError(
            "顔のモデルを読み込めません。モデルの置き場所を確かめてください（" + "／".join(tried) + "）"
        )

    def _models_for(self, model: str) -> Detector:
        if self._models is None or self._models.model != model:
            self._models = None
            return self._load(model)
        return self._models

    def _detect(self, model: str, rgb: np.ndarray) -> list[Found]:
        """The faces; when the GPU fails on the way, once more on the CPU."""
        m = self._models_for(model)
        try:
            return m.faces(rgb)
        except Exception as e:
            traceback.print_exc()
            if m.device != "gpu":
                raise RequestError(f"顔を探せませんでした（{type(e).__name__}）") from e
        self._gpu_failed = True
        self._models = None
        try:
            return self._load(model).faces(rgb)
        except RequestError:
            raise
        except Exception as e:
            traceback.print_exc()
            raise RequestError(f"顔を探せませんでした（{type(e).__name__}）") from e

    def tick(self) -> None:
        """Lets the models and the index go after idle_s without a request."""
        if self._models is None and self._index is None:
            return
        if self._clock() - self._last >= self._idle_s:
            print("serve: idle, the face models and the index are let go", file=sys.stderr)
            self._models = self._index = None
            self._gpu_failed = False

    # ---------------------------------------------------------------- requests

    def handle(self, msg: Any) -> dict[str, Any]:
        """The reply's fields (without v, t, ts) for one request."""
        self.requests += 1
        self._last = self._clock()
        rid = msg.get("id") if isinstance(msg, dict) else None
        if not (isinstance(rid, int) and not isinstance(rid, bool)):
            rid = None
        try:
            if rid is None:
                raise RequestError("要求に番号（id）がありません")
            method, params = msg.get("method"), msg.get("params", {})
            if not isinstance(params, dict):
                raise RequestError("要求の params が表になっていません")
            run = {
                "extract_faces": self._extract_faces,
                "search": self._search,
                "same_content": self._same_content,
                "status": self._status,
                "shutdown": lambda _p: {},
            }.get(method)  # type: ignore[arg-type]
            if run is None:
                raise RequestError(f"知らない要求です: {method!r}")
            result = run(params)
        except RequestError as e:
            return {"id": rid, "error": {"message": str(e)}}
        except Exception as e:  # noqa: BLE001 - one request failing must not end the worker
            traceback.print_exc()
            return {"id": rid, "error": {"message": f"想定外のエラーで答えられませんでした（{type(e).__name__}: {e}）"}}
        finally:
            self._last = self._clock()
        return {"id": rid, "result": result}

    def _path(self, params: dict[str, Any]) -> tuple[Path, str]:
        path = params.get("path")
        if not isinstance(path, str) or not path:
            raise RequestError("path にファイルの場所を書いてください")
        p = Path(path)
        ext = p.suffix.lower()
        kind = "image" if ext in self.settings.image_exts else "video" if ext in self.settings.video_exts else None
        if kind is None:
            raise RequestError("画像か動画のファイルではありません")
        if not p.is_file():
            raise RequestError("ファイルが見つかりません")
        return p, kind

    def _frames(self, path: Path, kind: str) -> list[Any]:
        """The frames as analysis reads them (pipeline.DecodedFrame: downscaled, with the scale back)."""
        from pmm_worker.analysis import pipeline  # PyAV, OpenCV: only once a request needs them

        an = self.settings.analysis
        if kind == "image":
            try:
                data = path.read_bytes()
            except OSError as e:
                raise RequestError(f"ファイルを読めません（{type(e).__name__}）") from e
            out = pipeline.decode_image(pipeline.DecodeJob("image", str(path), data, an.frame_interval_s, 1))
        else:
            out = pipeline.decode_video(
                pipeline.DecodeJob("video", str(path), None, an.frame_interval_s, an.max_frames_per_video)
            )
        if out.status != "ok":
            print(f"serve: cannot read {path}: {out.reason}", file=sys.stderr)
            raise RequestError("ファイルを読めません。画像か動画のファイルか確かめてください")
        return out.frames

    def _extract_faces(self, params: dict[str, Any]) -> dict[str, Any]:
        path, kind = self._path(params)
        model = db.face_model(self.conn)
        frames = self._frames(path, kind)
        from pmm_worker.analysis.features import face_quality

        fl = self.settings.faces
        found: list[_Face] = []
        passed: list[_Face] = []
        for i, fr in enumerate(frames):
            for f in self._detect(model, fr.rgb):
                px, blur = face_quality(fr.rgb, f.bbox)
                px *= fr.scale  # in the original's pixels, as analysis stores face_px
                x1, y1, x2, y2 = f.bbox
                face = _Face(
                    i,
                    f.bbox,
                    fr.scale,
                    f.det_score,
                    f.det_score * min(px, QUALITY_FULL_PX) / QUALITY_FULL_PX,
                    max(0.0, x2 - x1) * max(0.0, y2 - y1) * fr.scale * fr.scale,
                    _unit(f.vec),
                )
                found.append(face)
                if (
                    f.det_score >= fl.min_det_score
                    and px >= fl.min_face_px
                    and (f.yaw is None or abs(f.yaw) <= fl.max_abs_yaw)
                    and blur >= fl.min_blur
                ):
                    passed.append(face)
        faces = passed or found
        if kind == "video" and faces:
            from pmm_worker.people.cluster import group_faces

            labels = group_faces(np.stack([f.vec for f in faces]), self.settings.people.cluster_sim)
            groups = [
                sorted((faces[i] for i in np.flatnonzero(labels == lab)), key=lambda f: -f.quality)[:FACES_PER_GROUP]
                for lab in np.unique(labels)
            ]
        else:
            groups = [[f] for f in faces]
        groups.sort(key=lambda g: -max(f.area for f in g))
        out = []
        for idx, members in enumerate(groups):
            shown = members[0]
            fr = frames[shown.frame]
            out.append(
                {
                    "idx": idx,
                    "bbox": [round(v * shown.scale, 1) for v in shown.bbox],
                    "det_score": round(shown.det_score, 4),
                    "quality": round(shown.quality, 4),
                    "crop_jpeg_b64": _crop_b64(fr.rgb, shown.bbox),
                }
            )
        handle = self._next_handle
        self._next_handle += 1
        self._handles[handle] = _Handle(model, [np.stack([m.vec for m in g]) for g in groups])
        while len(self._handles) > HANDLES_KEPT:
            del self._handles[min(self._handles)]
        return {"handle": handle, "faces": out}

    def _current_index(self) -> Index:
        key = _index_key(self.conn)
        if self._index is None or self._index.key != key:
            t0 = time.monotonic()
            if self._index is not None and self._index.key[1:] == key[1:]:
                self._index = index_again(self._index, self.conn, self.settings, key)
            else:
                self._index = build_index(self.conn, self.settings, self.data_dir, key)
            print(f"serve: index of {len(self._index)} faces in {time.monotonic() - t0:.1f} s", file=sys.stderr)
        return self._index

    def _search(self, params: dict[str, Any]) -> dict[str, Any]:
        handle, face_idx, top_k = (params.get(k) for k in ("handle", "face_idx", "top_k"))
        floor = params.get("floor")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (handle, face_idx, top_k)):
            raise RequestError("handle・face_idx・top_k は整数にしてください")
        if not (isinstance(floor, int | float) and not isinstance(floor, bool) and -1.0 <= floor <= 1.0):
            raise RequestError("floor は -1〜1 の数にしてください")
        if not 1 <= top_k <= TOP_K_MAX:
            raise RequestError(f"top_k は 1〜{TOP_K_MAX} にしてください")
        h = self._handles.get(handle)
        if h is None:
            raise RequestError("その顔はもう覚えていません。ファイルをもう一度落としてください")
        if not 0 <= face_idx < len(h.groups):
            raise RequestError("その番号の顔はありません")
        if h.model != db.face_model(self.conn):
            raise RequestError("顔のモデルが変わりました。ファイルをもう一度落としてください")
        index = self._current_index()
        if not len(index):
            return {"persons": [], "files": []}
        from pmm_worker.knn import top_k as nearest

        on_gpu = self._models is not None and self._models.device == "gpu"
        sims, rows = nearest(h.groups[face_idx], index.vecs, min(NEIGHBOURS, len(index)), use_gpu=on_gpu)
        ok = (rows >= 0) & (sims >= floor)
        r, s = rows[ok], sims[ok]
        # each index face once, at its best
        o = np.lexsort((r, -s))
        r, s = r[o], s[o]
        _, first = np.unique(r, return_index=True)
        first.sort()
        r, s = r[first], s[first]  # most alike first
        return {"persons": self._persons(index, r, s, top_k), "files": self._files(index, r, s, top_k)}

    @staticmethod
    def _persons(index: Index, r: np.ndarray, s: np.ndarray, top_k: int) -> list[dict[str, Any]]:
        best: dict[int, dict[str, Any]] = {}
        for row, sim in zip(r.tolist(), s.tolist(), strict=True):
            p = int(index.persons[row])
            if p < 0:
                continue
            got = best.get(p)
            if got is None:  # rows come most alike first
                best[p] = {"person_id": p, "score": round(sim, 4), "n_matched": 1, "face_id": int(index.face_ids[row])}
            else:
                got["n_matched"] += 1
        return sorted(best.values(), key=lambda x: (-x["score"], x["person_id"]))[:top_k]

    @staticmethod
    def _files(index: Index, r: np.ndarray, s: np.ndarray, top_k: int) -> list[dict[str, Any]]:
        best: dict[int, dict[str, Any]] = {}
        for row, sim in zip(r.tolist(), s.tolist(), strict=True):
            f = int(index.file_ids[row])
            if f not in best:
                best[f] = {"file_id": f, "score": round(sim, 4), "face_id": int(index.face_ids[row])}
        return sorted(best.values(), key=lambda x: (-x["score"], x["file_id"]))[:top_k]

    def _same_content(self, params: dict[str, Any]) -> dict[str, Any]:
        from pmm_worker.fs.fingerprint import full_hash, video_fp

        path, kind = self._path(params)
        try:
            if kind == "image":  # an image's fp is the hash of its whole bytes, as full_hash
                h = full_hash(str(path))
                rows = self.conn.execute(
                    "SELECT id FROM files WHERE present = 1 AND (full_hash = ? OR fp = ?) ORDER BY id", (h, h)
                )
            else:  # by its fingerprint only: hashing a whole video would take too long for a reply
                s = self.settings
                fp = video_fp(str(path), path.stat().st_size, s.video_fp_points, s.video_fp_chunk_bytes)
                rows = self.conn.execute("SELECT id FROM files WHERE present = 1 AND fp = ? ORDER BY id", (fp,))
            return {"file_ids": [r[0] for r in rows]}
        except OSError as e:
            raise RequestError(f"ファイルを読めません（{type(e).__name__}）") from e

    def _status(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {
            "model": "unloaded" if self._models is None else self._models.device,
            "index_rows": 0 if self._index is None else len(self._index),
            "index_data_version": None if self._index is None else self._index.data_version,
        }


def _request(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        print(f"serve: not JSON: {raw[:200]!r}", file=sys.stderr)
        return None


def serve(server: Server, lines: Iterable[bytes], emit: Emitter, poll_s: float = POLL_S) -> dict[str, Any]:
    """Answers each line until shutdown, cancel or the end of the lines; between requests, every poll_s, lets idle
    models go. Returns the `result` summary."""
    inbox: queue.Queue[bytes | None] = queue.Queue()

    def read() -> None:
        try:
            for raw in lines:
                if raw.strip():
                    inbox.put(raw)
        finally:
            inbox.put(None)

    threading.Thread(target=read, name="serve-stdin", daemon=True).start()
    how = "eof"
    while True:
        try:
            raw = inbox.get(timeout=poll_s)
        except queue.Empty:
            server.tick()
            continue
        if raw is None:
            break
        msg = _request(raw)
        if isinstance(msg, dict) and msg.get("t") == "cancel":
            how = "cancel"
            break
        emit.emit("reply", **server.handle(msg if msg is not None else {}))
        if isinstance(msg, dict) and msg.get("method") == "shutdown":
            how = "shutdown"
            break
        server.tick()
    return {"requests": server.requests, "ended_by": how}


__all__ = ["IDLE_UNLOAD_S", "Found", "Index", "RequestError", "Server", "build_index", "load_models", "serve"]
