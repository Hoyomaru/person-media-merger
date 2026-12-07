"""Why were two videos not grouped as duplicates? Prints numbers only (no file names or paths).

Usage:  .venv\\Scripts\\python scripts\\diag_video_dups.py config-test.toml
Read-only: opens the database and feature files without writing to them.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import numpy as np

from pmm.analysis.store import FeatureStore
from pmm.config import load_settings
from pmm.db import db_path
from pmm.dup.video import _is_degenerate


MAX_VIDEOS = 50


def _dist(a: int, b: int) -> int:
    return bin((a ^ b) & 0xFFFFFFFFFFFFFFFF).count("1")


def _dino(settings, conn) -> dict[tuple[int, int], np.ndarray]:
    out = {}
    d = Path(settings.data_dir) / "features" / "dino"
    if not d.exists():
        return out
    with FeatureStore(conn, d, "dino", 384, read_only=True) as store:
        for shard, arr in store.iter_shards():
            for row in range(len(arr)):
                out[(shard, row)] = np.asarray(arr[row], dtype=np.float32)
    return out


def main(cfg: str) -> None:
    s = load_settings(cfg)
    conn = sqlite3.connect(db_path(s).as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    d = s.dup
    print(f"settings: phash<={d.video_phash_max_distance} tol={d.video_time_tolerance_s}s "
          f"match_ratio>={d.video_match_ratio} dur_ratio>={d.full_duration_ratio} interval={s.analysis.frame_interval_s}s")
    vids = conn.execute(
        "SELECT id, duration, width, height, codec, keyframe_interval_s, analysis_state, size FROM files "
        "WHERE kind='video' AND present=1 ORDER BY id").fetchall()
    if len(vids) > MAX_VIDEOS:
        sys.exit(f"{len(vids)} videos: this script is for the small test folder (at most {MAX_VIDEOS})")
    frames = {v["id"]: conn.execute(
        "SELECT idx, pts, phash, dino_shard, dino_row FROM frames WHERE file_id=? "
        "AND pts IS NOT NULL AND phash IS NOT NULL ORDER BY idx", (v["id"],)).fetchall()
        for v in vids}
    dino = _dino(s, conn)
    print(f"dino vectors loaded: {len(dino)}")
    for v in vids:
        fr = frames[v["id"]]
        degen = sum(1 for f in fr if f["phash"] is not None and _is_degenerate(f["phash"]))
        pts = ", ".join(f"{f['pts']:.1f}" if f["pts"] is not None else "?" for f in fr)
        print(f"\nvideo #{v['id']}: {v['analysis_state']} {v['duration'] or 0:.1f}s {v['width']}x{v['height']} "
              f"{v['codec']} keyframe~{v['keyframe_interval_s']}s size={v['size']} frames={len(fr)} degenerate={degen}")
        print(f"  pts: [{pts}]")
    for i, a in enumerate(vids):
        for b in vids[i + 1:]:
            fa, fb = frames[a["id"]], frames[b["id"]]
            if not fa or not fb:
                continue
            best_any = min(_dist(x["phash"], y["phash"]) for x in fa for y in fb)
            lines = []
            for x in fa:
                near = [y for y in fb if abs(y["pts"] - x["pts"]) <= d.video_time_tolerance_s]
                if not near:
                    lines.append(f"    t={x['pts']:.1f}: no frame within tol")
                    continue
                y = min(near, key=lambda y: _dist(x["phash"], y["phash"]))
                cos = ""
                va, vb = dino.get((x["dino_shard"], x["dino_row"])), dino.get((y["dino_shard"], y["dino_row"]))
                if va is not None and vb is not None:
                    cos = f" dino_cos={float(va @ vb / (np.linalg.norm(va) * np.linalg.norm(vb) + 1e-9)):.3f}"
                lines.append(f"    t={x['pts']:.1f} vs {y['pts']:.1f}: phash_dist={_dist(x['phash'], y['phash'])}{cos}")
            print(f"\npair #{a['id']} - #{b['id']}: best phash distance at any time = {best_any}")
            print("\n".join(lines))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "config-test.toml")
