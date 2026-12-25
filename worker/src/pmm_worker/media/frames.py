"""Video frame helpers: probing, sampling times, keyframe/window decoding, letterbox removal."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass

import av
import numpy as np

MAX_PROBE_PACKETS = 300
MAX_SEEK_RETRIES = 8
SEEK_TOLERANCE_S = 1e-3


@dataclass(frozen=True)
class VideoInfo:
    duration: float | None
    codec: str
    width: int  # as written: a video that is turned (upright) is shown the other way round
    height: int
    avg_keyframe_interval_s: float | None
    audio_bps: int = 0  # all sound streams, bits per second (reported, or a typical value for the codec)


# Some containers (e.g. Matroska) do not report the sound's bit rate; then a typical rate for the codec
# is assumed, so that a video with rich sound is not taken for an over-sized video (dup.bitrate).
_LOSSLESS_AUDIO = ("flac", "alac", "wavpack", "ape", "truehd", "mlp", "tta")
_LOSSLESS_BPS = 1_500_000
_LOSSY_BPS = 320_000


def _audio_bps(container) -> int:
    total = 0
    for a in container.streams.audio:
        ctx = a.codec_context
        if ctx is None:  # no decoder for this sound (PyAV then raises on any attribute): assume a typical rate
            total += _LOSSY_BPS
            continue
        rate = ctx.bit_rate
        if not rate:
            name = (ctx.name or "").lower()
            rate = _LOSSLESS_BPS if name.startswith("pcm_") or name in _LOSSLESS_AUDIO else _LOSSY_BPS
        total += int(rate)
    return total


def probe_video(path: str) -> VideoInfo:
    """Read container info and the mean keyframe interval of the first <=300 packets (no decode).

    Raises ValueError with a clear message when the file cannot be read as a video.
    """
    try:
        container = av.open(path)
    except Exception as e:  # av.error.* / OSError
        raise ValueError(f"cannot open video {path!r}: {e}") from e
    try:
        if not container.streams.video:
            raise ValueError(f"no video stream in {path!r}")
        stream = container.streams.video[0]
        tb = stream.time_base
        duration: float | None = None
        if stream.duration is not None and tb is not None:
            duration = float(stream.duration * tb)
        elif container.duration is not None:
            duration = container.duration / av.time_base
        key_times: list[float] = []
        try:
            for i, packet in enumerate(container.demux(stream)):
                if i >= MAX_PROBE_PACKETS:
                    break
                if not packet.is_keyframe:
                    continue
                ts = packet.pts if packet.pts is not None else packet.dts
                if ts is None or tb is None:
                    continue
                key_times.append(float(ts * tb))
        except Exception as e:
            if not key_times:
                raise ValueError(f"cannot read packets from {path!r}: {e}") from e
        interval = None
        if len(key_times) >= 2:
            diffs = [b - a for a, b in itertools.pairwise(key_times)]
            interval = sum(diffs) / len(diffs)
        ctx = stream.codec_context
        return VideoInfo(
            duration=duration,
            codec=ctx.codec.canonical_name,
            width=int(ctx.width or 0),
            height=int(ctx.height or 0),
            avg_keyframe_interval_s=interval,
            audio_bps=_audio_bps(container),
        )
    finally:
        container.close()


def upright(frame) -> np.ndarray:
    """The frame as RGB (uint8), turned as a player shows it. A phone held upright writes the picture lying on its side
    and how to turn it."""
    rgb = frame.to_ndarray(format="rgb24")
    turns = round(frame.rotation / 90) % 4  # counterclockwise, as np.rot90
    return np.ascontiguousarray(np.rot90(rgb, turns)) if turns else rgb


def is_turned(path: str) -> bool:
    """Whether the video's frames are written turned (`upright`): its first frame says."""
    with av.open(path) as container:
        stream = container.streams.video[0]
        stream.codec_context.skip_frame = "NONKEY"
        for frame in container.decode(stream):
            return round(frame.rotation / 90) % 4 != 0
    return False


def sample_times(duration: float | None, interval_s: float, max_frames: int) -> tuple[float, list[float]]:
    """Return (interval used, sample times in seconds), taking mid-points of each interval."""
    if not duration or duration <= 0:
        return interval_s, [0.0]
    interval = max(interval_s, duration / max_frames)
    times: list[float] = []
    t = interval / 2
    while t < duration and len(times) < max_frames:
        times.append(t)
        t += interval
    if not times:  # short clip (0 < duration < interval/2): one frame at the midpoint
        times.append(duration / 2)
    return interval, times


def _start_offset(stream) -> int:
    return int(stream.start_time or 0)


def _frame_seconds(frame, time_base, offset: int) -> float | None:
    """Seconds relative to the video start, or None when the frame has no timestamp."""
    if frame.pts is None or time_base is None:
        return None
    return float((frame.pts - offset) * time_base)


