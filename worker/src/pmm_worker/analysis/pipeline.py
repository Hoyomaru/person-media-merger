"""Concurrent, resumable analysis: read every media file once, store hashes, faces, and their and the frames' vectors.

Stages, connected by bounded queues (so in-flight memory stays limited):

    IO threads -> decode (process pool, or inline threads when decode_workers=0) -> GPU threads -> writer

The calling thread is the single writer: it alone touches the SQLite connection and the feature stores.
Each file is committed in one transaction (frames, faces, feature rows, files update); 'done' therefore
means "everything about this file is durable". A crash or Ctrl+C leaves at most unreferenced feature
bytes, which FeatureStore truncates on the next open.

Error classification (one rule, used by every stage):
  * transient I/O (``OSError`` and subclasses, including PyAV's ``av.error.FileNotFoundError``,
    ``PermissionError``, ``ConnectionError``... and av's generic ``OSError`` carrying a network-ish errno)
    -> the file stays 'pending' and is counted as ``retried``; the next run tries again.
  * everything else that goes wrong with a file's *content* (Pillow/PyAV decode failures, PyAV errors that
    are not OSError such as InvalidDataError, zero-byte files, no frame decoded, a crashed decoder process)
    -> analysis_state='error' with a short reason.
  * Images are decoded from bytes already in memory, so any exception there is a content error even if it
    is an OSError subclass (PIL.UnidentifiedImageError is one).
  * BrokenProcessPool / CancelledError are never content errors by themselves: after a worker dies, every
    affected file is re-decoded alone in a dedicated single-worker pool; only a file that kills that worker
    too is marked 'error' ("decoder process crashed").
  * A video that cannot be read is read once more after REREAD_S: a share that drops for a moment gives FFmpeg errors
    that look like broken content.
  * A decode that takes longer than DECODE_TIMEOUT_S (a share or a decoder that hangs) is killed and the file stays
    pending; the third time it is marked 'error'. It counts only when other files were decoded meanwhile: else it may
    be the disk that does not answer. (With decode_workers=0 there is no process to kill, and no limit.)
  * An exception from the runtime of a model (onnxruntime's own, RuntimeError, CUDA OOM...) is a tool-side failure: the
    file stays pending, counted as retried, and the run aborts with AnalysisAborted (a systemic GPU failure would
    otherwise sweep every remaining file into 'error'). Any other exception there is about the picture (one so thin
    that nothing is left of it when it is made smaller, say): 'error'.
  * Failures while writing results: OSError / sqlite3.Error -> stays pending (retry); anything else -> 'error'. When the
    disk is full, or MAX_WRITE_FAILURES files in a row could not be written, the run stops: analysing the rest would
    take hours and leave nothing.

Carried over from the old pmm (design doc 4.1). What changed: progress goes out as JSON Lines (`phase` "analyze",
`progress`, an `item` per error or retry) instead of callbacks; a cancel request stops the run between two files and
keeps what was written; the timings go into the result instead of a bench report under data_dir/reports; a file whose
row or size/mtime changed between being read and being written is left pending instead (design doc 5.3).
The vectors are the models plan's (docs/models.md): KPRPE's per face, SigLIP2's and DINOv3's per picture or
frame (dims.KIND_DIMS).
"""

from __future__ import annotations

import errno
import io
import json
import os
import queue
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import av
import cv2
import numpy as np
import pillow_heif
from PIL import Image, ImageOps

from pmm_worker import db
from pmm_worker.analysis.features import face_quality
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.analysis.thumbs import drop_crops, image_thumb_jpeg, thumb_path, video_grid_jpeg, write_thumb
from pmm_worker.errors import CannotWrite, disk_full
from pmm_worker.dims import FACE_VEC_DIMS, FRAME_VEC_DIMS, KIND_DIMS
from pmm_worker.fs.fingerprint import image_fp_from_bytes, video_fp
from pmm_worker.media.frames import iter_keyframes, probe_video, remove_letterbox, sample_times

if TYPE_CHECKING:  # keep onnxruntime out of the spawned decode workers
    from pmm_worker.analysis.models import FaceModel, KprpeModel, RawFace, SceneModel
    from pmm_worker.cancel import CancelWatch
    from pmm_worker.config import Settings
    from pmm_worker.protocol import Emitter

pillow_heif.register_heif_opener()

MAX_SIDE = 1280  # decoded frames are downscaled to this long side before crossing processes
SCENE_BATCH = 32
POLL_S = 0.2
DECODE_TIMEOUT_S = 600.0
REREAD_S = 3.0

# the formats of [media] image_exts, by content. Pillow would also try some thirty others (old ones, seldom looked
# after) on a file that only calls itself .jpg. ("JPEG" also opens a JPEG with more pictures behind the first, MPO.)
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "HEIF", "AVIF", "TIFF")

_TRANSIENT_ERRNOS = {
    errno.EIO,
    errno.ENOENT,
    errno.EACCES,
    errno.EPERM,
    errno.EBUSY,
    errno.ETIMEDOUT,
    errno.ECONNRESET,
    errno.ECONNABORTED,
    errno.ECONNREFUSED,
    errno.EPIPE,
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.ENETRESET,
    errno.EHOSTUNREACH,
    errno.EINTR,
    errno.EAGAIN,
    errno.EMFILE,
}


