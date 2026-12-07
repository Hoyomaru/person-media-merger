"""Shared page context: sidebar counts and how a file path is shown (root / folder / name)."""
from __future__ import annotations

import sqlite3
from pathlib import PureWindowsPath

from pmm.web import navcache
from pmm.web.fmt import duration, human_size
from pmm.web.people_lanes import latest_run


def nav_counts(conn: sqlite3.Connection, people_open: list | None = None) -> dict:
    """The sidebar's counts without counting: the remembered ones when they are current, else blanks
    (pending=True) that the page's nav.js fills from GET /nav/counts. A people page passes the open proposals
    it already worked out, so its own counts are always there."""
    nav = navcache.cached(conn)
    if nav is None:
        nav = {"pending": True, "open": {}, "open_total": None, "unmoved": None, "lanes": {}, "people": None}
        if people_open is not None and latest_run(conn):
            nav["people"] = navcache.people_of(people_open)
    elif people_open is not None and nav["people"] is not None:
        nav["people"] = navcache.people_of(people_open)
    nav["scene"] = navcache.scene_cached(conn)  # None: nav.js fills it (the page is sent as pending for it)
    return nav


def nav_counts_now(conn: sqlite3.Connection, settings=None) -> dict:
    """The counts for the home page and GET /nav/counts: the remembered ones when they are current, else counted
    now (and remembered). The sidebar counts and the scene count are remembered apart, so a Pre answer (which
    makes only the scene count stale) never counts the rest again. The scene count needs `settings`; without
    them it is the remembered one (or None)."""
    nav = navcache.cached(conn)
    if nav is None:
        nav = navcache.compute(conn)
    scene = navcache.scene_cached(conn)
    if scene is None and settings is not None:
        scene = len(navcache.scene_questions_counted(conn, settings))
    nav["scene"] = scene
    return nav


def make_place(roots):
    """A template filter: absolute path -> {root, folder, name}, using the configured roots."""
    bases = sorted(((r.name, PureWindowsPath(r.path)) for r in roots), key=lambda x: -len(str(x[1])))

    def place(path) -> dict:
        p = PureWindowsPath(str(path or ""))
        for name, base in bases:
            try:
                rel = p.relative_to(base)
            except ValueError:
                continue
            folder = " / ".join(rel.parts[:-1])
            return {"root": name, "folder": folder, "name": p.name}
        return {"root": "", "folder": str(p.parent) if p.name else "", "name": p.name or str(p)}

    return place


def _res(m) -> str | None:
    return f"{m['width']}×{m['height']}" if m.get("width") and m.get("height") else None


FIELDS = (
    ("解像度", _res),
    ("サイズ", lambda m: human_size(m["size"]) if m.get("size") is not None else None),
    ("長さ", lambda m: duration(m["duration"]) if m.get("duration") else None),
    ("形式", lambda m: m.get("codec") or None),
)


def compare(members: list[dict]) -> dict:
    """Split the facts into those every copy shares and those that differ, and say what differs.
    Adds m['diff'] = [(label, value)] to each member."""
    same, differs = [], []
    for m in members:
        m["diff"] = []
    for label, get in FIELDS:
        values = [get(m) for m in members]
        if all(v is None for v in values):
            continue
        if len(members) > 1 and len(set(values)) == 1:
            same.append((label, values[0]))
            continue
        differs.append(label)
        for m, v in zip(members, values, strict=True):
            m["diff"].append((label, v or "-"))
    places = {(m.get("root"), m.get("folder")) for m in members}
    if len(places) > 1:
        differs.append("置き場所")
    if len(members) < 2:
        summary = ""
    elif differs:
        summary = "違うのは " + "・".join(differs) + " です。"
    else:
        summary = "大きさも置き場所も同じです。"
    # 同じフォルダ / 別のフォルダ (2026-12-01, owner's ask): at a glance whether the copies sit side by side
    where = "" if len(members) < 2 else ("同じフォルダ" if len(places) == 1 else
                                          "別のフォルダ" if len(places) == len(members) else
                                          f"{len(places)} か所のフォルダ")
    return {"same": same, "summary": summary, "where": where}
