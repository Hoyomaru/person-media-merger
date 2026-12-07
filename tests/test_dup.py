from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess

import pytest
from PIL import Image

from pmm.analysis.pipeline import analyze
from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.dup.exact import find_exact
from pmm.dup.groups import write_groups
from pmm.dup.keep import suggest_keep
from pmm.dup.video import find_video_dups
from pmm.dup.visual import find_visual_images
from pmm.scan.scanner import scan_roots
from tests.fixtures.make_media import make_image, make_video
from tests.test_pipeline import fakes


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    base = default_settings([Root("R", str(root), "unsorted")])
    settings = dataclasses.replace(
        base,
        data_dir=tmp_path / "data",
        analysis=dataclasses.replace(
            base.analysis, decode_workers=0, io_threads=2, gpu_threads=1,
            frame_interval_s=1.0,  # test override: default 5 s cannot give enough frames from short clips
        ),
        dup=dataclasses.replace(base.dup, partial_min_frames=3),  # test override: default is 10 frames
    )
    conn = open_db(settings.data_dir / "pmm.sqlite")
    yield root, settings, conn
    conn.close()


# Frames come from keyframes only, so the clips are encoded with a keyframe every 1-2 s.
def prepare(env):
    _, settings, conn = env
    scan_roots(conn, settings)
    analyze(conn, settings, fakes())


def groups(conn, kind):
    out = []
    for g in conn.execute("SELECT id, status FROM dup_groups WHERE kind=? ORDER BY id", (kind,)):
        mem = conn.execute(
            "SELECT f.rel_path, m.role, m.detail FROM dup_members m JOIN files f ON f.id=m.file_id "
            "WHERE m.group_id=? ORDER BY f.rel_path", (g["id"],)
        ).fetchall()
        out.append((g["status"], [(m["rel_path"], m["role"]) for m in mem], [json.loads(m["detail"]) for m in mem]))
    return out


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *map(str, args)], check=True)


def test_exact_images_by_full_hash(env):
    root, settings, conn = env
    make_image(root / "a.png", seed=1)
    shutil.copy(root / "a.png", root / "b.png")
    make_image(root / "c.png", seed=2)
    prepare(env)
    assert find_exact(conn, settings) == 1
    (status, members, _), = groups(conn, "exact")
    assert status == "open"
    assert [m[0] for m in members] == ["a.png", "b.png"]
    assert sorted(m[1] for m in members) == ["keep", "retreat"]


def test_exact_videos_confirmed_by_full_hash(env):
    root, settings, conn = env
    make_video(root / "a.mp4", 3, size=(1280, 720), gop=1)
    shutil.copy(root / "a.mp4", root / "b.mp4")
    shutil.copy(root / "a.mp4", root / "c.mp4")
    assert (root / "a.mp4").stat().st_size > 1_600_000  # gaps between the five 256 KB fingerprint chunks
    prepare(env)
    # same size and same 5-point fp, but c differs between two fingerprint chunks (changed after analysis)
    data = bytearray((root / "c.mp4").read_bytes())
    data[300_000] ^= 0xFF
    (root / "c.mp4").write_bytes(bytes(data))
    assert len({r["fp"] for r in conn.execute("SELECT fp FROM files")}) == 1
    assert find_exact(conn, settings) == 1
    (_, members, _), = groups(conn, "exact")
    assert [m[0] for m in members] == ["a.mp4", "b.mp4"]


def test_visual_images_resized_jpeg_grouped(env):
    root, settings, conn = env
    make_image(root / "orig.png", size=(640, 480), seed=3)
    Image.open(root / "orig.png").resize((480, 360)).save(root / "small.jpg", quality=80)
    make_image(root / "other.png", size=(640, 480), seed=4)
    shutil.copy(root / "other.png", root / "other_copy.png")
    prepare(env)
    assert find_exact(conn, settings) == 1  # other.png / other_copy.png
    assert find_visual_images(conn, settings) == 1  # the exact pair is not repeated as visual
    (_, members, _), = groups(conn, "visual")
    assert members == [("orig.png", "keep"), ("small.jpg", "retreat")]  # orig has more pixels


def test_video_reencode_is_video_dup(env):
    root, settings, conn = env
    src = make_video(root.parent / "src.mp4", 12)
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 18, "-g", 30, root / "hq.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 60, root / "lq.mp4")
    prepare(env)
    assert find_video_dups(conn, settings) == 1
    (_, members, details), = groups(conn, "video")
    assert [m[0] for m in members] == ["hq.mp4", "lq.mp4"]
    assert sorted(m[1] for m in members) == ["keep", "retreat"]
    assert details[0]["matches"][0]["matched_frames"] >= 3
    assert groups(conn, "partial") == []