@dataclass(frozen=True)
class Models:
    face: FaceModel  # finds the faces
    kprpe: KprpeModel
    siglip2: SceneModel
    dinov3: SceneModel


def load_models(models_dir: Path) -> Models:
    from pmm_worker.analysis import models  # onnxruntime: not in the decode workers

    return Models(
        models.load_face_model(models_dir),
        models.load_kprpe(models_dir),
        models.load_siglip2(models_dir),
        models.load_dinov3(models_dir),
    )


MAX_MODEL_FAILURES = 3
MAX_WRITE_FAILURES = 20
PROBE_SIZE = 224  # gray test image used to tell a broken GPU from a bad file
PROBE_KPS = np.array([[80, 90], [144, 90], [112, 125], [86, 160], [138, 160]], np.float32)  # where a face could be


class AnalysisAborted(RuntimeError):
    """The run was stopped because a model call failed; `.report` holds what was done so far."""

    report: AnalyzeReport | None = None


class _ModelFailure(Exception):
    pass


class _DecodeTimeout(Exception):
    pass


def _of_the_runtime(exc: Exception) -> bool:
    """Whether an exception from a model call is the runtime's or the GPU's, not the picture's."""
    return isinstance(exc, (RuntimeError, MemoryError)) or type(exc).__module__.startswith("onnxruntime")


@dataclass
class AnalyzeReport:
    done: int = 0
    errors: int = 0
    retried: int = 0
    timings: dict[str, float] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        """The `result` line of `analyze`."""
        return {"done": self.done, "errors": self.errors, "retried": self.retried, "timings": self.timings}

    def counts(self) -> dict[str, int]:
        """The `counts` of the progress lines."""
        return {"ok": self.done, "error": self.errors, "retry": self.retried}


def is_transient(exc: BaseException) -> bool:
    """True when `exc` is an I/O failure (retry later) rather than a content problem."""
    if isinstance(exc, av.error.FFmpegError):
        # PyAV makes some of its errors subclasses of OSError; only the I/O flavours are transient.
        return isinstance(exc, OSError) and (
            isinstance(
                exc,
                (
                    FileNotFoundError,
                    PermissionError,
                    ConnectionError,
                    TimeoutError,
                    InterruptedError,
                    BlockingIOError,
                    BrokenPipeError,
                ),
            )
            or exc.errno in _TRANSIENT_ERRNOS
        )
    return isinstance(exc, OSError)


def _reason(prefix: str, exc: BaseException) -> str:
    return f"{prefix}: {type(exc).__name__}: {exc}"[:200]


# ---------------------------------------------------------------- decode (runs in worker processes)


@dataclass
class DecodeJob:
    kind: str  # image | video
    path: str
    data: bytes | None
    interval_s: float
    max_frames: int


@dataclass
class DecodedFrame:
    pts: float | None
    rgb: np.ndarray  # long side <= MAX_SIDE
    scale: float  # original px = small px * scale


@dataclass
class DecodeOut:
    status: str  # ok | retry | error
    reason: str = ""
    frames: list[DecodedFrame] = field(default_factory=list)
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    codec: str | None = None
    keyframe_interval_s: float | None = None
    frame_interval_s: float | None = None
    audio_bps: int | None = None
    seconds: float = 0.0


def _downscale(rgb: np.ndarray) -> tuple[np.ndarray, float]:
    h, w = rgb.shape[:2]
    long_side = max(h, w)
    if long_side <= MAX_SIDE:
        return np.ascontiguousarray(rgb), 1.0
    s = MAX_SIDE / long_side
    small = cv2.resize(rgb, (max(1, round(w * s)), max(1, round(h * s))), interpolation=cv2.INTER_AREA)
    return small, long_side / max(small.shape[:2])


def _failed(exc: BaseException, what: str, t0: float) -> DecodeOut:
    return DecodeOut("retry" if is_transient(exc) else "error", _reason(what, exc), seconds=time.perf_counter() - t0)


def decode_image(job: DecodeJob) -> DecodeOut:
    t0 = time.perf_counter()
    try:
        with Image.open(io.BytesIO(job.data), formats=IMAGE_FORMATS) as im:
            upright = ImageOps.exif_transpose(im)
            rgb = np.asarray(upright.convert("RGB"))
        h, w = rgb.shape[:2]
        small, scale = _downscale(rgb)
    except Exception as e:  # noqa: BLE001 - in-memory decode: every failure is a content problem (see module doc)
        return DecodeOut("error", _reason("image decode failed", e), seconds=time.perf_counter() - t0)
    return DecodeOut(
        "ok", frames=[DecodedFrame(None, small, scale)], width=w, height=h, seconds=time.perf_counter() - t0
    )