def _decoded(container, stream, packet_limit: int | None, skip_before: float | None = None) -> Iterator:
    """Decoded frames after a seek. With packet_limit (keyframe probing, skip_frame=NONKEY), the decoder holds
    a keyframe back for reordering until more frames arrive, and skipped frames never arrive: when keyframes are
    hundreds of packets apart nothing would come out before the limit. So the first keyframe is drained at once
    (end-of-stream flush) and the iterator ends there; the next seek resets the decoder.

    With skip_before (seconds, relative), frames shown before that time that no other frame refers to are not
    decoded: the caller drops them anyway and the frames after them do not depend on them, so the frames from
    skip_before on come out exactly as without skipping. Seeking lands on the keyframe before the window, often
    seconds earlier, so this saves much of the decoding."""
    ctx = stream.codec_context
    tb, off = stream.time_base, _start_offset(stream)
    for i, packet in enumerate(container.demux(stream)):
        if packet_limit is not None and i >= packet_limit:
            return
        if skip_before is not None:
            early = packet.pts is not None and tb is not None and float((packet.pts - off) * tb) < skip_before
            ctx.skip_frame = "NONREF" if early else "DEFAULT"
        try:
            out = packet.decode()
        except av.error.InvalidDataError:  # a damaged packet: skip it and read on, as ffmpeg does
            continue
        if packet_limit is not None and not out and packet.is_keyframe and packet.size:
            yield from stream.codec_context.decode(None)
            return
        yield from out


def _seek_frames(container, stream, t: float, packet_limit: int | None = None, skip_before: float | None = None):
    """Seek so that decoding starts at a frame at-or-before t (relative seconds).

    Some containers (e.g. MPEG-TS) seek imprecisely and may land after the target, so back off
    (1, 2, 4... s; also when the seek ran past EOF) and, as a last resort, rewind to the true beginning of the file.
    Returns (first_frame_or_None, iterator over the remaining frames).
    """
    tb = stream.time_base
    off = _start_offset(stream)
    back = 0.0
    for _ in range(MAX_SEEK_RETRIES):
        target = max(0.0, t - back)
        _seek(container, off + int(target / tb), stream=stream)
        stream.codec_context.flush_buffers()
        frames = _decoded(container, stream, packet_limit, skip_before)
        first = next(frames, None)
        if first is not None:
            pts = _frame_seconds(first, tb, off)
            if pts is None or pts <= t + SEEK_TOLERANCE_S:
                return first, frames
        if target <= 0.0:
            break
        back = max(1.0, back * 2)
    _seek(container, 0)
    stream.codec_context.flush_buffers()
    frames = _decoded(container, stream, packet_limit, skip_before)
    return next(frames, None), frames


class _CannotSeek(Exception):
    """The container refused a seek. FFmpeg reports some files' failed seeks as a bare -1, which PyAV raises as
    PermissionError(errno 1) - not an I/O problem, and the file still reads fine from the start."""


def _seek(container, offset: int, stream=None) -> None:
    try:
        if stream is None:
            container.seek(offset)
        else:
            container.seek(offset, backward=True, any_frame=False, stream=stream)
    except av.error.FFmpegError as e:
        raise _CannotSeek(str(e)) from e


def _keyframes_in_order(path: str, times: list[float]) -> Iterator[tuple[float, np.ndarray]]:
    """iter_keyframes without seeking: read the keyframes from the start and give each time the keyframe
    at-or-before it (the same frames a working seek finds, only slower)."""
    targets = sorted(times)
    container = av.open(path)
    try:
        stream = container.streams.video[0]
        ctx = stream.codec_context
        ctx.skip_frame = "NONKEY"
        tb, off = stream.time_base, _start_offset(stream)

        def keyframes():
            for packet in container.demux(stream):
                try:
                    yield from packet.decode()
                except av.error.InvalidDataError:  # a damaged packet: skip it and read on, as ffmpeg does
                    continue
                except av.error.EOFError:  # demux ends with an empty packet that already drained the decoder
                    return

        i, prev, last = 0, None, None
        for frame in keyframes():
            pts = _frame_seconds(frame, tb, off)
            if pts is None:
                continue
            while i < len(targets) and targets[i] + SEEK_TOLERANCE_S < pts:
                i += 1
                if prev is not None and prev[0] != last:
                    last = prev[0]
                    yield prev[0], upright(prev[1])
            if i >= len(targets):
                return
            prev = (pts, frame)
        if i < len(targets) and prev is not None and prev[0] != last:
            yield prev[0], upright(prev[1])
    finally:
        container.close()


def _window_in_order(path: str, start: float, end: float) -> Iterator[tuple[float, np.ndarray]]:
    """decode_window without seeking: decode from the start, skipping what nothing after `start` refers to."""
    container = av.open(path)
    try:
        stream = container.streams.video[0]
        tb, off = stream.time_base, _start_offset(stream)
        for frame in _decoded(container, stream, None, skip_before=start):
            pts = _frame_seconds(frame, tb, off)
            if pts is None:
                continue
            if pts > end:
                break
            if pts >= start:
                yield pts, upright(frame)
    finally:
        container.close()


