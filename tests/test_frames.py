from __future__ import annotations

import subprocess

import numpy as np
import pytest

from pmm.media.frames import decode_window, iter_keyframes, probe_video, remove_letterbox, sample_times
from pmm.scan.measure import frames_to_sample
from tests.fixtures.make_media import make_video


def test_sample_times_short_and_long():
    interval, times = sample_times(60, 5, 120)
    assert interval == 5 and len(times) == 12 and times[0] == 2.5
    interval, times = sample_times(3600, 5, 120)
    assert interval == 30 and len(times) == 120


def test_sample_times_short_clip_uses_midpoint():
    assert sample_times(1.0, 5.0, 120) == (5.0, [0.5])


def test_sample_times_unknown_duration():
    assert sample_times(None, 5, 120) == (5, [0.0])
    assert sample_times(0, 5, 120) == (5, [0.0])


@pytest.mark.parametrize("duration", [62, 60, 3600, 2000, 0, None])
def test_frames_to_sample_agrees_with_sample_times(duration):
    assert frames_to_sample(duration, 5.0, 120) == len(sample_times(duration, 5.0, 120)[1])


def test_frames_to_sample_is_at_least_one():
    assert frames_to_sample(1.0, 5.0, 120) == 1


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    return make_video(tmp_path_factory.mktemp("v") / "a.mp4", 6, fps=30, size=(320, 180), gop=30)


def test_iter_keyframes_returns_increasing_pts_without_duplicates(tmp_path):
    # 6 s at 30 fps with gop=150: keyframes only at 0 s and 5 s.
    p = make_video(tmp_path / "long_gop.mp4", 6, fps=30, size=(320, 180), gop=150)
    out = list(iter_keyframes(str(p), [0.5 + i for i in range(6)]))
    assert [round(t, 3) for t, _ in out] == [0.0, 5.0]
    img = out[0][1]
    assert img.dtype == np.uint8 and img.shape == (180, 320, 3)


def test_iter_keyframes_hits_distinct_keyframes(clip):
    out = list(iter_keyframes(str(clip), [0.5, 2.5, 4.5]))
    assert [round(t) for t, _ in out] == [0, 2, 4]


def test_decode_window_returns_frames_in_range(clip):
    frames = list(decode_window(str(clip), 2.0, 3.0))
    pts = [t for t, _ in frames]
    assert pts and min(pts) >= 2.0 and max(pts) <= 3.0
    assert len(pts) >= 25
    assert frames[0][1].shape == (180, 320, 3)


def _rng_img(h, w, seed=0):
    return np.random.default_rng(seed).integers(40, 255, size=(h, w, 3), dtype=np.uint8)


def test_remove_letterbox_strips_bars():
    core = _rng_img(360, 640)
    img = np.zeros((480, 640, 3), np.uint8)
    img[60:420] = core
    out, crop = remove_letterbox(img)
    assert crop == (60, 60, 0, 0)
    assert np.array_equal(out, core)


def test_remove_letterbox_pillarbox_and_gray():
    core = _rng_img(200, 100)[..., 0]
    img = np.zeros((200, 160), np.uint8)
    img[:, 30:130] = core
    out, crop = remove_letterbox(img)
    assert crop == (0, 0, 30, 30)
    assert np.array_equal(out, core)


@pytest.mark.parametrize("side, crop", [("top", (12, 0, 0, 0)), ("bottom", (0, 12, 0, 0)), ("left", (0, 0, 12, 0)),
                                        ("right", (0, 0, 0, 12))])
def test_remove_letterbox_finds_a_bar_on_any_one_edge(side, crop):
    """A frame with no bars skips the whole-frame work; one bar on any single edge must still be found."""
    img = _rng_img(120, 160)
    bar = {"top": np.s_[:12], "bottom": np.s_[-12:], "left": np.s_[:, :12], "right": np.s_[:, -12:]}[side]
    img[bar] = 3
    assert remove_letterbox(img)[1] == crop
    assert remove_letterbox(_rng_img(120, 160))[1] == (0, 0, 0, 0)


def test_remove_letterbox_keeps_dark_image():
    img = np.full((100, 100, 3), 5, np.uint8)
    out, crop = remove_letterbox(img)
    assert crop == (0, 0, 0, 0) and out is img


def test_remove_letterbox_too_much_removed_keeps_original():
    img = np.zeros((100, 100, 3), np.uint8)
    img[40:60] = _rng_img(20, 100)
    out, crop = remove_letterbox(img)
    assert crop == (0, 0, 0, 0) and out is img