def decode_video(job: DecodeJob) -> DecodeOut:
    t0 = time.perf_counter()
    try:
        info = probe_video(job.path)
    except ValueError as e:  # probe_video wraps av/OSError causes; look through the wrapper
        return _failed(e.__cause__ or e, "cannot read video", t0)
    except Exception as e:  # noqa: BLE001 - a video that cannot be opened is reported per file
        return _failed(e, "cannot read video", t0)
    interval, times = sample_times(info.duration, job.interval_s, job.max_frames)
    frames: list[DecodedFrame] = []
    width, height = info.width, info.height
    try:
        for pts, rgb in iter_keyframes(job.path, times):
            height, width = rgb.shape[:2]  # as shown, which is what the faces' places are in
            small, scale = _downscale(rgb)
            frames.append(DecodedFrame(pts, small, scale))
    except Exception as e:  # noqa: BLE001 - a decode failure is reported per file
        return _failed(e, "video decode failed", t0)
    if not frames:
        return DecodeOut("error", "no frames decoded", seconds=time.perf_counter() - t0)
    return DecodeOut(
        "ok",
        frames=frames,
        width=width,
        height=height,
        duration=info.duration,
        codec=info.codec,
        keyframe_interval_s=info.avg_keyframe_interval_s,
        frame_interval_s=interval,
        audio_bps=info.audio_bps,
        seconds=time.perf_counter() - t0,
    )


def decode_task(job: DecodeJob) -> DecodeOut:
    """Top-level (picklable) entry point for the process pool."""
    t0 = time.perf_counter()
    try:
        return decode_image(job) if job.kind == "image" else decode_video(job)
    except Exception as e:  # noqa: BLE001 - setup problems outside the per-stage try blocks: same I/O-vs-content rule
        return _failed(e, "decoder failed", t0)


_decode_fn = decode_task  # indirection so tests can swap in a picklable fake


# ---------------------------------------------------------------- pipeline objects


@dataclass
class _Job:
    id: int
    path: str
    kind: str
    fp: str | None
    model_failures: int = 0  # earlier runs that aborted on this very file
    size: int | None = None  # files.size / files.mtime_ns when the job was selected
    mtime_ns: int | None = None
    stat: tuple[int, int] | None = None  # (st_size, st_mtime_ns) taken by the IO stage just before reading


@dataclass
class _FaceRes:
    bbox: tuple[float, float, float, float]  # original-image pixels
    det_score: float
    face_px: float
    blur: float
    pitch: float
    yaw: float
    roll: float


@dataclass
class _FrameRes:
    pts: float | None
    faces: list[_FaceRes]


@dataclass
class _Result:
    job: _Job
    status: str  # ok | retry | error
    reason: str = ""
    fp: str | None = None
    full_hash: str | None = None
    decoded: DecodeOut | None = None
    frames: list[_FrameRes] = field(default_factory=list)
    # by kind, a row per frame, or per face in the order of the frames
    vecs: dict[str, np.ndarray] = field(default_factory=dict)
    thumb: bytes | None = None
    thumb_error: str = ""
    strike: bool = False  # with "retry": count it, so that the file is given up on the third time


class _Stopped(Exception):
    pass


class _ContentError(Exception):
    pass


class _Stats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.v: dict[str, float] = {
            "read_s": 0.0,
            "read_mb": 0.0,
            "fp_s": 0.0,
            "fp_videos": 0.0,
            "decode_s": 0.0,
            "decode_frames": 0.0,
            "face_s": 0.0,
            "face_frames": 0.0,
            "kprpe_s": 0.0,
            "kprpe_faces": 0.0,
            "siglip2_s": 0.0,
            "dinov3_s": 0.0,
        }

    def add(self, **kw: float) -> None:
        with self._lock:
            for k, x in kw.items():
                self.v[k] += x


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


class _DecodePool:
    """ProcessPoolExecutor that can be rebuilt after a worker crash (only used when workers > 0)."""

    def __init__(self, workers: int) -> None:
        self.workers = workers
        self._lock = threading.Lock()
        self._gen = 0
        self._pool = ProcessPoolExecutor(max_workers=workers) if workers > 0 else None

    def submit(self, job: DecodeJob):
        with self._lock:
            gen = self._gen
            try:
                return gen, self._pool.submit(_decode_fn, job)
            except BrokenProcessPool:
                return gen, None

    def reset(self, gen: int, kill: bool = False) -> None:
        """A new pool in place of the `gen`th; `kill`: its processes are ended, whatever they are doing."""
        with self._lock:
            if gen == self._gen:
                if kill:
                    self._pool.kill_workers()
                self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool = ProcessPoolExecutor(max_workers=self.workers)
                self._gen += 1

    def shutdown(self) -> None:
        with self._lock:
            if self._pool is not None:
                self._pool.shutdown(wait=False, cancel_futures=True)