def test_video_trimmed_is_partial_not_full(env):
    root, settings, conn = env
    src = make_video(root.parent / "src.mp4", 20, pattern="mandelbrot")
    shutil.copy(src, root / "full.mp4")
    ffmpeg("-ss", 5, "-i", src, "-t", 10, "-c:v", "libx264", "-g", 30, root / "cut.mp4")
    prepare(env)
    find_video_dups(conn, settings)
    assert groups(conn, "video") == []
    (_, members, details), = groups(conn, "partial")
    assert [m[0] for m in members] == ["cut.mp4", "full.mp4"]
    assert all(m[1] == "undecided" for m in members)  # never auto-candidates for retreat
    assert abs(abs(details[0]["matches"][0]["offset"]) - 5) <= 1.5


def test_unrelated_videos_not_grouped(env):
    root, settings, conn = env
    make_video(root / "a.mp4", 8, pattern="testsrc2")
    make_video(root / "b.mp4", 8, pattern="mandelbrot")
    prepare(env)
    assert find_video_dups(conn, settings) == 0
    assert groups(conn, "video") == [] and groups(conn, "partial") == []


def test_suggest_keep_prefers_resolution_then_size_then_person_root():
    roots = {
        "P": Root("P", r"\\nas\p", "person"),
        "G": Root("G", r"\\nas\g", "genre"),
        "U": Root("U", r"\\nas\u", "unsorted"),
    }

    def m(id, w=100, h=100, size=10, root="U", mtime_ns=5):
        return {"id": id, "width": w, "height": h, "size": size, "root": root, "mtime_ns": mtime_ns}

    assert suggest_keep([m(1, 100, 100, 999, "P"), m(2, 200, 100, 1, "U")], roots) == 2  # pixels first
    assert suggest_keep([m(1, size=10, root="P"), m(2, size=20, root="U")], roots) == 2  # then size (data/pixel)
    assert suggest_keep([m(1, root="U"), m(2, root="G"), m(3, root="P")], roots) == 3  # person > genre > unsorted
    assert suggest_keep([m(1, root="U"), m(2, root="G")], roots) == 2
    assert suggest_keep([m(1, mtime_ns=9), m(2, mtime_ns=3)], roots) == 2  # older mtime
    assert suggest_keep([m(4), m(3)], roots) == 3  # id as the last tie-break


def test_rerun_does_not_duplicate_groups(env):
    root, settings, conn = env
    make_image(root / "a.png", seed=1)
    shutil.copy(root / "a.png", root / "b.png")
    make_image(root / "x.png", seed=7)
    shutil.copy(root / "x.png", root / "y.png")
    prepare(env)
    assert find_exact(conn, settings) == 2
    assert find_exact(conn, settings) == 2
    assert len(groups(conn, "exact")) == 2
    # a decided group survives untouched and is not recreated; open ones are rebuilt
    gid = conn.execute(
        "SELECT g.id FROM dup_groups g JOIN dup_members m ON m.group_id=g.id JOIN files f ON f.id=m.file_id "
        "WHERE f.rel_path='a.png'"
    ).fetchone()[0]
    conn.execute("UPDATE dup_groups SET status='decided' WHERE id=?", (gid,))
    fg = conn.execute("INSERT INTO dup_groups (kind, status) VALUES ('framegrab','open')").lastrowid
    conn.commit()
    before = groups(conn, "exact")
    assert find_exact(conn, settings) == 1  # only x/y recreated
    after = groups(conn, "exact")
    assert len(after) == 2
    assert [g for g in after if g[0] == "decided"] == [g for g in before if g[0] == "decided"]
    assert conn.execute("SELECT COUNT(*) FROM dup_groups WHERE id=?", (fg,)).fetchone()[0] == 1


def test_short_reencodes_are_video_dup_with_default_settings(env):
    root, settings, conn = env
    settings = dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, frame_interval_s=5.0),
                                   dup=dataclasses.replace(settings.dup, partial_min_frames=10))  # defaults
    # same keyframe grid (every 5 s) so both sample the same instants; frames snap to keyframes
    src = make_video(root.parent / "src.mp4", 20)
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 18, "-g", 150, root / "a.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 150, root / "b.mp4")
    scan_roots(conn, settings)
    analyze(conn, settings, fakes())
    assert find_video_dups(conn, settings) == 1
    assert len(groups(conn, "video")) == 1 and groups(conn, "partial") == []