def iter_keyframes(path: str, times: list[float]) -> Iterator[tuple[float, np.ndarray]]:
    """Open once; for each time yield (pts_seconds, RGB uint8 image) of the keyframe at-or-before it.

    Times and yielded pts are relative to the stream start. If the container seeks past the target,
    the seek is retried earlier. Frames whose pts equals the previously yielded pts are skipped, as
    are times for which no frame is found within MAX_PROBE_PACKETS packets.
    """
    container = av.open(path)
    try:
        stream = container.streams.video[0]
        stream.codec_context.skip_frame = "NONKEY"
        tb = stream.time_base
        off = _start_offset(stream)
        last_pts: float | None = None
        for k, t in enumerate(times):
            try:
                frame, _ = _seek_frames(container, stream, t, MAX_PROBE_PACKETS)
            except _CannotSeek:
                container.close()
                yield from (x for x in _keyframes_in_order(path, times[k:]) if last_pts is None or x[0] > last_pts)
                return
            if frame is None:
                continue
            pts = _frame_seconds(frame, tb, off)
            if pts is None or (last_pts is not None and pts == last_pts):
                continue
            last_pts = pts
            yield pts, upright(frame)
    finally:
        container.close()


def decode_window(path: str, start: float, end: float) -> Iterator[tuple[float, np.ndarray]]:
    """Seek to the keyframe at/before start, decode all frames, yield those with start <= pts <= end.

    start, end and yielded pts are relative to the stream start.
    """
    container = av.open(path)
    try:
        stream = container.streams.video[0]
        tb = stream.time_base
        off = _start_offset(stream)
        try:
            first, rest = _seek_frames(container, stream, max(0.0, start), skip_before=start)
        except _CannotSeek:
            container.close()
            yield from _window_in_order(path, start, end)
            return
        if first is None:
            return
        for frame in itertools.chain([first], rest):
            pts = _frame_seconds(frame, tb, off)
            if pts is None:
                continue
            if pts > end:
                break
            if pts >= start:
                yield pts, upright(frame)
    finally:
        container.close()


def remove_letterbox(
    img: np.ndarray, luma_max: int = 16, std_max: float = 4.0, max_crop_ratio: float = 0.5
) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Strip near-uniform dark rows/columns from the outside in.

    Works on 2-D (gray) or 3-D (RGB) arrays. A row/column is a bar when its mean luma <= luma_max and
    its luma std <= std_max. Returns (cropped, (top, bottom, left, right)) where the tuple is the number
    of pixels removed from each edge. If more than max_crop_ratio of the area would be removed (or
    nothing remains), returns the original image and (0, 0, 0, 0).
    """
    none = (img, (0, 0, 0, 0))
    h, w = img.shape[:2]
    if h == 0 or w == 0:
        return none
    # Fast path: the walk below stops at once unless an outermost row or column is a bar, so most frames (no bars)
    # need only those four lines; the luma of the whole frame costs far more.
    edge_rows = _luma(img[[0, h - 1]])
    if (
        not _bars(edge_rows, 1, luma_max, std_max).any()
        and not _bars(_luma(img[:, [0, w - 1]]), 0, luma_max, std_max).any()
    ):
        return none
    luma = _luma(img)
    row_bar = _bars(luma, 1, luma_max, std_max)
    top = 0
    while top < h and row_bar[top]:
        top += 1
    if top == h:
        return none
    bottom = 0
    while row_bar[h - 1 - bottom]:
        bottom += 1
    inner = luma[top : h - bottom]
    col_bar = _bars(inner, 0, luma_max, std_max)
    left = 0
    while left < w and col_bar[left]:
        left += 1
    if left == w:
        return none
    right = 0
    while col_bar[w - 1 - right]:
        right += 1
    new_area = (h - top - bottom) * (w - left - right)
    if new_area <= 0 or (1 - new_area / (h * w)) > max_crop_ratio:
        return none
    if (top, bottom, left, right) == (0, 0, 0, 0):
        return none
    return img[top : h - bottom, left : w - right], (top, bottom, left, right)


def _luma(img: np.ndarray) -> np.ndarray:
    if img.ndim == 3:
        c = img[..., :3].astype(np.float32)
        return c @ np.array([0.299, 0.587, 0.114], np.float32) if c.shape[2] == 3 else c.mean(axis=2)
    return img.astype(np.float32)


def _bars(luma: np.ndarray, axis: int, luma_max: float, std_max: float) -> np.ndarray:
    """Per row (axis=1) or column (axis=0): dark and near-uniform."""
    return (luma.mean(axis=axis) <= luma_max) & (luma.std(axis=axis) <= std_max)
