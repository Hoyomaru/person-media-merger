"""One duplicate group, ready to show: members with their facts, what differs, the tool's reason, the lane."""
from __future__ import annotations

import sqlite3

from pmm.dup.groups import OVERSIZE_GROUP
from pmm.dup.keep import explain_keep
from pmm.web.lanes import detail_of, has_suggestion, lane_of
from pmm.web.nav import compare


def framegrab_info(conn: sqlite3.Connection, group_id: int, members: list[dict]) -> dict | None:
    m = conn.execute(
        "SELECT id, image_id, video_id, pts, ncc, scale, not_grab FROM framegrab_matches WHERE group_id=?", (group_id,)
    ).fetchone()
    if m is None:
        return None
    detail = next((x["detail"] for x in members if x["file_id"] == m["image_id"]), {})
    video = next((x for x in members if x["file_id"] == m["video_id"]), {})

    def res(w, h) -> str:
        return f"{w}x{h}" if w and h else "-"

    return {
        "match_id": m["id"], "image_id": m["image_id"], "video_id": m["video_id"], "pts": m["pts"],
        "ncc": m["ncc"], "scale": m["scale"], "not_grab": bool(m["not_grab"]),
        "image_res": res(detail.get("image_width"), detail.get("image_height")),
        "video_res": res(detail.get("video_width") or video.get("width"), detail.get("video_height") or video.get("height")),
    }


def keep_reason(conn: sqlite3.Connection, settings, kind: str, members: list[dict]) -> str:
    """Why the tool suggests its keep (exact, visual and video groups)."""
    if kind not in ("exact", "visual", "video") or len(members) < 2:
        return ""
    ids = [m["file_id"] for m in members]
    rows = conn.execute(f"SELECT * FROM files WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    outliers = {m["file_id"] for m in members if m["detail"].get("bitrate_ratio")}
    try:
        return explain_keep(rows, {r.name: r for r in settings.roots}, outliers)
    except Exception:  # noqa: BLE001 - an explanation must never break the page
        return ""



def load_group(conn: sqlite3.Connection, settings, group_id: int) -> dict | None:
    g = conn.execute("SELECT id, kind, status FROM dup_groups WHERE id=?", (group_id,)).fetchone()
    if g is None:
        return None
    members = []
    for m in conn.execute(
        "SELECT m.file_id, m.role, m.detail, f.root, f.rel_path, f.width, f.height, f.size, f.duration, f.codec, f.present "
        "FROM dup_members m JOIN files f ON f.id=m.file_id WHERE m.group_id=? ORDER BY m.file_id",
        (group_id,),
    ):
        detail = detail_of(m["detail"])
        rel = m["rel_path"].replace("\\", "/")
        members.append({
            "file_id": m["file_id"], "role": m["role"] or "undecided", "root": m["root"],
            "rel_path": m["rel_path"],
            "width": detail.get("width", m["width"]), "height": detail.get("height", m["height"]),
            "size": detail.get("size", m["size"]), "duration": detail.get("duration", m["duration"]),
            "codec": m["codec"], "name": rel.rsplit("/", 1)[-1], "folder": rel.rpartition("/")[0],
            "detail": detail, "present": m["present"] != 0,
        })
    kind = g["kind"]
    oversize = kind == "visual" and len(members) > OVERSIZE_GROUP
    roles = [m["role"] for m in members]
    return {
        "id": g["id"], "kind": kind, "status": g["status"], "members": members,
        "fg": framegrab_info(conn, g["id"], members) if kind == "framegrab" else None,
        "oversize": oversize,
        "reason": keep_reason(conn, settings, kind, members) if not oversize else "",
        "longest": max((m["duration"] or 0) for m in members) if members else 0,
        "cmp": compare(members),
        "lane": lane_of(kind, members),
        "missing": [i + 1 for i, m in enumerate(members) if not m["present"]],
        "suggested_keep": next(m["file_id"] for m in members if m["role"] == "keep") if has_suggestion(roles) else None,
    }
