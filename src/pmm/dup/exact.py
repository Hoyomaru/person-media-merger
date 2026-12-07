"""Exact duplicates: identical bytes (images by full_hash; videos confirmed by a full hash)."""
from __future__ import annotations

import os
import sqlite3
from collections import defaultdict

from pmm.config import Settings
from pmm.dup.groups import load_media, write_groups
from pmm.fs.fingerprint import full_hash


def _root_paths(settings: Settings) -> dict[str, str]:
    return {r.name: r.path for r in settings.roots}


def find_exact(conn: sqlite3.Connection, settings: Settings) -> int:
    by_hash: dict[str, list[int]] = defaultdict(list)
    for r in load_media(conn, "image"):
        if r["full_hash"]:
            by_hash[r["full_hash"]].append(r["id"])

    videos = load_media(conn, "video")
    by_key: dict[tuple[int, str], list] = defaultdict(list)
    for r in videos:
        if r["fp"] and r["size"] is not None:
            by_key[(r["size"], r["fp"])].append(r)
    paths = _root_paths(settings)
    for rows in by_key.values():
        if len(rows) < 2:
            continue
        for r in rows:
            h = r["full_hash"]
            if not h:
                try:
                    h = full_hash(os.path.join(paths[r["root"]], r["rel_path"]))
                except (OSError, KeyError):
                    continue  # unreadable now: cannot confirm, leave it out
                with conn:
                    conn.execute("UPDATE files SET full_hash=? WHERE id=?", (h, r["id"]))
            by_hash[h].append(r["id"])

    clusters = [(sorted(set(ids)), {}) for ids in by_hash.values() if len(set(ids)) >= 2]
    clusters.sort(key=lambda c: c[0][0])
    return write_groups(conn, settings, "exact", clusters)