def test_short_unrelated_videos_not_grouped_with_default_settings(env):
    root, settings, conn = env
    settings = dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, frame_interval_s=5.0),
                                   dup=dataclasses.replace(settings.dup, partial_min_frames=10))
    make_video(root / "a.mp4", 20, gop=30, pattern="testsrc2")
    make_video(root / "b.mp4", 20, gop=30, pattern="mandelbrot")
    scan_roots(conn, settings)
    analyze(conn, settings, fakes())
    assert find_video_dups(conn, settings) == 0


def _black_then(path, pattern, seconds=1.5):
    ffmpeg("-f", "lavfi", "-i", "color=c=black:s=640x360:r=30:d=3",
           "-f", "lavfi", "-t", seconds, "-i", f"{pattern}=size=640x360:rate=30",
           "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]",
           "-c:v", "libx264", "-g", 30, "-pix_fmt", "yuv420p", path)


def test_unrelated_clips_opening_on_black_not_grouped_with_default_settings(env):
    root, settings, conn = env
    settings = dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, frame_interval_s=5.0),
                                   dup=dataclasses.replace(settings.dup, partial_min_frames=10))
    _black_then(root / "a.mp4", "testsrc2")
    _black_then(root / "b.mp4", "mandelbrot")
    scan_roots(conn, settings)
    analyze(conn, settings, fakes())
    stats = {}
    assert find_video_dups(conn, settings, stats) == 0
    assert stats["skipped_degenerate"] >= 2


def test_rerun_keeps_video_and_partial_groups(env):
    root, settings, conn = env
    src = make_video(root.parent / "src.mp4", 12)
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 18, "-g", 30, root / "hq.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 60, root / "lq.mp4")
    msrc = make_video(root.parent / "m.mp4", 20, pattern="mandelbrot")
    shutil.copy(msrc, root / "mfull.mp4")
    ffmpeg("-ss", 5, "-i", msrc, "-t", 10, "-c:v", "libx264", "-g", 30, root / "mcut.mp4")
    prepare(env)
    assert find_video_dups(conn, settings) == 2
    first = (groups(conn, "video"), groups(conn, "partial"))
    assert find_video_dups(conn, settings) == 2
    assert (groups(conn, "video"), groups(conn, "partial")) == first
    assert len(first[0]) == 1 and len(first[1]) == 1


