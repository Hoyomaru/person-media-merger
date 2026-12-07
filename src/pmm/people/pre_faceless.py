"""Each Pre folder's faceless files, asked once for the Pre person most of the folder's faced files are with
(spec 2026-11-21-lumps-design 5.4). The scene likeness only orders the files and sets the first checks: nothing
is decided without the owner (spec 3)."""
from __future__ import annotations

import sqlite3

import numpy as np

from pmm.config import Settings
from pmm.lumps.assemble import pre_files
from pmm.people.pre_decisions import link_heads
from pmm.people.source import FolderKey, usable_face_files

FACED_SHOWN = 6
FRAMES_PER_FILE = 8  # as measured in spec 1.1: a video counts by up to 8 of its frames


_STATIC: dict[str, tuple[tuple, dict]] = {}  # database file -> (fingerprint, Pre files and their faces)


def _static(conn: sqlite3.Connection, settings: Settings) -> dict:
    """Pre files by folder and which have a usable face: slow to read (all faces), and changed only by a scan, an
    analysis, a move or a duplicate decision. Remembered per database file until MAX(files.id), the faces' last id
    or count, the last frame or meta.nav_version (bumped by any change of presence, moves and duplicate decisions)
    changes."""
    from pmm.db import nav_version

    ps = settings.people
    # a re-analysis deletes a file's faces and frames (any id) and adds new ones: the face count and the last frame
    # catch a face lost without a new one (COUNT(*) over the faces index is a few milliseconds)
    key = (conn.execute("SELECT MAX(id) FROM files").fetchone()[0],
           tuple(conn.execute("SELECT MAX(id), COUNT(*) FROM faces").fetchone()),
           conn.execute("SELECT MAX(id) FROM frames").fetchone()[0], nav_version(conn), tuple(sorted(r.name for r in settings.roots if r.kind == "unsorted")),
           (ps.min_det_score, ps.min_face_px, ps.max_abs_yaw, ps.min_blur))
    db = conn.execute("PRAGMA database_list").fetchone()[2] or ":memory:"
    hit = _STATIC.get(db)
    if hit is not None and hit[0] == key:
        return hit[1]
    files = pre_files(conn, settings, unknown_too=False)
    by_folder: dict[FolderKey, list[int]] = {}
    for fid, place in files:
        by_folder.setdefault(place, []).append(fid)
    faced = usable_face_files(conn, ps) & {f for f, _ in files}
    got = {"folder_of": dict(files), "by_folder": by_folder, "faced": faced}
    _STATIC[db] = (key, got)
    return got