class _Pipeline:
    def __init__(self, settings: Settings, models: Models, jobs: list[_Job], stats: _Stats) -> None:
        self.settings, self.models, self.stats = settings, models, stats
        self.an = settings.analysis
        self.stop = threading.Event()
        self.fatal: BaseException | None = None
        self.n_decode = self.an.decode_workers if self.an.decode_workers > 0 else 2
        self.n_io = max(1, self.an.io_threads)
        self.n_gpu = max(1, self.an.gpu_threads)
        self.jobs: queue.Queue[_Job] = queue.Queue()
        for j in jobs:
            self.jobs.put(j)
        self.io_q: queue.Queue = queue.Queue(maxsize=self.n_decode)
        self.gpu_q: queue.Queue = queue.Queue(maxsize=self.n_gpu)
        self.res_q: queue.Queue = queue.Queue(maxsize=8)
        # decoded videos can be hundreds of MB: cap how many decoded files exist at once
        self.inflight = threading.BoundedSemaphore(self.n_gpu * 2 + 2)
        self.pool = _DecodePool(self.an.decode_workers)
        self.alone_lock = threading.Lock()
        self.n_decoded = 0  # files decoded so far (roughly: several threads count)
        self.threads: list[threading.Thread] = []
        self.aborted: list[_Result] = []

    # -- plumbing
    def _put(self, q: queue.Queue, item) -> None:
        while True:
            if self.stop.is_set():
                raise _Stopped
            try:
                q.put(item, timeout=POLL_S)
                return
            except queue.Full:
                pass

    def _acquire(self) -> None:
        while not self.inflight.acquire(timeout=POLL_S):
            if self.stop.is_set():
                raise _Stopped

    def _set_fatal(self, e: BaseException) -> None:
        if self.fatal is None:
            self.fatal = e
        self.stop.set()

    def _loop(self, step: Callable[[], bool]) -> None:
        try:
            while not self.stop.is_set():
                if step() is False:
                    return
        except _Stopped:
            return
        except BaseException as e:  # noqa: BLE001 - KeyboardInterrupt from a model, MemoryError...: stop everything
            self._set_fatal(e)

    def start(self) -> None:
        groups = [(self._io_step, self.n_io), (self._decode_step, self.n_decode), (self._gpu_step, self.n_gpu)]
        for step, n in groups:
            for i in range(n):
                t = threading.Thread(target=self._loop, args=(step,), daemon=True, name=f"pmm-{step.__name__}-{i}")
                t.start()
                self.threads.append(t)

    def shutdown(self) -> None:
        self.stop.set()
        self.pool.shutdown()
        for t in self.threads:
            t.join(timeout=10)

    # -- stage 1: read bytes / video fingerprint
    def _io_step(self) -> bool:
        try:
            job = self.jobs.get_nowait()
        except queue.Empty:
            return False
        t0 = time.perf_counter()
        try:
            st = os.stat(job.path)
            job.stat = (st.st_size, st.st_mtime_ns)
            if job.kind == "image":
                data = _read_bytes(job.path)
                self.stats.add(read_s=time.perf_counter() - t0, read_mb=len(data) / 1e6)
                if not data:
                    raise _ContentError("empty file")
                fp = image_fp_from_bytes(data)
                item = (job, data, fp, fp)
            else:
                size = st.st_size
                if size == 0:
                    raise _ContentError("empty file")
                s = self.settings
                fp = job.fp or video_fp(job.path, size, s.video_fp_points, s.video_fp_chunk_bytes)
                self.stats.add(fp_s=time.perf_counter() - t0, fp_videos=1)
                item = (job, None, fp, None)
        except _ContentError as e:
            self._put(self.res_q, _Result(job, "error", str(e)))
            return True
        except Exception as e:  # noqa: BLE001 - reported per file, tried again when transient
            status = "retry" if is_transient(e) else "error"
            self._put(self.res_q, _Result(job, status, _reason("read failed", e)))
            return True
        self._put(self.io_q, item)
        return True

    # -- stage 2: decode
    def _decode_step(self) -> bool:
        try:
            job, data, fp, fh = self.io_q.get(timeout=POLL_S)
        except queue.Empty:
            return True
        self._acquire()
        released = False
        try:
            dj = DecodeJob(job.kind, job.path, data, self.an.frame_interval_s, self.an.max_frames_per_video)
            before = self.n_decoded
            try:
                out = self._decode(dj)
                if out.status == "error" and job.kind == "video":
                    if self.stop.wait(REREAD_S):
                        raise _Stopped
                    out = self._decode(dj)
            except _Stopped:
                raise
            except _DecodeTimeout:
                self._put(self.res_q, self._timed_out(job, strike=self.n_decoded > before))
                return True
            except Exception as e:  # noqa: BLE001 - reported per file, tried again when transient
                out = DecodeOut("retry" if is_transient(e) else "error", _reason("decoder failed", e))
            self.stats.add(decode_s=out.seconds, decode_frames=len(out.frames))
            if out.status != "ok":
                self.inflight.release()
                released = True
                self._put(self.res_q, _Result(job, out.status, out.reason))
                return True
            self.n_decoded += 1
            self._put(self.gpu_q, (job, fp, fh, out))
            released = True  # ownership of the slot moves to the GPU stage
            return True
        finally:
            if not released:
                self.inflight.release()

    def _timed_out(self, job: _Job, strike: bool) -> _Result:
        if strike and job.model_failures + 1 >= MAX_MODEL_FAILURES:
            return _Result(job, "error", "decode timed out")
        return _Result(job, "retry", f"decoding took longer than {DECODE_TIMEOUT_S:g} s; stopped", strike=strike)

    def _wait(self, fut):
        end = time.monotonic() + DECODE_TIMEOUT_S
        while True:
            try:
                return fut.result(timeout=POLL_S)
            except TimeoutError:
                if self.stop.is_set():
                    fut.cancel()
                    raise _Stopped from None
                if time.monotonic() > end:
                    raise _DecodeTimeout from None

    def _decode(self, dj: DecodeJob) -> DecodeOut:
        if self.an.decode_workers == 0:
            return _decode_fn(dj)
        gen, fut = self.pool.submit(dj)
        try:
            if fut is None:
                raise BrokenProcessPool
            return self._wait(fut)
        except _DecodeTimeout:  # the others in the pool are decoded alone, as after a crash
            self.pool.reset(gen, kill=True)
            raise
        except BrokenProcessPool:
            self.pool.reset(gen)
        except CancelledError:  # another thread rebuilt the pool under us: this file is innocent
            pass
        return self._decode_alone(dj)

    def _decode_alone(self, dj: DecodeJob) -> DecodeOut:
        """After a pool failure: decode this file in its own one-worker pool, one file at a time.
        Only a file that kills the worker even then is a content error."""
        with self.alone_lock:
            pool = ProcessPoolExecutor(max_workers=1)
            try:
                return self._wait(pool.submit(_decode_fn, dj))
            except _DecodeTimeout:
                pool.kill_workers()
                raise
            except BrokenProcessPool, CancelledError:
                return DecodeOut("error", "decoder process crashed")
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

    # -- stage 3: faces, vectors, thumbnail
    def _gpu_step(self) -> bool:
        try:
            job, fp, fh, out = self.gpu_q.get(timeout=POLL_S)
        except queue.Empty:
            return True
        try:
            try:
                res = self._analyze_frames(job, fp, fh, out)
            except _ModelFailure as e:
                if job.model_failures + 1 >= MAX_MODEL_FAILURES:
                    # this file has now brought down the run repeatedly: give up on it, keep the run going
                    res = _Result(job, "error", f"model failure ×{MAX_MODEL_FAILURES}: {e}")
                else:
                    self.aborted.append(_Result(job, "retry", str(e)))
                    self._set_fatal(AnalysisAborted(f"GPU inference failed: {e}"))
                    return True
            except Exception as e:  # noqa: BLE001 - reported per file, tried again when transient
                res = _Result(job, "retry" if is_transient(e) else "error", _reason("analysis failed", e))
        finally:
            del out  # the pictures go with their slot, however long the result waits for the writer
            self.inflight.release()
        self._put(self.res_q, res)
        return True

    def _analyze_frames(self, job: _Job, fp, fh, out: DecodeOut) -> _Result:
        frames: list[_FrameRes] = []
        crops: list[np.ndarray] = []
        found: list[tuple[np.ndarray, RawFace]] = []  # every face with the frame it is in
        for fr in out.frames:
            rgb = fr.rgb
            crops.append(remove_letterbox(rgb)[0])  # the scene models see the letterbox-free frame
            faces = []
            for f in self._detect(rgb):  # faces are looked for on the full frame
                px, blur = face_quality(rgb, f.bbox)
                x1, y1, x2, y2 = (float(v) * fr.scale for v in f.bbox)
                pitch, yaw, roll = f.pose
                faces.append(_FaceRes((x1, y1, x2, y2), f.det_score, px * fr.scale, blur, pitch, yaw, roll))
                found.append((rgb, f))
            frames.append(_FrameRes(fr.pts, faces))
        vecs = self._vectors(crops, found)
        thumb_error = ""
        try:
            thumb = (
                image_thumb_jpeg(out.frames[0].rgb)
                if job.kind == "image"
                else video_grid_jpeg([fr.rgb for fr in out.frames])
            )
        except Exception as e:  # noqa: BLE001 - a missing thumbnail must not fail the analysis, but it is reported
            thumb = None
            thumb_error = _reason("thumbnail failed", e)
        # the writer needs only what the file is like, not its pictures: a video's take up to a few hundred MB, and up to
        # 8 results wait for it (a slow disk, or a NAS that is slow to answer)
        out = replace(out, frames=[])
        return _Result(
            job, "ok", fp=fp, full_hash=fh, decoded=out, frames=frames, vecs=vecs, thumb=thumb, thumb_error=thumb_error
        )

    def _detect(self, rgb: np.ndarray) -> list[RawFace]:
        faces = self._timed("face", lambda: self.models.face.detect(rgb))
        self.stats.add(face_frames=1)
        return faces

    def _vectors(self, crops: list[np.ndarray], found: list[tuple[np.ndarray, RawFace]]) -> dict[str, np.ndarray]:
        """The file's vectors by kind (dims.KIND_DIMS): a row per frame, or per face."""
        faces = [(rgb, f.kps) for rgb, f in found]
        vecs = {"face_kprpe": self._timed("kprpe", lambda: self.models.kprpe.embed(faces))}
        self.stats.add(kprpe_faces=len(faces))
        for kind, model in (("siglip2", self.models.siglip2), ("dinov3", self.models.dinov3)):
            vecs[kind] = self._timed(kind, lambda model=model: _in_batches(model, crops))
        for kind, v in vecs.items():
            want = (len(crops) if kind in FRAME_VEC_DIMS else len(found), KIND_DIMS[kind])
            if v.shape != want:
                raise ValueError(f"{kind} returned shape {v.shape}, not {want}")
        return vecs

    def _timed[T](self, name: str, run: Callable[[], T]) -> T:
        t0 = time.perf_counter()
        try:
            out = run()
        except Exception as e:
            if not _of_the_runtime(e):
                raise
            raise _ModelFailure(_reason(f"{name} model", e)) from e
        self.stats.add(**{f"{name}_s": time.perf_counter() - t0})
        return out


