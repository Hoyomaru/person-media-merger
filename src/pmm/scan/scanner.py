"""Read-only scanner: lists roots and fills the `files` table. Never writes to the scanned tree."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field

from pmm.config import Root, Settings
from pmm.fs.fingerprint import full_hash, video_fp
from pmm.fs.naming import name_key
from pmm.move.relocate import GONE, set_place

COMMIT_EVERY = 1000


@dataclass
class ScanReport:
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    missing: int = 0
    renamed: int = 0  # same file, its name now spelled with other case (or NFC/NFD)
    moved: int = 0  # same file moved elsewhere (e.g. in Explorer), its row kept: not counted in new or missing
    other_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    unreachable: list[str] = field(default_factory=list)  # names of roots whose top folder could not be listed


@dataclass
class _Found:
    rel_path: str
    full_path: str
    kind: str  # image | video | other (sidecars are decided afterwards)
    size: int | None
    mtime_ns: int | None


def _walk(root: Root, settings: Settings, report: ScanReport, found_one=None) -> tuple[list[_Found], list[str]]:
    """Return (files, failed_dir_prefixes). A failed prefix of "" means the root itself is unreadable."""
    excluded = {name_key(n) for n in settings.scan.exclude_dirnames}
    images = {e.lower() for e in settings.media.image_exts}
    videos = {e.lower() for e in settings.media.video_exts}
    found: list[_Found] = []
    failed: list[str] = []
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        full_dir = os.path.join(root.path, rel_dir) if rel_dir else root.path
        try:
            with os.scandir(full_dir) as it:
                entries = list(it)
        except OSError as e:
            report.errors.append(f"{full_dir}: {e}")
            failed.append(rel_dir)
            continue
        for entry in entries:
            rel = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue  # never follow links into other trees
                if entry.is_dir(follow_symlinks=False):
                    if name_key(entry.name) not in excluded:
                        stack.append(rel)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError as e:
                report.errors.append(f"{entry.path}: {e}")
                continue
            ext = os.path.splitext(entry.name)[1].lower()
            kind = "image" if ext in images else "video" if ext in videos else "other"
            size = mtime_ns = None
            try:
                st = entry.stat(follow_symlinks=False)
                size, mtime_ns = st.st_size, st.st_mtime_ns
            except OSError as e:
                report.errors.append(f"{entry.path}: {e}")
            found.append(_Found(rel, entry.path, kind, size, mtime_ns))
            if found_one is not None:
                found_one()
    return found, failed


def _under(rel: str, prefix: str) -> bool:
    return prefix == "" or rel == prefix or rel.startswith(prefix + os.sep)


def _unchanged(f: _Found, row) -> bool:
    """The stored row still describes the file found (no new fingerprint or analysis needed)."""
    same = f.size is not None and row["size"] == f.size and row["mtime_ns"] == f.mtime_ns
    # a stored 'sidecar' row may now be media (or vice versa): treat a media/other flip as a change
    old_media = row["kind"] in ("image", "video")
    kind_ok = (row["kind"] == f.kind) if (old_media or f.kind != "other") else True
    retry_fp = f.kind == "video" and row["fp"] is None  # earlier read error: try again
    return same and kind_ok and not retry_fp


def retire(conn: sqlite3.Connection, file_id: int) -> None:
    """Move a row out of the way of its path (marked gone, never deleted): its file is elsewhere now."""
    conn.execute("UPDATE files SET rel_path=rel_path || ?, present=0 WHERE id=?", (f"{GONE}{file_id}", file_id))


def root_answers(path: str) -> bool:
    """Whether a root's place can be seen: the folder itself, or the folder above it (a root not made yet, such as
    [people] target_dir before the first move, sits on a share that answers)."""
    return os.path.isdir(path) or os.path.isdir(os.path.dirname(os.path.normpath(path)))


def _scan_root(conn: sqlite3.Connection, root: Root, settings: Settings, report: ScanReport, found_one=None,
               prog=None) -> tuple[list[int], list[int]]:
    """Returns (ids of the image/video rows made new, ids of the image/video rows found missing) in this scan,
    for _join_moves."""
    new_ids: list[int] = []
    gone_ids: list[int] = []
    found, failed = _walk(root, settings, report, found_one)
    if "" in failed and not root_answers(root.path):  # the share itself is not answering: nothing of it was read
        report.unreachable.append(root.name)
    existing = {
        r["rel_path"]: r
        for r in conn.execute(
            "SELECT id, rel_path, kind, size, mtime_ns, fp, present FROM files WHERE root=?", (root.name,)
        )
    }
    # rows whose file a done retreat moved away: whatever stands at that path now is another file
    moved_away = {r[0] for r in conn.execute(
        "SELECT o.file_id FROM move_ops o JOIN batches b ON b.id=o.batch_id JOIN files f ON f.id=o.file_id "
        "WHERE o.state='done' AND b.kind IN ('dup_retreat','framegrab_retreat') AND f.root=?", (root.name,))}
    # the share does not tell names apart by case (or NFC/NFD): a row whose path differs only so is the same
    # file under its new spelling, kept with its decisions, never a new row (one candidate only, else exact)
    by_key: dict[str, list] = {}
    for rel, r in existing.items():
        by_key.setdefault(name_key(rel), []).append(r)
    found_rels = {f.rel_path for f in found}
    points = settings.analysis.video_fp_points
    chunk = settings.analysis.video_fp_chunk_bytes
    seen: set[str] = set()
    pending_writes = 0

    if prog is not None:  # reading parts of each new or changed video is the slow part: count it too
        need = sum(1 for f in found if f.kind == "video" and f.size is not None
                   and (f.rel_path not in existing or not _unchanged(f, existing[f.rel_path])))
        if need:
            prog.phase("動画の指紋", need)

    def compute_fp(f: _Found) -> str | None:
        if f.kind != "video" or f.size is None:
            return None
        if prog is not None:
            prog.advance()
        try:
            return video_fp(f.full_path, f.size, points, chunk)
        except OSError as e:
            report.errors.append(f"{f.full_path}: {e}")
            return None

    for f in found:
        seen.add(f.rel_path)
        row = existing.get(f.rel_path)
        if row is None:
            same = by_key.get(name_key(f.rel_path), [])
            if len(same) == 1 and same[0]["rel_path"] not in found_rels:
                row = same[0]
                conn.execute("UPDATE files SET rel_path=? WHERE id=?", (f.rel_path, row["id"]))
                seen.add(row["rel_path"])  # its old spelling is this file: not missing
                report.renamed += 1
        if row is not None and row["id"] in moved_away:
            retire(conn, row["id"])  # the row stays with the batch's record; the file found here gets its own
            row = None
        if row is not None and not row["present"] and not _unchanged(f, row):
            retire(conn, row["id"])  # a file gone earlier, another one here now: it may be a moved file (B1)
            row = None
        if row is None:
            cur = conn.execute(
                "INSERT INTO files (root, rel_path, kind, size, mtime_ns, fp, present) VALUES (?,?,?,?,?,?,1)",
                (root.name, f.rel_path, f.kind, f.size, f.mtime_ns, compute_fp(f)),
            )
            report.new += 1
            if f.kind in ("image", "video"):
                new_ids.append(cur.lastrowid)
        else:
            if _unchanged(f, row):
                if not row["present"]:  # an unchanged file that was seen before needs no write
                    conn.execute("UPDATE files SET present=1 WHERE id=?", (row["id"],))
                report.unchanged += 1
            else:
                conn.execute(
                    "UPDATE files SET kind=?, size=?, mtime_ns=?, fp=?, full_hash=NULL, analysis_state='pending',"
                    " analysis_error=NULL, present=1, codec=NULL, duration=NULL, width=NULL, height=NULL,"
                    " frame_interval_s=NULL, keyframe_interval_s=NULL WHERE id=?",
                    (f.kind, f.size, f.mtime_ns, compute_fp(f), row["id"]),
                )
                report.changed += 1
        pending_writes += 1
        if pending_writes >= COMMIT_EVERY:
            conn.commit()
            pending_writes = 0

    for rel, row in existing.items():
        if rel in seen or not row["present"]:
            continue
        if any(_under(rel, p) for p in failed):
            continue  # could not list that folder: do not claim its files are gone
        conn.execute("UPDATE files SET present=0 WHERE id=?", (row["id"],))
        report.missing += 1
        if row["kind"] in ("image", "video"):
            gone_ids.append(row["id"])

    _classify_sidecars(conn, root, settings, report)
    conn.commit()
    return new_ids, gone_ids


def _same_content(settings: Settings, old, new, hashes: dict[int, str | None],
                  report: ScanReport) -> bool:
    """The missing row `old` and the new row `new` (same kind and size) are one file (spec B1)."""
    if new["kind"] == "video":
        return bool(old["fp"]) and old["fp"] == new["fp"]
    known = old["full_hash"] or (old["fp"] if old["fp"] and old["fp"].startswith("b2:") else None)
    if known is None:
        return (name_key(os.path.basename(old["rel_path"])) == name_key(os.path.basename(new["rel_path"]))
                and old["mtime_ns"] is not None and old["mtime_ns"] == new["mtime_ns"])
    if new["id"] not in hashes:
        root = next(r for r in settings.roots if r.name == new["root"])
        path = os.path.join(root.path, new["rel_path"])
        try:
            hashes[new["id"]] = full_hash(path)
        except OSError as e:
            report.errors.append(f"{path}: {e}")
            hashes[new["id"]] = None
    return hashes[new["id"]] == known


def _join_moves(conn: sqlite3.Connection, settings: Settings, new_ids: list[int], gone_ids: list[int],
                report: ScanReport) -> None:
    """A file moved elsewhere (another folder or root, e.g. in Explorer) keeps its row, like a tool move
    (relocate.set_place): its analysis, faces and the owner's decisions stay with it. Only one-to-one matches."""
    if not new_ids or not gone_ids:
        return
    cols = "id, root, rel_path, kind, size, mtime_ns, fp, full_hash"
    gone_by: dict[tuple[str, int], list] = {}
    for i in range(0, len(gone_ids), 500):
        part = gone_ids[i:i + 500]
        for r in conn.execute(f"SELECT {cols} FROM files WHERE id IN ({','.join('?' * len(part))})", part):
            if r["size"] is not None:
                gone_by.setdefault((r["kind"], r["size"]), []).append(r)
    if not gone_by:
        return
    news = []
    for i in range(0, len(new_ids), 500):
        part = new_ids[i:i + 500]
        news += [r for r in conn.execute(f"SELECT {cols} FROM files WHERE id IN ({','.join('?' * len(part))})", part)
                 if (r["kind"], r["size"]) in gone_by]
    hashes: dict[int, str | None] = {}
    match_new: dict[int, list[int]] = {}
    match_old: dict[int, list[int]] = {}
    new_row = {r["id"]: r for r in news}
    for n in news:
        for o in gone_by[(n["kind"], n["size"])]:
            if _same_content(settings, o, n, hashes, report):
                match_new.setdefault(n["id"], []).append(o["id"])
                match_old.setdefault(o["id"], []).append(n["id"])
    for nid, olds in match_new.items():
        if len(olds) != 1 or len(match_old[olds[0]]) != 1:
            continue
        oid, n = olds[0], new_row[nid]
        conn.execute("UPDATE files SET parent_id=? WHERE parent_id=?", (oid, nid))
        conn.execute("DELETE FROM files WHERE id=?", (nid,))
        set_place(conn, oid, n["root"], n["rel_path"])
        conn.execute("UPDATE files SET size=?, mtime_ns=?, fp=COALESCE(?, fp), present=1 WHERE id=?",
                     (n["size"], n["mtime_ns"], n["fp"], oid))
        report.new -= 1
        report.missing -= 1
        report.moved += 1