class World:
    """Pre files by folder, which have a usable face, the Pre person of each answered file, the answers, and the
    files a scene placed (as last assembled).
    Built once per request: folders_to_check() and faceless_question() can share one."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings):
        st = _static(conn, settings)
        self.share_line = settings.pre.faceless_share
        self.folder_of, self.by_folder, self.faced = st["folder_of"], st["by_folder"], st["faced"]
        self.head = link_heads(conn, set(self.folder_of))
        reach = link_heads(conn, set(self.folder_of), connectors=True)
        self.different: dict[int, set[int]] = {}  # file -> heads it was said not to be
        for fid, anchor in conn.execute("SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='different'"):
            self.different.setdefault(fid, set()).add(reach.get(anchor, anchor))
        self.checked = {(r[0], r[1], r[2]) for r in conn.execute(
            "SELECT root, rel_dir, anchor_file_id FROM pre_folder_checks")}
        # a file a scene gave its destination is not asked (scene-links spec 5.4: it left the list on its own)
        self.scene = {r[0] for r in conn.execute("SELECT file_id FROM lumps WHERE kind='file' AND why='scene'")}

    def ask(self, key: FolderKey) -> dict | None:
        """The question for one folder, or None when it is not asked."""
        fids = self.by_folder.get(key, [])
        faced = [f for f in fids if f in self.faced]
        if not faced:
            return None
        counts: dict[int, int] = {}
        for f in faced:
            if f in self.head:
                counts[self.head[f]] = counts.get(self.head[f], 0) + 1
        if not counts:
            return None
        anchor = min(counts, key=lambda h: (-counts[h], h))
        share = counts[anchor] / len(faced)
        if share < self.share_line or (key[0], key[1], anchor) in self.checked:
            return None
        open_ = [f for f in fids if f not in self.faced and f not in self.head and f not in self.scene
                 and anchor not in self.different.get(f, ())]
        if not open_:
            return None
        return {"root": key[0], "rel_dir": key[1], "anchor": anchor, "share": share, "faceless": len(open_),
                "open": open_, "faced": [f for f in faced if self.head.get(f) == anchor]}


def folders_to_check(conn: sqlite3.Connection, settings: Settings, world: World | None = None) -> list[dict]:
    """Pre folders (those holding files directly) whose faceless files are asked: one Pre person holds at least
    [pre] faceless_share of the folder's faced files, a faceless file is still open for that person, and the
    folder was not answered for it yet. More open faceless files first."""
    w = world or World(conn, settings)
    out = []
    for key in {w.folder_of[f] for f in w.head}:  # only a folder with an answered file can be asked
        q = w.ask(key)
        if q is not None:
            out.append({k: q[k] for k in ("root", "rel_dir", "anchor", "share", "faceless")})
    out.sort(key=lambda g: (-g["faceless"], g["root"], g["rel_dir"], g["anchor"]))
    return out


def folder_question(conn: sqlite3.Connection, settings: Settings, root: str, rel_dir: str) -> dict | None:
    """What folders_to_check() works out for one folder (with its open faceless files), or None."""
    return World(conn, settings).ask((root, rel_dir))


def frame_scenes(conn: sqlite3.Connection, store, file_ids: list[int]) -> dict[int, np.ndarray]:
    """Unit scene features of up to FRAMES_PER_FILE frames of each file (evenly over its frames)."""
    if store is None or not file_ids:
        return {}
    marks = ",".join("?" * len(file_ids))
    frames: dict[int, list[tuple[int, int]]] = {}
    for fid, shard, row in conn.execute(
            f"SELECT file_id, dino_shard, dino_row FROM frames WHERE file_id IN ({marks}) AND dino_shard IS NOT NULL"
            " ORDER BY file_id, idx", file_ids):
        frames.setdefault(fid, []).append((shard, row))
    picked: dict[int, list[tuple[int, int]]] = {}
    for fid, fr in frames.items():
        picked[fid] = fr if len(fr) <= FRAMES_PER_FILE else [
            fr[i] for i in np.linspace(0, len(fr) - 1, FRAMES_PER_FILE).round().astype(int)]
    by_shard: dict[int, list[tuple[int, int]]] = {}
    for fid, fr in picked.items():
        for shard, row in fr:
            by_shard.setdefault(shard, []).append((fid, row))
    vecs: dict[int, list[np.ndarray]] = {}
    for shard, items in by_shard.items():
        arr, found = store.rows(shard, [r for _, r in items])
        for (fid, _), v, ok in zip(items, arr, found, strict=True):
            n = float(np.linalg.norm(v))
            if ok and n > 0:
                vecs.setdefault(fid, []).append(v / n)
    return {fid: np.stack(v) for fid, v in vecs.items()}


def faceless_question(conn: sqlite3.Connection, store, settings: Settings, root: str, rel_dir: str,
                      anchor: int, world: World | None = None) -> dict | None:
    """The folder's question for this Pre person, or None when it is not asked (any more). faceless: its open
    faceless files, each with `scene` (the most alike pair of frames against the person's faced files of the
    folder, spec 1.1) and `checked` (scene >= [pre] scene_check); most alike first, files without scene
    features last."""
    q = (world or World(conn, settings)).ask((root, rel_dir))
    if q is None or q["anchor"] != anchor:
        return None
    scenes = frame_scenes(conn, store, q["faced"] + q["open"])
    known = [scenes[f] for f in q["faced"] if f in scenes]
    ref = np.concatenate(known) if known else None
    names = {r[0]: (r[1], r[2]) for r in conn.execute(
        f"SELECT id, rel_path, kind FROM files WHERE id IN ({','.join('?' * len(q['open']))})", q["open"])}
    rows = []
    for f in q["open"]:
        scene = float((scenes[f] @ ref.T).max()) if ref is not None and f in scenes else None
        rel, kind = names[f]
        rows.append({"file_id": f, "scene": scene, "checked": scene is not None and scene >= settings.pre.scene_check,
                     "name": rel.replace("/", "\\").rsplit("\\", 1)[-1], "kind": kind})
    rows.sort(key=lambda r: (r["scene"] is None, -(r["scene"] or 0.0), r["file_id"]))
    return {"root": root, "rel_dir": rel_dir, "anchor": anchor, "share": q["share"],
            "faced": q["faced"][:FACED_SHOWN], "faceless": rows}