@pytest.fixture(scope="module")
def offset_ts(tmp_path_factory):
    p = tmp_path_factory.mktemp("ts") / "off.ts"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30", "-t", "10",
        "-c:v", "libx264", "-g", "30", "-pix_fmt", "yuv420p",
        "-output_ts_offset", "100", str(p),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return p


def test_iter_keyframes_handles_stream_start_offset(offset_ts):
    out = list(iter_keyframes(str(offset_ts), [0.5, 3.5, 6.5, 9.5]))
    pts = [t for t, _ in out]
    # MPEG-TS seeks imprecisely, so only require several distinct, increasing, start-relative keyframes.
    assert len(pts) >= 3 and pts == sorted(set(pts))
    assert all(0.0 <= t <= 10.0 for t in pts)


def test_decode_window_handles_stream_start_offset(offset_ts):
    frames = list(decode_window(str(offset_ts), 3.0, 3.2))
    pts = [t for t, _ in frames]
    assert pts and min(pts) >= 3.0 and max(pts) <= 3.2
    assert 6 <= len(pts) <= 7


@pytest.mark.parametrize("start,end", [(0.0, 0.2), (0.5, 0.6)])
def test_decode_window_near_beginning_with_offset(offset_ts, start, end):
    pts = [t for t, _ in decode_window(str(offset_ts), start, end)]
    assert pts and min(pts) >= start and max(pts) <= end
    assert 4 <= len(pts) <= 7


def test_iter_keyframes_offset_yields_keyframe_at_or_before_time(offset_ts):
    out = list(iter_keyframes(str(offset_ts), [1.5, 5.5, 9.5]))
    assert len(out) == 3
    for (t, _), want in zip(out, [1.5, 5.5, 9.5], strict=True):
        assert want - 1.1 <= t <= want + 1e-3


def test_probe_video_duration_is_relative_with_offset(offset_ts):
    assert 9.5 <= probe_video(str(offset_ts)).duration <= 10.5


@pytest.mark.parametrize("gop", [250, 300, 600])
def test_iter_keyframes_with_keyframes_many_packets_apart(tmp_path, gop):
    # 40 s at 30 fps: keyframes every gop/30 s (8.3 / 10 / 20 s), i.e. at least MAX_PROBE_PACKETS (300) packets
    # apart for the larger gops. The decoder holds a keyframe back for reordering until more frames arrive, so
    # every keyframe must still come out, not only the last one at end of file.
    p = make_video(tmp_path / f"gop{gop}.mp4", 40, fps=30, size=(320, 180), gop=gop)
    key_s = gop / 30
    expected = sorted({round(int(t // key_s) * key_s, 1) for t in [2.5 + 5 * i for i in range(8)]})
    out = list(iter_keyframes(str(p), [2.5 + 5 * i for i in range(8)]))
    assert [round(t, 1) for t, _ in out] == expected


def test_probe_reports_the_sound_bit_rate_or_a_typical_one(tmp_path):
    def make(name, *audio):
        p = tmp_path / name
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "testsrc2=size=320x180:rate=30", *(["-f", "lavfi", "-i", "sine=f=440"] if audio else []),
                        "-t", "3", "-c:v", "libx264", *audio, str(p)], check=True)
        return str(p)

    assert probe_video(make("none.mp4")).audio_bps == 0
    aac = probe_video(make("aac.mp4", "-c:a", "aac", "-b:a", "128k")).audio_bps
    assert 60_000 < aac < 200_000  # reported by the container
    assert probe_video(make("flac.mkv", "-c:a", "flac")).audio_bps == 1_500_000  # not reported: typical lossless


def test_audio_rate_when_the_sound_has_no_decoder():
    """PyAV gives a sound stream with no decoder (e.g. a new iPhone audio codec) no codec_context, and then
    any attribute read on the stream raises AttributeError. Such a video must still be analyzed."""
    from types import SimpleNamespace

    from pmm.media.frames import _LOSSY_BPS, _audio_bps

    class NoDecoder:
        codec_context = None

        def __getattr__(self, name):
            raise AttributeError(f"'AudioStream' object has no attribute '{name}'")

    container = SimpleNamespace(streams=SimpleNamespace(audio=[NoDecoder()]))
    assert _audio_bps(container) == _LOSSY_BPS


def _zero_keyframes(src, dst, which):
    """Copy src with the given keyframe packets overwritten by zeros (a damaged spot in a real file)."""
    import av

    with av.open(str(src)) as c:
        keys = [(p.pos, p.size) for p in c.demux(c.streams.video[0]) if p.is_keyframe and p.size]
    data = bytearray(open(src, "rb").read())
    for k in which:
        pos, size = keys[k]
        data[pos:pos + size] = bytes(size)
    open(dst, "wb").write(data)
    return str(dst)


@pytest.fixture
def gop_video(tmp_path):
    p = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=20:s=320x240:r=25",
                    "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", str(p)], check=True)
    return p