def test_dups_cli_smoke(env, tmp_path, capsys):
    from pmm.cli import main

    root, settings, conn = env
    make_image(root / "a.png", seed=1)
    shutil.copy(root / "a.png", root / "b.png")
    prepare(env)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "data_dir = '" + str(settings.data_dir) + "'\n[[roots]]\nname = 'R'\npath = '" + str(root)
        + "'\nkind = 'unsorted'\n",
        encoding="utf-8",
    )
    assert main(["dups", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "exact=1" in out and "visual=0" in out and "video=0" in out and "partial=0" in out
    for phase in ("完全一致", "見た目の画像", "動画（候補探し）"):  # each phase leaves a line with its time
        assert f"[{phase}] " in out
    assert "... candidates: loaded " in out and "... candidates: scored " in out


def test_identical_videos_are_exact_only_not_video_group(env):
    root, settings, conn = env
    make_video(root / "a.mp4", 6)
    shutil.copy(root / "a.mp4", root / "b.mp4")
    prepare(env)
    assert find_exact(conn, settings) == 1
    assert find_video_dups(conn, settings) == 0
    assert groups(conn, "video") == [] and groups(conn, "partial") == []


def test_high_fanout_frames_are_ignored(env, monkeypatch):
    import pmm.dup.video as video

    root, settings, conn = env
    src = make_video(root.parent / "src.mp4", 12)
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 18, "-g", 30, root / "a.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 30, root / "b.mp4")
    prepare(env)
    monkeypatch.setattr(video, "MAX_FRAME_FANOUT", 0)  # every frame matching another video is "generic"
    stats = {}
    assert find_video_dups(conn, settings, stats) == 0
    assert stats["skipped_fanout"] > 0


def test_oversize_visual_group_is_not_pre_checked_and_page_warns(tmp_path, make_web_client):
    from dataclasses import replace

    from pmm.config import WebSettings
    from pmm.dup.groups import OVERSIZE_GROUP, write_groups
    from tests.test_move import Env

    env = Env(tmp_path)
    env.settings = replace(env.settings, web=WebSettings(port=8765))
    ids = [env.add("person", f"p{i}.jpg", f"x{i}".encode()) for i in range(OVERSIZE_GROUP + 1)]
    small = [env.add("person", f"s{i}.jpg", f"y{i}".encode()) for i in range(2)]
    assert write_groups(env.conn, env.settings, "visual", [(ids, {}), (small, {})], max_suggest=OVERSIZE_GROUP) == 2
    roles = {}
    for r in env.conn.execute("SELECT m.file_id, m.role FROM dup_members m"):
        roles[r[0]] = r[1]
    assert {roles[i] for i in ids} == {"undecided"}
    assert {roles[i] for i in small} == {"keep", "retreat"}
    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite")
    body = web.get("/dups?lane=attention").text  # an oversize group has no suggestion: the attention lane
    assert body.count('data-oversize="1"') == 1


def _defaults(settings):
    return dataclasses.replace(settings, analysis=dataclasses.replace(settings.analysis, frame_interval_s=5.0),
                               dup=dataclasses.replace(settings.dup, partial_min_frames=10))


class ThumbDino:
    """Fake DINOv2 that keeps similarity: a 24x16 gray thumbnail, centred and normalized (384 values)."""

    def embed(self, batch):
        import cv2
        import numpy as np

        out = []
        for b in batch:
            g = cv2.resize(cv2.cvtColor(b, cv2.COLOR_RGB2GRAY), (24, 16), interpolation=cv2.INTER_AREA)
            v = g.astype(np.float32).ravel()
            v -= v.mean()
            out.append(v / (np.linalg.norm(v) + 1e-6))
        return np.stack(out) if out else np.zeros((0, 384), np.float32)


def _analyze_similar(conn, settings):
    from pmm.analysis.pipeline import Models
    from tests.test_pipeline import FakeFace

    scan_roots(conn, settings)
    analyze(conn, settings, Models(FakeFace(), ThumbDino()))


def _cuda() -> bool:
    import onnxruntime as ort

    from pmm.analysis.models import preload_cuda

    preload_cuda()
    return "CUDAExecutionProvider" in ort.get_available_providers()


@pytest.fixture(params=[True, False], ids=["gpu", "cpu"])
def gpu(request):
    """Run a DINOv2 test with the GPU search and with the CPU search."""
    if request.param and not _cuda():
        pytest.skip("no CUDA")
    return request.param


def _gpu_setting(settings, gpu):
    return dataclasses.replace(settings, dup=dataclasses.replace(settings.dup, gpu_search=gpu))


def _with_store(conn, settings, stats=None, gpu=True, note=None):
    from pmm.analysis.store import FeatureStore

    settings = _gpu_setting(settings, gpu)
    with FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384, read_only=True) as store:
        return find_video_dups(conn, settings, stats, store=store, note=note)


def test_reencode_with_shifted_keyframes_is_found_by_exact_instant_check(env, gpu):
    # The original has a keyframe every 10 s, the re-encode every 1.6 s at another size: their stored
    # keyframes sit at different instants, so the frames compared at the keyframes differ. The candidate is
    # found anyway and confirmed by decoding both videos at the same instants.
    root, settings, conn = env
    settings = _defaults(settings)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-t", 40, "-c:v", "libx264", "-g", 300,
           "-pix_fmt", "yuv420p", root / "orig.mp4")
    ffmpeg("-i", root / "orig.mp4", "-vf", "scale=480:270", "-c:v", "libx264", "-crf", 30, "-g", 48,
           root / "re.mp4")
    _analyze_similar(conn, settings)
    stats = {}
    assert _with_store(conn, settings, stats, gpu=gpu) == 1
    (_, members, details), = groups(conn, "video")
    assert [m[0] for m in members] == ["orig.mp4", "re.mp4"]
    m = details[0]["matches"][0]
    assert m["passed"] == m["checked"] >= 3 and abs(m["offset"]) < 0.1
    assert stats["checked"] == 1
    # a second run reads nothing: the result is remembered while both files are unchanged
    stats = {}
    assert _with_store(conn, settings, stats, gpu=gpu) == 1
    assert stats["checked"] == 0 and stats["matched"] == 1


def test_unrelated_videos_with_shifted_keyframes_not_grouped(env, gpu):
    root, settings, conn = env
    settings = _defaults(settings)
    make_video(root / "a.mp4", 30, gop=300, pattern="testsrc2")
    make_video(root / "b.mp4", 30, gop=48, pattern="mandelbrot")
    _analyze_similar(conn, settings)
    stats = {}
    assert _with_store(conn, settings, stats, gpu=gpu) == 0
    assert groups(conn, "video") == [] and groups(conn, "partial") == []


