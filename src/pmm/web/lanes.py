"""Review lanes: which open duplicate groups can be confirmed in bulk, one key at a time, or need a close look.

- sure: identical bytes with the tool's keep suggestion (any copy is the same file)
- attention: partial matches, frame grabs, oversize groups, enlarged copies, bit-rate outliers, no suggestion
- normal: everything else (visually same images and same videos with a clean suggestion)
"""
from __future__ import annotations

import json
import sqlite3

from pmm.dup.groups import OVERSIZE_GROUP

LANES = ("sure", "normal", "attention")
LANE_LABELS = {"sure": "確実", "normal": "普通", "attention": "要注意"}
FLAG_KEYS = ("effective_pixels", "bitrate_ratio")  # set by pmm dups: enlarged copy / bit-rate outlier


def has_suggestion(roles: list[str]) -> bool:
    """Exactly one keep and every other copy marked to retreat."""
    return roles.count("keep") == 1 and roles.count("retreat") == len(roles) - 1


def lane_of(kind: str, members: list[dict]) -> str:
    """members: [{"role": str, "detail": dict}] of one group."""
    if kind in ("partial", "framegrab"):
        return "attention"
    if kind == "visual" and len(members) > OVERSIZE_GROUP:
        return "attention"
    if any(m["detail"].get(k) for m in members for k in FLAG_KEYS):
        return "attention"
    if not has_suggestion([m["role"] or "undecided" for m in members]):
        return "attention"
    return "sure" if kind == "exact" else "normal"


def detail_of(raw: str | None) -> dict:
    """A member's detail JSON as a dict ({} when absent or not a dict)."""
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def open_groups(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """Open group ids per lane, oldest (lowest id) first."""
    groups: dict[int, tuple[str, list[dict]]] = {}
    for gid, kind, role, detail in conn.execute(
        "SELECT g.id, g.kind, m.role, m.detail FROM dup_groups g JOIN dup_members m ON m.group_id=g.id "
        "WHERE g.status='open' ORDER BY g.id"
    ):
        groups.setdefault(gid, (kind, []))[1].append({"role": role, "detail": detail_of(detail)})
    out: dict[str, list[int]] = {lane: [] for lane in LANES}
    for gid, (kind, members) in groups.items():
        out[lane_of(kind, members)].append(gid)
    return out


def lane_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {lane: len(ids) for lane, ids in open_groups(conn).items()}


PLACES = {"same": "同じフォルダ", "apart": "別のフォルダ"}  # the dup filter (2026-12-01, owner's ask)


def group_places(conn: sqlite3.Connection, ids: list[int]) -> dict[int, str]:
    """Each group -> "same" when every copy is in one folder (root and folder), else "apart"."""
    folders: dict[int, set[tuple[str, str]]] = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for gid, root, rel in conn.execute(
            f"SELECT m.group_id, f.root, f.rel_path FROM dup_members m JOIN files f ON f.id=m.file_id"
            f" WHERE m.group_id IN ({','.join('?' * len(part))})", part):
            folders.setdefault(gid, set()).add((root, rel.replace("\\", "/").rpartition("/")[0]))
    return {gid: "same" if len(folders.get(gid, ())) <= 1 else "apart" for gid in ids}
