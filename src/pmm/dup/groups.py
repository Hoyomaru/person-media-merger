"""Shared helpers for duplicate detection: media loading, union-find and group persistence."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from pmm.config import Settings
from pmm.dup.detail import effective_pixels
from pmm.dup.keep import suggest_keep


class UnionFind:
    def __init__(self) -> None:
        self._parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self._parent.setdefault(x, x)
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:
            self._parent[x], x = root, self._parent[x]
        return root

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[max(ra, rb)] = min(ra, rb)

    def clusters(self, min_size: int = 2) -> list[list[int]]:
        out: dict[int, list[int]] = {}
        for x in list(self._parent):
            out.setdefault(self.find(x), []).append(x)
        return sorted((sorted(v) for v in out.values() if len(v) >= min_size), key=lambda v: v[0])


def load_media(conn: sqlite3.Connection, kind: str) -> list[sqlite3.Row]:
    """Present, fully analyzed files of one kind ('image' or 'video')."""
    return conn.execute(
        "SELECT * FROM files WHERE kind=? AND present=1 AND analysis_state='done' ORDER BY id", (kind,)
    ).fetchall()


def _file_detail(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"width": row["width"], "height": row["height"], "size": row["size"], "duration": row["duration"]}


OVERSIZE_GROUP = 20  # a visual cluster this big is probably a chain of look-alikes, not true duplicates


def write_groups(
    conn: sqlite3.Connection,
    settings: Settings,
    kind: str,
    clusters: Iterable[tuple[list[int], dict[int, dict[str, Any]]]],
    suggest: bool = True,
    max_suggest: int | None = None,
    bitrate_outliers: Mapping[int, float] | None = None,
) -> int:
    """Replace the OPEN groups of `kind` with `clusters` in one transaction; returns groups created.

    A cluster is (file ids, extra per-file detail). Decided/dismissed groups are never touched and a
    cluster equal to one of them is not recreated. With suggest=True one member is 'keep' and the
    rest 'retreat'; otherwise every member is 'undecided'. Clusters with more than `max_suggest` members
    get no suggestion either (nothing is pre-checked for retreat). Never touches other kinds (e.g. framegrab).
    """
    roots = {r.name: r for r in settings.roots}
    outliers = bitrate_outliers or {}
    closed: set[frozenset[int]] = set()
    for g in conn.execute("SELECT id FROM dup_groups WHERE kind=? AND status!='open'", (kind,)).fetchall():
        closed.add(frozenset(
            r[0] for r in conn.execute("SELECT file_id FROM dup_members WHERE group_id=?", (g["id"],))
        ))
    created = 0
    with conn:
        ids = [r[0] for r in conn.execute("SELECT id FROM dup_groups WHERE kind=? AND status='open'", (kind,))]
        for gid in ids:
            conn.execute("DELETE FROM dup_members WHERE group_id=?", (gid,))
            conn.execute("DELETE FROM dup_groups WHERE id=?", (gid,))
        for file_ids, extra in clusters:
            if frozenset(file_ids) in closed:
                continue
            rows = {
                r["id"]: r
                for r in conn.execute(
                    f"SELECT * FROM files WHERE id IN ({','.join('?' * len(file_ids))})", list(file_ids)
                )
            }
            do_suggest = suggest and (max_suggest is None or len(file_ids) <= max_suggest)
            keep = suggest_keep([rows[i] for i in file_ids], roots, outliers) if do_suggest else None
            eff = effective_pixels([rows[i] for i in file_ids])
            gid = conn.execute("INSERT INTO dup_groups (kind, status) VALUES (?, 'open')", (kind,)).lastrowid
            for fid in file_ids:
                role = ("keep" if fid == keep else "retreat") if do_suggest else "undecided"
                detail = {**_file_detail(rows[fid]), **extra.get(fid, {})}
                nominal = (rows[fid]["width"] or 0) * (rows[fid]["height"] or 0)
                if nominal and eff[fid] < nominal:
                    detail["effective_pixels"] = eff[fid]  # an enlarged copy: shown on the review page
                if fid in outliers:
                    detail["bitrate_ratio"] = outliers[fid]  # x the median of its kind: shown on the review page
                conn.execute(
                    "INSERT INTO dup_members (group_id, file_id, role, detail) VALUES (?,?,?,?)",
                    (gid, fid, role, json.dumps(detail)),
                )
            created += 1
    return created