def test_remembered_check_is_redone_when_the_threshold_changes(env, gpu):
    root, settings, conn = env
    settings = _defaults(settings)
    src = make_video(root.parent / "src.mp4", 20)
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 18, "-g", 150, root / "a.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 48, root / "b.mp4")
    _analyze_similar(conn, settings)
    stats = {}
    assert _with_store(conn, settings, stats, gpu=gpu) == 1 and stats["checked"] == 1
    stricter = dataclasses.replace(settings, dup=dataclasses.replace(settings.dup, video_phash_max_distance=6))
    stats = {}
    _with_store(conn, stricter, stats, gpu=gpu)
    assert stats["checked"] == 1  # not taken from the remembered result of the other threshold


def test_approximate_index_for_large_libraries_finds_the_same_pair(env, monkeypatch):
    import pmm.dup.video as video

    root, settings, conn = env
    settings = _defaults(settings)
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30", "-t", 40, "-c:v", "libx264", "-g", 300,
           "-pix_fmt", "yuv420p", root / "orig.mp4")
    ffmpeg("-i", root / "orig.mp4", "-vf", "scale=480:270", "-c:v", "libx264", "-crf", 30, "-g", 48,
           root / "re.mp4")
    _analyze_similar(conn, settings)
    monkeypatch.setattr(video, "FLAT_MAX", 1)  # use the IVF index even for these few frames
    assert _with_store(conn, settings, gpu=False) == 1  # the CPU index is what this tests


# Hit times (ta, tb) of a real 205 s video and its 4K re-encode (NAS test set). The video repeats similar
# scenes, so DINOv2 also pairs frames of different moments; the free vote picked -27 s by a hit or two.
_REPEATING_SCENES_HITS = {
    (0.0, 0.0), (0.0, 93.8), (10.6, 93.8), (21.2, 0.0), (21.2, 20.9), (21.2, 93.8), (31.9, 31.3), (45.8, 125.1),
    (51.4, 52.1), (51.4, 104.3), (65.3, 41.7), (65.3, 114.7), (69.8, 114.7), (80.9, 73.0), (84.3, 52.1),
    (84.3, 104.3), (100.1, 73.0), (100.1, 125.1), (122.5, 73.0), (122.5, 125.1), (125.8, 73.0), (125.8, 125.1),
    (139.9, 0.0), (139.9, 52.1), (139.9, 93.8), (139.9, 104.3), (155.4, 73.0), (155.4, 125.1), (155.4, 156.4),
    (171.5, 73.0), (171.5, 125.1), (171.5, 156.4), (181.7, 20.9), (191.9, 104.3), (202.2, 0.0), (202.2, 93.8),
}


def test_same_length_videos_take_the_no_shift_offset_first():
    from pmm.dup.video import _choose_offset

    offset, support = _choose_offset(_REPEATING_SCENES_HITS, 10.4, same_length=True, need_full=3)
    assert abs(offset) < 3 and support >= 5


def test_videos_of_different_length_still_vote_freely():
    from pmm.dup.video import _choose_offset

    hits = {(t, t + 40.0) for t in (0.0, 5.0, 10.0, 15.0)} | {(0.0, 0.0)}
    offset, support = _choose_offset(hits, 3.0, same_length=False, need_full=3)
    assert abs(offset - 40.0) < 0.5 and support == 4


def _q(value):
    import json
    from pmm.dup.detail import SCALES
    return json.dumps({str(s): value for s in SCALES})


def test_enlarged_copy_counts_at_its_source_size_and_the_original_is_kept():
    roots = {"U": Root("U", r"\\nas\u", "unsorted")}
    common = {"root": "U", "mtime_ns": 5, "fp": "f", "detail_fp": "f"}
    orig = {"id": 1, "width": 1920, "height": 1080, "size": 74, "detail_q": _q(0.67), **common}
    up4k = {"id": 2, "width": 3840, "height": 2160, "size": 113, "detail_q": _q(0.10), **common}
    real4k = dict(up4k, id=3, detail_q=_q(0.69))
    assert suggest_keep([orig, up4k], roots) == 1  # same detail: more data per pixel
    assert suggest_keep([orig, real4k], roots) == 3  # true 4K: more detail
    assert suggest_keep([orig, dict(up4k, detail_q=None)], roots) == 2  # not measured: nominal size, as before
    assert suggest_keep([orig, dict(up4k, detail_fp="old")], roots) == 2  # measured on older content: ignored
    soft = dict(up4k, detail_q=_q(0.2))
    assert suggest_keep([orig, soft], roots) == 2  # a soft photo is not called enlarged
    near = dict(up4k, width=2560, height=1440, detail_q=_q(0.05))
    assert suggest_keep([orig, near], roots) == 2  # x1.33: too close to judge, the larger stays
    wide = dict(up4k, width=3840, height=1600)
    assert suggest_keep([orig, wide], roots) == 2  # other aspect ratio (a crop): no single scale


