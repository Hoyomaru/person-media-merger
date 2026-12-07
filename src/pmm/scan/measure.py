"""Pre-measurement: fill video metadata for present video rows and write a Markdown report."""
from __future__ import annotations

import math
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pmm.media.frames import probe_video, sample_times

# Spec chapter 13 assumptions.
ASSUMED_IMAGES = 100_000
ASSUMED_VIDEOS = 20_000
ASSUMED_AVG_VIDEO_S = 15 * 60
ASSUMED_TOTAL_BYTES = int(4.6 * 1024**4)

COMMIT_EVERY = 200
MAX_ERROR_LINES = 50

DURATION_BUCKETS = (("〜1分", 60), ("〜5分", 300), ("〜30分", 1800), ("〜2時間", 7200), ("それ以上", math.inf))
RES_BUCKETS = (
    ("〜360p", 360), ("〜480p", 480), ("〜720p", 720), ("〜1080p", 1080), ("〜1440p", 1440), ("それ以上", math.inf),
)
GOP_BUCKETS = (("〜1秒", 1), ("〜2秒", 2), ("〜5秒", 5), ("〜10秒", 10), ("それ以上", math.inf))


@dataclass
class MeasureSummary:
    counts_by_ext: dict[str, int] = field(default_factory=dict)
    bytes_by_ext: dict[str, int] = field(default_factory=dict)
    total_bytes: int = 0
    image_count: int = 0
    video_count: int = 0
    total_video_seconds: float = 0.0
    codec_counts: dict[str, int] = field(default_factory=dict)
    av1_count: int = 0
    total_sampled_frames: int = 0
    probed: int = 0
    errors: int = 0
    error_messages: list[str] = field(default_factory=list)
    report_path: Path | None = None


def frames_to_sample(duration: float | None, frame_interval_s: float, max_frames: int) -> int:
    """Number of frames Analysis will sample; single source of truth is sample_times ."""
    return len(sample_times(duration, frame_interval_s, max_frames)[1])


def _bucket(value: float | None, buckets) -> str:
    if value is None:
        return "不明"
    for label, upper in buckets:
        if value <= upper:
            return label
    return buckets[-1][0]


def _distribution(values, buckets) -> list[tuple[str, int]]:
    c = Counter(_bucket(v, buckets) for v in values)
    labels = [b[0] for b in buckets] + ["不明"]
    return [(lab, c[lab]) for lab in labels if c[lab]]


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n} B"


def _probe_missing(conn: sqlite3.Connection, settings, summary: MeasureSummary, prog=None) -> None:
    roots = {r.name: r.path for r in settings.roots}
    todo = conn.execute(
        "SELECT id, root, rel_path FROM files WHERE present=1 AND kind='video' AND codec IS NULL"
    ).fetchall()
    pending = 0
    if prog is not None:
        prog.phase("動画の調べ", len(todo))
    for row in todo:
        if prog is not None:
            prog.advance()
        base = roots.get(row["root"])
        if base is None:
            continue
        path = os.path.join(base, row["rel_path"])
        try:
            info = probe_video(path)
        except Exception as e:  # noqa: BLE001 - counted and listed per file
            summary.errors += 1
            if len(summary.error_messages) < MAX_ERROR_LINES:
                summary.error_messages.append(f"{path}: {e}")
            continue
        conn.execute(
            "UPDATE files SET duration=?, codec=?, width=?, height=?, keyframe_interval_s=?, audio_bps=? WHERE id=?",
            (info.duration, info.codec, info.width, info.height, info.avg_keyframe_interval_s, info.audio_bps,
             row["id"]),
        )
        summary.probed += 1
        pending += 1
        if pending >= COMMIT_EVERY:
            conn.commit()
            pending = 0
    conn.commit()


def run_measure(conn: sqlite3.Connection, settings, report_path: Path, prog=None) -> MeasureSummary:
    """`prog`, if given, is a pmm.progress.Progress that is told how far the video probing has got."""
    summary = MeasureSummary(report_path=Path(report_path))
    _probe_missing(conn, settings, summary, prog)
    if prog is not None:
        prog.end_phase()

    rows = conn.execute(
        "SELECT rel_path, kind, size, duration, codec, width, height, keyframe_interval_s "
        "FROM files WHERE present=1 AND kind IN ('image','video')"
    ).fetchall()
    counts: Counter[str] = Counter()
    sizes: Counter[str] = Counter()
    codecs: Counter[str] = Counter()
    videos = []
    for r in rows:
        ext = os.path.splitext(r["rel_path"])[1].lower() or "(なし)"
        counts[ext] += 1
        sizes[ext] += r["size"] or 0
        summary.total_bytes += r["size"] or 0
        if r["kind"] == "image":
            summary.image_count += 1
        else:
            summary.video_count += 1
            videos.append(r)
    an = settings.analysis
    for r in videos:
        if r["duration"] is not None:
            summary.total_video_seconds += r["duration"]
        if r["codec"]:
            codecs[r["codec"]] += 1
        summary.total_sampled_frames += frames_to_sample(r["duration"], an.frame_interval_s, an.max_frames_per_video)
    summary.av1_count = codecs.get("av1", 0)
    summary.counts_by_ext = dict(counts)
    summary.bytes_by_ext = dict(sizes)
    summary.codec_counts = dict(codecs)

    _write_report(summary, videos, counts, sizes, codecs, settings)
    return summary