def _in_batches(model: SceneModel, crops: list[np.ndarray]) -> np.ndarray:
    return np.concatenate([model.embed(crops[i : i + SCENE_BATCH]) for i in range(0, len(crops), SCENE_BATCH)])


# ---------------------------------------------------------------- writer (calling thread)


class _Writer:
    def __init__(
        self, conn: sqlite3.Connection, data_dir: Path, emit: Emitter, stores: Mapping[str, FeatureStore]
    ) -> None:
        self.conn, self.data_dir, self.emit, self.stores = conn, data_dir, emit, stores  # stores: by kind
        self.failures = 0  # files in a row whose result could not be written

    def _error(self, job: _Job, message: str) -> None:
        self.emit.item("error", message, file_id=job.id, path=job.path)

    def _retry(self, job: _Job, message: str) -> None:
        self.emit.item("warn", message, file_id=job.id, path=job.path, retry=True)

    def _begin(self) -> None:
        # the worker's connections are in autocommit mode (db.connect): each file's writes are one explicit transaction
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")

    def _abort(self) -> None:
        """After a failed/interrupted write: drop the transaction and any uncommitted feature bytes."""
        try:
            self.conn.rollback()
        finally:
            with ExitStack() as stack:  # every store, even when one fails
                for store in self.stores.values():
                    stack.callback(store.discard)

    def _row_unchanged(self, job: _Job) -> bool:
        """Inside the write transaction (so a scan cannot slip in between): does the row still describe the file that
        was read? A scan that saw new content has changed it: the result describes old content and must not be
        written (design doc 5.3)."""
        row = self.conn.execute("SELECT size, mtime_ns, analysis_state FROM files WHERE id=?", (job.id,)).fetchone()
        return row is not None and row[2] == "pending" and (row[0], row[1]) == (job.size, job.mtime_ns)

    def _file_unchanged(self, job: _Job) -> bool:
        """Whether the file is still the one that was read: rewritten after that, it has a new size or mtime. Never
        asked inside a transaction: a NAS that does not answer would keep the database locked, and the app could not
        write down the files it is moving."""
        # The stat is compared with the one taken before reading, not with files.size/mtime_ns: the scan takes those
        # from the directory listing, which on an SMB share can lag behind the file itself.
        if job.stat is None:  # the IO stage never got as far as stat (a read failure): nothing to compare
            return True
        try:
            st = os.stat(job.path)
        except OSError:
            return False
        return (st.st_size, st.st_mtime_ns) == job.stat

    def _failed(self, e: Exception) -> None:
        """Stops the run when it makes no sense to go on."""
        self.failures += 1
        if disk_full(e):
            raise e
        if self.failures >= MAX_WRITE_FAILURES:
            raise CannotWrite(f"{self.failures} files in a row: {_reason('write failed', e)}") from e

    def write(self, r: _Result, report: AnalyzeReport) -> None:
        try:
            if r.status in ("ok", "error"):
                same = self._file_unchanged(r.job)
                self._begin()
                if not same or not self._row_unchanged(r.job):
                    self.conn.rollback()
                    report.retried += 1
                    self._retry(r.job, "file changed while it was being analyzed; left pending")
                    return
            if r.status == "ok":
                self._write_ok(r)
                self.failures = 0
                report.done += 1
                if r.thumb_error:
                    self.emit.item("warn", r.thumb_error, file_id=r.job.id, path=r.job.path)
            elif r.status == "error":
                self._mark_error(r.job.id, r.reason)
                self.failures = 0
                report.errors += 1
                self._error(r.job, r.reason)
            else:
                if r.strike:
                    self.count_model_failure(r.job.id)
                report.retried += 1
                self._retry(r.job, r.reason)
        except BaseException as e:
            self._abort()
            if not isinstance(e, Exception):
                raise  # Ctrl+C: the half-written file is dropped, the run stops
            if isinstance(e, (OSError, sqlite3.Error)):  # tool-side I/O trouble: keep pending, retry next run
                report.retried += 1
                self._retry(r.job, _reason("write failed", e))
                self._failed(e)
            else:
                reason = _reason("write failed", e)
                try:
                    self._mark_error(r.job.id, reason)
                except sqlite3.Error as e2:  # the mark itself failed (e.g. locked): keep pending, retry next run
                    self.conn.rollback()
                    report.retried += 1
                    self._retry(r.job, f"{reason}; {_reason('mark failed', e2)}")
                    self._failed(e2)
                    return
                report.errors += 1
                self._error(r.job, reason)

    def count_model_failure(self, file_id: int) -> None:
        """A run aborted on this file, or its decode was stopped: remember it, so the third time it is marked 'error'
        instead."""
        try:
            self._begin()
            self.conn.execute("UPDATE files SET model_failures=model_failures+1 WHERE id=?", (file_id,))
            self.conn.commit()
        except sqlite3.Error:
            self.conn.rollback()

    def _face_ids(self, file_id: int) -> list[int]:
        return [i for (i,) in self.conn.execute("SELECT id FROM faces WHERE file_id=?", (file_id,))]

    def _mark_error(self, file_id: int, reason: str) -> None:
        # a changed file that now fails must not keep the rows of its previous content
        self._begin()
        old = self._face_ids(file_id)
        self.conn.execute("DELETE FROM faces WHERE file_id=?", (file_id,))
        self.conn.execute("DELETE FROM frames WHERE file_id=?", (file_id,))
        self.conn.execute(
            "UPDATE files SET analysis_state='error', analysis_error=? WHERE id=?", (reason[:200], file_id)
        )
        self.conn.commit()
        with suppress(OSError):  # one in use stays until a new face takes its id
            drop_crops(self.data_dir, old)
        with suppress(OSError):  # it shows what was there before; `thumbs` makes one of what is, if it can
            thumb_path(self.data_dir, file_id).unlink(missing_ok=True)

    def _write_ok(self, r: _Result) -> None:
        conn, job, out = self.conn, r.job, r.decoded
        self._begin()
        if r.thumb:
            write_thumb(self.data_dir, job.id, r.thumb)
        conn.execute("UPDATE files SET model_failures=0 WHERE id=?", (job.id,))  # it works now: forget old strikes
        stale = self._face_ids(job.id)
        conn.execute("DELETE FROM faces WHERE file_id=?", (job.id,))  # re-analysis: faces, then frames (FK order)
        conn.execute("DELETE FROM frames WHERE file_id=?", (job.id,))
        # the place of each vector: (shard, row) per frame or per face. A kind without a store is a bug: KeyError
        locs = {kind: self.stores[kind].append(v) if len(v) else [] for kind, v in r.vecs.items()}
        k = 0
        new_faces: list[int] = []
        for idx, f in enumerate(r.frames):
            frame_id = conn.execute(
                # phash stays NULL: the old pmm's duplicate detection was all that read it
                "INSERT INTO frames (file_id, idx, pts) VALUES (?,?,?)",
                (job.id, idx, f.pts),
            ).lastrowid
            for kind in FRAME_VEC_DIMS:
                conn.execute(
                    "INSERT INTO frame_vecs (frame_id, kind, shard, row) VALUES (?,?,?,?)",
                    (frame_id, kind, *locs[kind][idx]),
                )
            for face in f.faces:
                x1, y1, x2, y2 = face.bbox
                face_id = conn.execute(
                    "INSERT INTO faces (file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job.id,
                        frame_id,
                        x1,
                        y1,
                        x2,
                        y2,
                        face.det_score,
                        face.face_px,
                        face.blur,
                        face.yaw,
                        face.pitch,
                        face.roll,
                    ),
                ).lastrowid
                new_faces.append(face_id)
                for kind in FACE_VEC_DIMS:
                    conn.execute(
                        "INSERT INTO face_vecs (face_id, kind, shard, row) VALUES (?,?,?,?)",
                        (face_id, kind, *locs[kind][k]),
                    )
                k += 1
        # before the new ids can be read: a crop under one of them is an older face's. One that cannot be deleted fails
        # the write, and the file is tried again
        drop_crops(self.data_dir, [*stale, *new_faces])
        for store in self.stores.values():
            store.commit()
        conn.execute(
            "UPDATE files SET fp=COALESCE(?, fp), full_hash=COALESCE(?, full_hash), width=?, height=?, duration=?,"
            " codec=?, keyframe_interval_s=?, frame_interval_s=?, audio_bps=?, analysis_state='done',"
            " analysis_error=NULL, analyzed_at=? WHERE id=?",
            (
                r.fp,
                r.full_hash,
                out.width,
                out.height,
                out.duration,
                out.codec,
                out.keyframe_interval_s,
                out.frame_interval_s,
                out.audio_bps,
                datetime.now().isoformat(timespec="microseconds"),
                job.id,
            ),
        )
        conn.commit()