def test_detail_measure_tells_enlarged_frames_from_native(tmp_path):
    import cv2
    from pmm.dup.detail import UPSCALE_Q, qcurve

    p = tmp_path / "m.png"
    ffmpeg("-f", "lavfi", "-i", "mandelbrot=size=1280x720:rate=30", "-ss", 3, "-frames:v", 1, p)
    native = cv2.cvtColor(cv2.imread(str(p)), cv2.COLOR_BGR2GRAY)
    small = cv2.resize(native, (640, 360), interpolation=cv2.INTER_AREA)
    enlarged = cv2.resize(small, (1280, 720), interpolation=cv2.INTER_LANCZOS4)
    assert qcurve(native)[0.5] > 0.5
    assert qcurve(enlarged)[0.5] < UPSCALE_Q
    assert qcurve(native[:40, :40]) is None  # too small to say


def test_video_group_keeps_the_original_over_its_upscaled_reencode(env, gpu):
    root, settings, conn = env
    settings = _defaults(settings)
    ffmpeg("-f", "lavfi", "-i", "mandelbrot=size=640x360:rate=30", "-t", 12, "-c:v", "libx264", "-crf", 18,
           "-g", 60, "-pix_fmt", "yuv420p", root / "orig.mp4")
    ffmpeg("-i", root / "orig.mp4", "-vf", "scale=1280:720:flags=lanczos", "-c:v", "libx264", "-crf", 14, "-g", 60,
           root / "up.mp4")
    _analyze_similar(conn, settings)
    assert _with_store(conn, settings, gpu=gpu) == 1
    (_, members, details), = groups(conn, "video")
    roles = dict(members)
    assert roles == {"orig.mp4": "keep", "up.mp4": "retreat"}
    up = next(d for (name, _), d in zip(members, details, strict=True) if name == "up.mp4")
    assert up["effective_pixels"] == 640 * 360


def test_unreadable_image_is_remembered_but_nas_trouble_is_retried(tmp_path, env):
    import errno
    from PIL import UnidentifiedImageError

    from pmm.dup.detail import _io_trouble, measure

    assert not _io_trouble(UnidentifiedImageError("cannot identify image file"))
    assert not _io_trouble(OSError("image file is truncated"))
    assert _io_trouble(OSError(errno.EIO, "I/O error"))
    assert _io_trouble(ConnectionResetError())
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image at all")
    assert measure((1, str(bad), "image", None)) == {"id": 1, "q": None, "error": ""}  # stored, not re-read
    missing = measure((2, str(tmp_path / "gone.jpg"), "image", None))
    assert missing["error"]  # FileNotFoundError: the NAS may be back next run


def test_video_data_per_pixel_is_counted_per_second():
    roots = {"U": Root("U", r"\\nas\u", "unsorted")}
    a = {"id": 1, "width": 100, "height": 100, "size": 100, "duration": 10.0, "root": "U", "mtime_ns": 5}
    b = {"id": 2, "width": 100, "height": 100, "size": 105, "duration": 10.9, "root": "U", "mtime_ns": 5}
    assert suggest_keep([a, b], roots) == 1  # b is larger only because it is longer


def test_a_crashing_file_does_not_stop_or_lose_the_others(env, monkeypatch):
    import pmm.dup.detail as detail
    import pmm.pool
    from tests.pool_fixtures import BreakingPools

    root, settings, conn = env
    for i in range(6):
        make_image(root / f"i{i}.png", (320, 240), seed=i)
    prepare(env)  # images get their fingerprint when analyzed
    ids = [r[0] for r in conn.execute("SELECT id FROM files ORDER BY id")]
    crasher = ids[2]
    pools = BreakingPools(lambda job: job[0] == crasher)  # kills the worker every time, alone too
    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", pools)
    stats = detail.ensure(conn, settings, ids, workers=2)
    assert stats["measured"] == 6
    assert [p.jobs for p in pools.pools if p.max_workers == 1 and p.jobs[0][0] == crasher]  # tried alone
    rows = {r["id"]: r for r in conn.execute("SELECT id, fp, detail_fp, detail_q FROM files")}
    assert all(r["detail_fp"] == r["fp"] for r in rows.values())  # every file stored, the crasher as unmeasurable
    assert rows[crasher]["detail_q"] is None