def _write_report(summary, videos, counts, sizes, codecs, settings) -> None:
    L: list[str] = []
    L.append("# 事前計測レポート")
    L.append("")
    L.append(f"作成: {datetime.now():%Y-%m-%d %H:%M}")
    L.append("")
    L.append("## 拡張子ごとの件数と容量")
    L.append("")
    L.append("| 拡張子 | 件数 | 合計容量 |")
    L.append("|---|---:|---:|")
    for ext, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        L.append(f"| {ext} | {n} | {_fmt_bytes(sizes[ext])} |")
    L.append(f"| 合計 | {summary.image_count + summary.video_count} | {_fmt_bytes(summary.total_bytes)} |")
    L.append("")
    L.append("## 動画の長さ")
    L.append("")
    L.append(f"- 動画の本数: {summary.video_count}")
    L.append(f"- 合計時間: {summary.total_video_seconds / 3600:.1f} 時間")
    L.append(f"- 今回の読み取りに失敗: {summary.errors} 件")
    L.append("")
    L.append("| 長さ | 本数 |")
    L.append("|---|---:|")
    for lab, n in _distribution([v["duration"] for v in videos], DURATION_BUCKETS):
        L.append(f"| {lab} | {n} |")
    L.append("")
    L.append("## 動画の形式")
    L.append("")
    L.append("| 形式 | 本数 |")
    L.append("|---|---:|")
    for codec, n in sorted(codecs.items(), key=lambda kv: -kv[1]):
        label = "AV1" if codec == "av1" else codec
        L.append(f"| {label} | {n} |")
    L.append("")
    L.append(f"AV1 の動画: **{summary.av1_count}** 本")
    L.append("")
    L.append("## 動画の解像度（短辺）")
    L.append("")
    L.append("| 解像度 | 本数 |")
    L.append("|---|---:|")
    shorts = [(min(v["width"], v["height"]) if v["width"] and v["height"] else None) for v in videos]
    for lab, n in _distribution(shorts, RES_BUCKETS):
        L.append(f"| {lab} | {n} |")
    L.append("")
    L.append("## キーフレーム間隔")
    L.append("")
    L.append("| 間隔 | 本数 |")
    L.append("|---|---:|")
    for lab, n in _distribution([v["keyframe_interval_s"] for v in videos], GOP_BUCKETS):
        L.append(f"| {lab} | {n} |")
    L.append("")
    L.append("## 取り出すフレーム数（15章の規則）")
    L.append("")
    an = settings.analysis
    L.append(f"- 規則: 間隔 {an.frame_interval_s:g} 秒、1本あたり最大 {an.max_frames_per_video} 枚")
    L.append(f"- 合計: **{summary.total_sampled_frames}** 枚")
    L.append("")
    L.append("## 13章の仮定との比較")
    L.append("")
    avg = summary.total_video_seconds / summary.video_count if summary.video_count else 0.0
    L.append("| 項目 | 実測 | 仮定 |")
    L.append("|---|---:|---:|")
    L.append(f"| 画像の件数 | {summary.image_count} | {ASSUMED_IMAGES} |")
    L.append(f"| 動画の本数 | {summary.video_count} | {ASSUMED_VIDEOS} |")
    L.append(f"| 動画の平均の長さ | {avg / 60:.1f} 分 | {ASSUMED_AVG_VIDEO_S // 60} 分 |")
    L.append(f"| 合計容量 | {_fmt_bytes(summary.total_bytes)} | {_fmt_bytes(ASSUMED_TOTAL_BYTES)} |")
    L.append("")
    if summary.error_messages:
        L.append("## 読み取りに失敗したファイル")
        L.append("")
        for m in summary.error_messages:
            L.append(f"- {m}")
        if summary.errors > len(summary.error_messages):
            L.append(f"- …ほか {summary.errors - len(summary.error_messages)} 件")
        L.append("")
    summary.report_path.parent.mkdir(parents=True, exist_ok=True)
    summary.report_path.write_text("\n".join(L), encoding="utf-8")
