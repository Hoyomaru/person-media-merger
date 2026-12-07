from __future__ import annotations

import subprocess

import pytest

from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.media.frames import probe_video
from pmm.scan.measure import frames_to_sample, run_measure
from pmm.scan.scanner import scan_roots
from tests.fixtures.make_media import make_image, make_video


def _av1_encoder() -> str | None:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    for enc in ("libsvtav1", "libaom-av1"):
        if enc in out:
            return enc
    return None


def test_probe_video_reads_duration_codec_gop(tmp_path):
    p = make_video(tmp_path / "a.mp4", seconds=10, fps=30, gop=60)
    info = probe_video(str(p))
    assert info.duration == pytest.approx(10, abs=0.2)
    assert info.codec == "h264"
    assert (info.width, info.height) == (640, 360)
    assert info.avg_keyframe_interval_s == pytest.approx(2.0, abs=0.1)


def test_probe_video_unreadable_raises(tmp_path):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    with pytest.raises(ValueError):
        probe_video(str(bad))


def test_measure_report_counts_by_ext_and_av1(tmp_path):
    enc = _av1_encoder()
    assert enc is not None, "no AV1 encoder in ffmpeg"
    root = tmp_path / "root"
    root.mkdir()
    make_video(root / "a.mp4", seconds=3, fps=15, size=(160, 90))
    make_video(root / "b.mkv", seconds=2, fps=15, size=(160, 90), codec=enc, gop=30)
    make_image(root / "c.jpg", size=(64, 64))
    (root / "broken.mp4").write_bytes(b"garbage")
    settings = default_settings([Root("R", str(root), "unsorted")])
    conn = open_db(tmp_path / "data" / "pmm.sqlite")
    scan_roots(conn, settings)
    report = tmp_path / "data" / "reports" / "m.md"
    s = run_measure(conn, settings, report)
    assert s.counts_by_ext == {".mp4": 2, ".mkv": 1, ".jpg": 1}
    assert s.image_count == 1 and s.video_count == 3
    assert s.av1_count == 1 and s.codec_counts["h264"] == 1
    assert s.errors == 1 and s.probed == 2
    text = report.read_text(encoding="utf-8")
    assert "| AV1 | 1 |" in text and "| h264 | 1 |" in text
    assert "| 〜1分 | 2 |" in text and "| 不明 | 1 |" in text
    assert "| 画像の件数 | 1 | 100000 |" in text
    # re-run only retries the broken file
    s2 = run_measure(conn, settings, report)
    assert s2.probed == 0 and s2.errors == 1 and s2.av1_count == 1
    conn.close()


def test_measure_total_sampled_frames_uses_cap(tmp_path):
    settings = default_settings([Root("R", str(tmp_path), "unsorted")])
    conn = open_db(tmp_path / "data" / "pmm.sqlite")
    conn.execute(
        "INSERT INTO files (root, rel_path, kind, size, present, duration, codec, width, height) "
        "VALUES ('R','long.mp4','video',1,1,2000,'h264',640,360)"
    )
    conn.commit()
    s = run_measure(conn, settings, tmp_path / "r.md")
    assert s.total_sampled_frames == 120 and s.probed == 0
    conn.close()


def test_frames_to_sample_rule():
    assert frames_to_sample(2000, 5.0, 120) == 120
    assert frames_to_sample(60, 5.0, 120) == 12
    assert frames_to_sample(None, 5.0, 120) == 1
    assert frames_to_sample(1.0, 5.0, 120) == 1


def test_measure_keeps_frame_interval_s_untouched_and_skips_probed(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    make_video(root / "a.mp4", seconds=4, fps=15, size=(160, 90), gop=30)
    settings = default_settings([Root("R", str(root), "unsorted")])
    conn = open_db(tmp_path / "data" / "pmm.sqlite")
    scan_roots(conn, settings)
    run_measure(conn, settings, tmp_path / "r.md")
    r = conn.execute("SELECT keyframe_interval_s, frame_interval_s, codec FROM files WHERE kind='video'").fetchone()
    assert r["keyframe_interval_s"] == pytest.approx(2.0, abs=0.1) and r["frame_interval_s"] is None
    # probed row with unknown duration is not re-probed
    conn.execute("UPDATE files SET duration=NULL")
    conn.commit()
    assert run_measure(conn, settings, tmp_path / "r.md").probed == 0
    conn.close()