# ---------------------------------------------------------------- public API


def _select(conn, settings, limit: int | None, file_ids: list[int] | None) -> list[_Job]:
    roots = {r.name: r.path for r in settings.roots}
    sql = f"SELECT id, root, rel_path, kind, fp, model_failures, size, mtime_ns FROM files WHERE {db.PENDING_MEDIA}"
    params: list = []
    if file_ids is not None:
        sql += " AND id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(file_ids)))
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    jobs = []
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    for r in cur.execute(sql, params).fetchall():
        base = roots.get(r["root"])
        if base is not None:
            path = os.path.join(base, r["rel_path"])
            jobs.append(_Job(r["id"], path, r["kind"], r["fp"], r["model_failures"], r["size"], r["mtime_ns"]))
    return jobs


def put_back_errors(conn: sqlite3.Connection, file_ids: list[int] | None = None) -> int:
    """The files that could not be analyzed (those of `file_ids`, or all) wait for the analysis again, their strikes
    forgotten. Returns how many."""
    sql = f"UPDATE files SET analysis_state='pending', analysis_error=NULL, model_failures=0 WHERE {db.FAILED_MEDIA}"
    params: list = []
    if file_ids is not None:
        sql += " AND id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(file_ids)))
    n = conn.execute(sql, params).rowcount
    conn.commit()
    return n