def _video_row(conn, name, size, codec="h264", w=1920, h=1080, duration=60.0, audio_bps=128_000):
    return conn.execute(
        "INSERT INTO files (root, rel_path, kind, size, duration, width, height, codec, audio_bps, analysis_state)"
        " VALUES ('R', ?, 'video', ?, ?, ?, ?, ?, ?, 'done')", (name, size, duration, w, h, codec, audio_bps)
    ).lastrowid


def test_only_clear_bitrate_outliers_are_reported(env):
    import random

    from pmm.dup.bitrate import find_outliers

    _, _, conn = env
    rng = random.Random(0)
    for i in range(200):  # ordinary 1080p H.264: 4-12 Mbps over a minute
        _video_row(conn, f"n{i}.mp4", int(rng.uniform(4e6, 12e6) / 8 * 60))
    high = _video_row(conn, "high.mp4", int(80e6 / 8 * 60))  # 80 Mbps: about 10x the median
    mild = _video_row(conn, "mild.mp4", int(16e6 / 8 * 60))  # 16 Mbps: high, but not absurd
    hevc = _video_row(conn, "hevc.mp4", int(80e6 / 8 * 60), codec="hevc")  # its group is too small to judge
    conn.commit()
    out = find_outliers(conn)
    assert high in out and out[high] >= 8
    assert mild not in out and hevc not in out
    assert len(out) == 1


def test_keep_prefers_a_normal_bitrate_over_an_outlier_of_the_same_resolution():
    roots = {"U": Root("U", r"\\nas\u", "unsorted")}
    normal = {"id": 1, "width": 1920, "height": 1080, "size": 100, "duration": 60.0, "root": "U", "mtime_ns": 5}
    bloated = dict(normal, id=2, size=900)
    assert suggest_keep([normal, bloated], roots) == 2  # without the outlier list: more data wins
    assert suggest_keep([normal, bloated], roots, outliers={2}) == 1
    assert suggest_keep([dict(normal, width=640, height=360), bloated], roots, outliers={2}) == 2  # more detail wins


def test_bitrate_judgement_is_per_resolution_class_and_spares_sound_heavy_small_videos(env):
    import random

    from pmm.dup.bitrate import find_outliers

    _, _, conn = env
    rng = random.Random(1)
    for i in range(100):  # 240p and 480p classes, each with its own normal rate
        _video_row(conn, f"s{i}.mp4", int(rng.uniform(0.3e6, 0.6e6) / 8 * 60), w=426, h=240)
        _video_row(conn, f"m{i}.mp4", int(rng.uniform(1e6, 2e6) / 8 * 60), w=854, h=480)
    lossless_sound = _video_row(conn, "flac.mkv", int((0.45e6 + 1.4e6) / 8 * 60), w=426, h=240,
                                audio_bps=1_500_000)  # FLAC in Matroska: the typical lossless rate
    bloated_240 = _video_row(conn, "bloat.mp4", int(6e6 / 8 * 60), w=426, h=240)
    tiny = _video_row(conn, "tiny.mp4", int(5e6 / 8 * 60), w=176, h=144)  # below the smallest judged size
    short = _video_row(conn, "short.mp4", int(20e6 / 8 * 3), w=854, h=480, duration=3.0)  # 3 s: not judged
    _video_row(conn, "nulls.mp4", None)  # no size: skipped, no error
    conn.commit()
    out = find_outliers(conn)
    assert bloated_240 in out
    assert lossless_sound not in out and tiny not in out and short not in out


def test_outlier_label_reaches_the_group_detail(env):
    root, settings, conn = env
    ids = [_video_row(conn, f"v{i}.mp4", 1000 + i) for i in range(2)]
    conn.commit()
    write_groups(conn, settings, "video", [(ids, {})], bitrate_outliers={ids[1]: 9.5})
    (_, members, details), = groups(conn, "video")
    assert dict(members) == {"v0.mp4": "keep", "v1.mp4": "retreat"}
    assert details[1]["bitrate_ratio"] == 9.5 and "bitrate_ratio" not in details[0]


def test_keep_reason_follows_the_choice():
    from pmm.dup.keep import explain_keep

    roots = {"P": Root("P", r"\\nas\p", "person"), "U": Root("U", r"\\nas\u", "unsorted")}
    common = {"mtime_ns": 5, "fp": "f", "detail_fp": "f", "duration": None}
    big = {"id": 1, "width": 1920, "height": 1080, "size": 900, "root": "U", **common}
    small = {"id": 2, "width": 640, "height": 360, "size": 100, "root": "U", **common}
    assert explain_keep([big, small], roots).startswith("実質の解像度が最も高い")
    a = dict(big, id=3, size=500)
    assert "1画素あたりのデータ量" in explain_keep([big, a], roots)
    same_p = dict(big, id=4, root="P")
    assert "置き場所" in explain_keep([big, same_p], roots) and "「人物」" in explain_keep([big, same_p], roots)
    older = dict(big, id=5, mtime_ns=1)
    assert "いちばん古い" in explain_keep([big, older], roots)  # same place kind: the age decides
    assert "変わりません" in explain_keep([big, dict(big, id=6)], roots)  # nothing tells them apart
    assert "異常" in explain_keep([dict(big, size=5000), a], roots, outliers={1})
    assert explain_keep([big], roots) == ""


