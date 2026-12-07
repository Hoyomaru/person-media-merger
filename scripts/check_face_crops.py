"""Why the lookup window's faces stay as thumbnails: cut a few faces from their original files and show what
happened, error included. Reads only (the database read-only, the media read-only). Prints no paths or names.

    .venv\\Scripts\\python.exe scripts\\check_face_crops.py --config config.toml
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pmm.config import load_settings
from pmm.db import db_path
from pmm.people import face_crop


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("-n", type=int, default=4)
    args = ap.parse_args()
    settings = load_settings(Path(args.config))
    conn = sqlite3.connect(f"{Path(db_path(settings)).resolve().as_uri()}?mode=ro", uri=True)
    rows = conn.execute("SELECT q_face_id, ref_face_id FROM lookup_files WHERE rank=0 AND q_face_id IS NOT NULL"
                        " LIMIT ?", (args.n,)).fetchall()
    print(f"face pairs in the lookup: {len(rows)} shown")
    for pair in rows:
        for fid in pair:
            src = face_crop.face_source(conn, settings, fid)
            if src is None:
                print(f"face {fid}: no source (root not configured or not a photo/video)")
                continue
            ext = Path(src.path).suffix.lower()
            t0 = time.perf_counter()
            try:
                if src.kind == "video":
                    img = face_crop._video_frame(src.path, src.pts) if src.pts is not None else None
                else:
                    img = face_crop._image(src.path)
                if img is None:
                    print(f"face {fid}: {src.kind} {ext}: no frame at that time (pts {src.pts})")
                    continue
                data = face_crop._cut(img, *src.box, 64)
                box = [round(v) for v in src.box]
                print(f"face {fid}: {src.kind} {ext}: read {img.shape[1]}x{img.shape[0]} in "
                      f"{time.perf_counter() - t0:.2f}s, box {box}, crop {'ok' if data else 'OUTSIDE the picture'}")
            except Exception as e:  # noqa: BLE001 - this script is here to show it
                print(f"face {fid}: {src.kind} {ext}: FAILED {type(e).__name__}: {e}")
                traceback.print_exc(limit=3)
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