def _final_timings(stats: _Stats, wall: float, files: int) -> dict[str, float]:
    v = dict(stats.v)

    def rate(n: float, s: float) -> float:
        return n / s if s > 0 else 0.0

    v["total_s"] = wall
    v["files"] = float(files)
    v["files_per_s"] = rate(files, wall)
    v["read_mb_per_s"] = rate(v["read_mb"], v["read_s"])  # image bytes only; video fingerprints are fp_s
    v["decode_frames_per_s"] = rate(v["decode_frames"], v["decode_s"])
    v["face_frames_per_s"] = rate(v["face_frames"], v["face_s"])
    v["kprpe_faces_per_s"] = rate(v["kprpe_faces"], v["kprpe_s"])
    v["siglip2_frames_per_s"] = rate(v["face_frames"], v["siglip2_s"])
    v["dinov3_frames_per_s"] = rate(v["face_frames"], v["dinov3_s"])
    return v


def _progress(emit: Emitter, report: AnalyzeReport, received: int, total: int, elapsed: float) -> None:
    rate = received / elapsed if elapsed > 0 else None
    emit.progress(
        "analyze",
        received,
        total,
        rate=round(rate, 2) if rate else None,
        eta_s=round((total - received) / rate, 1) if rate else None,
        counts=report.counts(),
        force=received == total,
    )