def _reencode_pair(env):
    root, settings, conn = env
    src = make_video(root.parent / "src.mp4", 12)
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 18, "-g", 30, root / "hq.mp4")
    ffmpeg("-i", src, "-c:v", "libx264", "-crf", 35, "-g", 60, root / "lq.mp4")
    _analyze_similar(conn, settings)


def test_candidate_search_reports_each_phase(env, gpu):
    from pmm.analysis.store import FeatureStore
    from pmm.dup.video import find_candidates

    _, settings, conn = env
    _reencode_pair(env)
    settings = _gpu_setting(settings, gpu)
    lines: list[str] = []
    with FeatureStore(conn, settings.data_dir / "features" / "dino", "dino", 384, read_only=True) as store:
        cands, _ = find_candidates(conn, settings, store, {}, lines.append)
    assert len(cands) == 1
    text = "\n".join(lines)
    searched = ("DINOv2 GPU search", "DINOv2 search (GPU)") if gpu else ("DINOv2 index built", "DINOv2 search,")
    for part in ("loaded ", "phash search", "phash pairs", "read ", *searched, "scored "):
        assert f"... candidates: {part}" in text, part
    progress = " frames (GPU), about " if gpu else " frames, search "
    assert any(progress in ln and " min left" in ln for ln in lines)  # DINOv2 progress
    if gpu:  # the pairing after the GPU search reports its progress too
        assert any("DINOv2 pairing " in ln and " min left" in ln for ln in lines)
    assert all(ln.endswith("s)") or " min left" in ln for ln in lines)  # every phase line ends with its time


def test_gpu_search_setting_defaults_to_true():
    assert default_settings([]).dup.gpu_search is True


@pytest.mark.parametrize("when", ["start", "middle"])
def test_gpu_failure_falls_back_to_cpu(env, monkeypatch, when):
    import pmm.dup.knn as knn

    if not _cuda():
        pytest.skip("no CUDA")
    _, settings, conn = env
    _reencode_pair(env)
    cpu = _with_store(conn, settings, {}, gpu=False)
    cpu_groups = (groups(conn, "video"), groups(conn, "partial"))
    if when == "start":
        def no_memory(*a, **k):
            raise RuntimeError("CUDA out of memory")

        monkeypatch.setattr(knn.ort.OrtValue, "ortvalue_from_numpy", no_memory)
    else:
        real = knn.ort.InferenceSession.run_with_iobinding
        calls = {"n": 0}

        def flaky(self, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                return real(self, *a, **k)  # the first batch succeeds, the next one fails
            raise RuntimeError("CUDA error: device lost")

        monkeypatch.setattr(knn, "QUERY_BATCH", 4)  # several batches, so the failure is mid-search
        monkeypatch.setattr(knn.ort.InferenceSession, "run_with_iobinding", flaky)
    lines: list[str] = []
    assert _with_store(conn, settings, {}, gpu=True, note=lines.append) == cpu
    assert (groups(conn, "video"), groups(conn, "partial")) == cpu_groups
    assert any("DINOv2 search on CPU (GPU not available:" in ln for ln in lines)
    assert any("... candidates: DINOv2 index built" in ln for ln in lines)  # the CPU search ran from the start


def test_video_checks_go_on_when_a_worker_dies(monkeypatch):
    """A pair whose check kills the worker breaks the pool; the other pairs are still checked in a fresh pool and
    the crasher comes back as an error (it used to raise out of find_video_dups, every run)."""
    import pmm.dup.video as video
    import pmm.pool
    from tests.pool_fixtures import BreakingPools

    pools = BreakingPools(lambda job: job[0] == 2)
    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", pools)
    monkeypatch.setattr(video, "check_pair", lambda job: {"a": job[0], "b": job[1], "status": "ok"})
    got: list[dict] = []
    video._run_checks([(n, n + 100) for n in range(1, 7)], 2, got.append)
    assert sorted((r["a"], r["status"]) for r in got) == [
        (1, "ok"), (2, "error"), (3, "ok"), (4, "ok"), (5, "ok"), (6, "ok")]
