"""The video fingerprint settings ([analysis] video_fp_points, video_fp_chunk_bytes) the database's fingerprints
were taken with, kept in meta. A video's fingerprint is taken again with the settings of the day (scan, move,
undo): with other settings every recorded video reads as changed, so a move or an undo would skip them all and a scan
would count them all as new content. Those three stop instead, before touching anything."""
from __future__ import annotations

import json
import sqlite3

from pmm.config import Settings

KEY = "video_fp_settings"


class FingerprintSettingsChanged(ValueError):
    """The settings differ from the ones the database was made with: nothing was done."""


def _now(settings: Settings) -> str:
    a = settings.analysis
    return json.dumps({"points": [float(p) for p in a.video_fp_points], "chunk_bytes": a.video_fp_chunk_bytes})


def check_fp_settings(conn: sqlite3.Connection, settings: Settings) -> None:
    """Record the settings the first time (a database made before 2026-12-08 is taken to have been made with the
    settings of today); afterwards raise FingerprintSettingsChanged when they differ."""
    now = _now(settings)
    row = conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    if row is None:
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (KEY, now))
        conn.commit()
        row = conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    if row[0] == now:
        return
    try:
        was = json.loads(row[0])
        said = f"video_fp_points = {was['points']}、video_fp_chunk_bytes = {was['chunk_bytes']}"
    except (ValueError, TypeError, KeyError):
        said = row[0]
    raise FingerprintSettingsChanged(
        "設定の [analysis] video_fp_points・video_fp_chunk_bytes が、このデータベースで動画の指紋を取ったときと違います"
        f"（そのときは {said}）。このままでは記録した動画がすべて変わったと読まれるので、何もせずに止めました。"
        "設定を元に戻してください")