def _raise_fatal(pipe: _Pipeline, writer: _Writer, report: AnalyzeReport) -> None:
    fatal = pipe.fatal
    if isinstance(fatal, AnalysisAborted):
        pipe.stop.set()
        while True:  # files that were finished before the failure are still good: keep them
            try:
                writer.write(pipe.res_q.get_nowait(), report)
            except queue.Empty:
                break
        for r in pipe.aborted:
            writer.count_model_failure(r.job.id)
            report.retried += 1
            writer._retry(r.job, r.reason)
    raise fatal


def _probe_models(models: Models) -> None:
    """Run every model on a plain gray image before any file is touched. If they fail here the GPU
    itself is broken, so the run stops without counting a model failure against any file."""
    probe = np.full((PROBE_SIZE, PROBE_SIZE, 3), 128, np.uint8)
    try:
        models.face.detect(probe)
        models.kprpe.embed([(probe, PROBE_KPS)])
        models.siglip2.embed([probe])
        models.dinov3.embed([probe])
    except Exception as e:
        raise AnalysisAborted(
            f"GPU inference failed on a plain test image (no file is blamed): {_reason('probe', e)}"
        ) from e


def analyze(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    models: Models,
    emit: Emitter,
    cancel: CancelWatch,
    limit: int | None = None,
    file_ids: list[int] | None = None,
) -> AnalyzeReport:
    """Analyze pending image/video files. A cancel request (or KeyboardInterrupt from Ctrl+C or a model) stops the
    run after dropping the files in progress, then propagates; the next run resumes from the remaining pending
    files."""
    report = AnalyzeReport()
    jobs = _select(conn, settings, limit, file_ids)
    emit.phase("analyze", "解析", len(jobs))
    _run_jobs(conn, settings, data_dir, models, emit, cancel, jobs, report)
    return report


def _run_jobs(
    conn: sqlite3.Connection,
    settings: Settings,
    data_dir: Path,
    models: Models,
    emit: Emitter,
    cancel: CancelWatch,
    jobs: list[_Job],
    report: AnalyzeReport,
) -> None:
    """Put the jobs through the stages and write each result as it comes; `report` is filled in, also when the run ends
    with an exception."""
    if jobs:
        try:
            _probe_models(models)
        except AnalysisAborted as e:
            e.report = report
            raise
    stats = _Stats()
    t_start = time.perf_counter()
    feats = Path(data_dir) / "features"
    with ExitStack() as stack:
        stores = {k: stack.enter_context(FeatureStore(conn, feats / k, k, KIND_DIMS[k])) for k in KIND_DIMS}
        writer = _Writer(conn, Path(data_dir), emit, stores)
        pipe = _Pipeline(settings, models, jobs, stats)
        try:
            pipe.start()
            received = 0
            while received < len(jobs):
                cancel.check()  # between two files: everything written so far is whole
                if pipe.fatal is not None:
                    _raise_fatal(pipe, writer, report)
                try:
                    res = pipe.res_q.get(timeout=0.5)
                except queue.Empty:
                    if pipe.fatal is not None:
                        _raise_fatal(pipe, writer, report)
                    if not any(t.is_alive() for t in pipe.threads):
                        raise RuntimeError("analysis workers exited before all files were processed") from None
                    continue
                writer.write(res, report)
                received += 1
                _progress(emit, report, received, len(jobs), time.perf_counter() - t_start)
            if pipe.fatal is not None:
                _raise_fatal(pipe, writer, report)
        except AnalysisAborted as e:
            report.timings = _final_timings(stats, time.perf_counter() - t_start, len(jobs))
            e.report = report
            raise
        finally:
            pipe.shutdown()
    report.timings = _final_timings(stats, time.perf_counter() - t_start, len(jobs))
