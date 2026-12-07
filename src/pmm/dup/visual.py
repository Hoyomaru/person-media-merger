"""Visually similar images: phash of the single frame, binary nearest-neighbour search, union-find."""
from __future__ import annotations

import sqlite3
import struct

import faiss
import numpy as np

from pmm.config import Settings
from pmm.dup.detail import ensure as ensure_detail
from pmm.dup.groups import OVERSIZE_GROUP, UnionFind, write_groups


def phash_bytes(values) -> np.ndarray:
    """Signed int64 phashes -> (n, 8) uint8 (big-endian, same for every caller)."""
    return np.frombuffer(b"".join(struct.pack(">q", int(v)) for v in values), dtype=np.uint8).reshape(-1, 8).copy()


def find_visual_images(conn: sqlite3.Connection, settings: Settings) -> int:
    rows = conn.execute(
        "SELECT f.id, f.full_hash, fr.phash FROM files f JOIN frames fr ON fr.file_id=f.id AND fr.idx=0 "
        "WHERE f.kind='image' AND f.present=1 AND f.analysis_state='done' AND fr.phash IS NOT NULL ORDER BY f.id"
    ).fetchall()
    clusters: list = []
    if len(rows) >= 2:
        codes = phash_bytes(r["phash"] for r in rows)
        index = faiss.IndexBinaryFlat(64)
        index.add(codes)
        # faiss binary range_search keeps distance < radius, so +1 gives <= max distance
        lims, _, labels = index.range_search(codes, settings.dup.image_phash_max_distance + 1)
        uf = UnionFind()
        for i in range(len(rows)):
            for j in map(int, labels[lims[i]:lims[i + 1]]):
                if j <= i:
                    continue
                a, b = rows[i], rows[j]
                if a["full_hash"] and a["full_hash"] == b["full_hash"]:
                    continue  # identical bytes: the exact group already covers this pair
                uf.union(a["id"], b["id"])
        # edges inside an exact group were dropped, so no cluster can equal an exact group
        clusters = [(ids, {}) for ids in uf.clusters()]
    # measure real detail of the members that get a keep suggestion (reads those files once)
    ensure_detail(conn, settings, [i for ids, _ in clusters if len(ids) <= OVERSIZE_GROUP for i in ids])
    return write_groups(conn, settings, "visual", clusters, max_suggest=OVERSIZE_GROUP)