def test_a_damaged_keyframe_skips_only_that_time(gop_video, tmp_path):
    """ffmpeg reads past a broken packet; one damaged spot must not throw the whole video away. The time
    whose keyframe is damaged gets the keyframe before it instead."""
    bad = _zero_keyframes(gop_video, tmp_path / "bad.mp4", [7])
    _, times = sample_times(20, 5, 120)  # 2.5, 7.5, 12.5, 17.5 -> keyframes 2, 7 (damaged), 12, 17
    got = [round(pts, 2) for pts, _ in iter_keyframes(bad, times)]
    assert got == [2.0, 6.0, 12.0, 17.0]


def test_decode_window_reads_past_a_damaged_packet(gop_video, tmp_path):
    bad = _zero_keyframes(gop_video, tmp_path / "bad.mp4", [7])
    got = [pts for pts, _ in decode_window(bad, 6.0, 9.0)]
    assert got and max(got) > 8.0


@pytest.mark.parametrize("name, codec", [("b.mp4", ["libx264", "-bf", "3", "-b_strategy", "0"]),
                                         ("b.avi", ["mpeg4", "-bf", "2", "-q:v", "4"])])
def test_decode_window_skipping_early_frames_gives_the_same_frames(tmp_path, name, codec):
    """Frames before the window that nothing refers to are skipped (faster); the frames in the window must be
    exactly those of decoding the whole video from the start."""
    import av

    p = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=d=12:s=320x240:r=25",
                    "-c:v", codec[0], "-g", "250", *codec[1:], "-pix_fmt", "yuv420p", str(p)], check=True)
    with av.open(str(p)) as c:
        s = c.streams.video[0]
        off = s.start_time or 0
        every = [(float((f.pts - off) * s.time_base), f.to_ndarray(format="rgb24")) for f in c.decode(s)]
    for start, end in [(7.0, 8.0), (3.02, 3.3), (0.0, 0.5), (9.96, 9.96)]:
        want = [(t, a) for t, a in every if start <= t <= end]
        got = list(decode_window(str(p), start, end))
        assert [t for t, _ in got] == [t for t, _ in want]
        assert all(np.array_equal(a, b) for (_, a), (_, b) in zip(got, want, strict=True))


class _NoSeek:
    """A container whose seek fails the way FFmpeg reports it for some files: a bare -1, which PyAV turns into
    PermissionError(errno 1). Everything else is the real container."""

    def __init__(self, real):
        self._real = real

    def seek(self, *a, **k):
        import av

        av.error.err_check(-1)

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def no_seek(monkeypatch):
    import av

    real_open = av.open
    monkeypatch.setattr(av, "open", lambda *a, **k: _NoSeek(real_open(*a, **k)))


def test_iter_keyframes_reads_in_order_when_the_video_cannot_seek(clip):
    want = list(iter_keyframes(str(clip), [0.5, 2.5, 4.5]))
    import av

    real_open = av.open
    av.open = lambda *a, **k: _NoSeek(real_open(*a, **k))
    try:
        got = list(iter_keyframes(str(clip), [0.5, 2.5, 4.5]))
    finally:
        av.open = real_open
    assert [t for t, _ in got] == [t for t, _ in want]
    assert all(np.array_equal(a, b) for (_, a), (_, b) in zip(got, want, strict=True))


def test_decode_window_reads_in_order_when_the_video_cannot_seek(clip, no_seek):
    got = list(decode_window(str(clip), 2.0, 3.0))
    pts = [t for t, _ in got]
    assert pts and min(pts) >= 2.0 and max(pts) <= 3.0 and len(pts) >= 25


def test_reading_in_order_up_to_the_end_of_the_video(clip, no_seek):
    # 5.9 s lies after the last keyframe (5 s): the in-order read runs to the end of the file
    got = list(iter_keyframes(str(clip), [0.5, 5.9]))
    assert [round(t) for t, _ in got] == [0, 5]
    assert [round(t, 1) for t, _ in decode_window(str(clip), 5.5, 9.0)][-1] >= 5.9