def _classify_sidecars(conn: sqlite3.Connection, root: Root, settings: Settings, report: ScanReport) -> None:
    sidecar_exts = {e.lower() for e in settings.media.sidecar_exts}
    rows = conn.execute(
        "SELECT id, rel_path, kind, parent_id FROM files WHERE root=? AND present=1", (root.name,)
    ).fetchall()
    # (folder, stem) keys -> (media id, kind); videos win over images
    media: dict[tuple[str, str], tuple[int, str]] = {}
    for r in rows:
        if r["kind"] in ("image", "video"):
            folder, name = os.path.split(r["rel_path"])
            key = (name_key(folder), name_key(os.path.splitext(name)[0]))
            cur = media.get(key)
            if cur is None or (r["kind"] == "video" and cur[1] == "image"):
                media[key] = (r["id"], r["kind"])
    for r in rows:
        if r["kind"] in ("image", "video"):
            if r["parent_id"] is not None:  # only the rows that change are written
                conn.execute("UPDATE files SET parent_id=NULL WHERE id=?", (r["id"],))
            continue
        folder, name = os.path.split(r["rel_path"])
        stem, ext = os.path.splitext(name)
        parent = media.get((name_key(folder), name_key(stem))) if ext.lower() in sidecar_exts else None
        if parent:
            if (r["kind"], r["parent_id"]) != ("sidecar", parent[0]):
                conn.execute("UPDATE files SET kind='sidecar', parent_id=? WHERE id=?", (parent[0], r["id"]))
        else:
            if (r["kind"], r["parent_id"]) != ("other", None):
                conn.execute("UPDATE files SET kind='other', parent_id=NULL WHERE id=?", (r["id"],))
            report.other_files.append(os.path.join(root.path, r["rel_path"]))


def scan_roots(conn: sqlite3.Connection, settings: Settings, found_one=None, prog=None) -> ScanReport:
    """`found_one()`, if given, is called for every file found. `prog`, a pmm.progress.Progress, is told each
    root's listing (the last scan's count as a guide) and the video fingerprints. FingerprintSettingsChanged (nothing
    read) when the fingerprint settings are not the database's."""
    from pmm.fpsettings import check_fp_settings

    check_fp_settings(conn, settings)
    report = ScanReport()
    roots = list(settings.roots)
    new_ids: list[int] = []
    gone_ids: list[int] = []
    for i, root in enumerate(roots, 1):
        step = found_one
        if prog is not None:
            before = conn.execute("SELECT COUNT(*) FROM files WHERE root=? AND present=1", (root.name,)).fetchone()[0]
            prog.phase("読み込み" if len(roots) == 1 else f"読み込み {i}/{len(roots)}", before or None, estimate=True)
            step = prog.advance
        made, gone = _scan_root(conn, root, settings, report, step, prog)
        new_ids += made
        gone_ids += gone
    _join_moves(conn, settings, new_ids, gone_ids, report)
    conn.commit()
    if prog is not None:
        prog.end_phase()
    return report
