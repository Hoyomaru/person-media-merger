"""`scan [--roots name,...]` (design doc 4.3): make `files` match the roots, and `folders` match the person roots.

Read-only on the scanned tree. Taken from the old pmm's scan/scanner.py, without the part that looked at move_ops
(`moved_away`: the Rust side's move points a row at its new place itself), and with the `folders` rows added: every
folder of a person root has a row (made here; the root itself is ""), and a folder no longer there gets present=0
(its row stays: it carries the owner's role and person).

Writes go in short transactions (design doc 5.1): one opens at the first write and is committed at a file boundary
once it has been held for MAX_HOLD_S, and before every slow read of the share (a video's fingerprint, a full hash), so
the Rust side never waits long for the database. A cancel stops at a file boundary and keeps what was written.
"""

import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Root, Settings
from pmm_worker.errors import Cancelled, ExitCode, WorkerError
from pmm_worker.fs.fingerprint import full_hash, video_fp
from pmm_worker.fs.naming import name_key
from pmm_worker.protocol import Emitter

GONE = "\x00gone:"  # appended to the path of a stale row that stood where another file now is (never deleted)
MAX_HOLD_S = 0.2
FP_SETTINGS_KEY = "video_fp_settings"


@dataclass
class ScanReport:
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    missing: int = 0
    renamed: int = 0  # same file, its name now spelled with other case (or NFC/NFD)
    moved: int = 0  # same file moved elsewhere (e.g. in Explorer), its row kept: not counted in new or missing
    errors: int = 0
    unreachable: list[str] = field(default_factory=list)  # names of roots whose top folder could not be listed
    folders_new: int = 0
    folders_gone: int = 0

    def summary(self) -> dict[str, Any]:
        """The `result` line (design doc 4.4)."""
        return {
            "new": self.new,
            "changed": self.changed,
            "unchanged": self.unchanged,
            "missing": self.missing,
            "renamed": self.renamed,
            "moved": self.moved,
            "unreachable": self.unreachable,
            "errors": self.errors,
            "folders": {"new": self.folders_new, "gone": self.folders_gone},
        }


class _Tx:
    """Short write transactions on an autocommit connection (BEGIN IMMEDIATE at the first write)."""

    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], float] = time.monotonic):
        self.conn = conn
        self._clock = clock
        self._began = 0.0

    def execute(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            self._began = self._clock()
        return self.conn.execute(sql, tuple(args))

    def commit(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("COMMIT")

    def rollback(self) -> None:
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")

    def tick(self) -> None:
        """Called at a file boundary."""
        if self.conn.in_transaction and self._clock() - self._began >= MAX_HOLD_S:
            self.commit()


class _Run:
    """What one scan carries around: the connection, the settings and the ways to report."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings, emit: Emitter, cancel: CancelWatch):
        self.tx = _Tx(conn)
        self.settings = settings
        self.emit = emit
        self.cancel = cancel
        self.report = ScanReport()

    def rows(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        cur = self.tx.conn.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(sql, tuple(args)).fetchall()

    def warn(self, path: str, e: BaseException) -> None:
        self.report.errors += 1
        self.emit.item("warn", f"読めませんでした: {e}", path=path)

    def boundary(self) -> None:
        """A file boundary: stop here on a cancel, and let the Rust side in now and then."""
        self.cancel.check()
        self.tx.tick()


@dataclass
class _Found:
    rel_path: str
    full_path: str
    kind: str  # image | video | other (sidecars are decided afterwards)
    size: int | None
    mtime_ns: int | None


def _walk(run: _Run, root: Root, step: Callable[[], None]) -> tuple[list[_Found], list[str], list[str]]:
    """Return (files, folders seen, failed folder prefixes). A failed prefix of "" means the root itself is
    unreadable; "" is among the folders seen only when the root could be listed."""
    s = run.settings
    excluded = {name_key(n) for n in s.exclude_dirnames}
    found: list[_Found] = []
    dirs: list[str] = []
    failed: list[str] = []
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        run.cancel.check()
        full_dir = os.path.join(root.path, rel_dir) if rel_dir else root.path
        try:
            with os.scandir(full_dir) as it:
                entries = list(it)
        except OSError as e:
            run.warn(full_dir, e)
            failed.append(rel_dir)
            continue
        if rel_dir == "":
            dirs.append("")
        for entry in entries:
            rel = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue  # never follow links into other trees
                if entry.is_dir(follow_symlinks=False):
                    if name_key(entry.name) not in excluded:
                        dirs.append(rel)
                        stack.append(rel)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError as e:
                run.warn(entry.path, e)
                continue
            ext = os.path.splitext(entry.name)[1].lower()
            kind = "image" if ext in s.image_exts else "video" if ext in s.video_exts else "other"
            size = mtime_ns = None
            try:
                st = entry.stat(follow_symlinks=False)
                size, mtime_ns = st.st_size, st.st_mtime_ns
            except OSError as e:
                run.warn(entry.path, e)
            found.append(_Found(rel, entry.path, kind, size, mtime_ns))
            step()
    return found, dirs, failed


def _under(rel: str, prefix: str) -> bool:
    return prefix == "" or rel == prefix or rel.startswith(prefix + os.sep)


def _unchanged(f: _Found, row: sqlite3.Row) -> bool:
    """The stored row still describes the file found (no new fingerprint or analysis needed)."""
    same = f.size is not None and row["size"] == f.size and row["mtime_ns"] == f.mtime_ns
    # a stored 'sidecar' row may now be media (or vice versa): treat a media/other flip as a change
    old_media = row["kind"] in ("image", "video")
    kind_ok = (row["kind"] == f.kind) if (old_media or f.kind != "other") else True
    retry_fp = f.kind == "video" and row["fp"] is None  # earlier read error: try again
    return same and kind_ok and not retry_fp


def root_answers(path: str) -> bool:
    """Whether a root's place can be seen: the folder itself, or the folder above it (a root not made yet sits on a
    share that answers)."""
    return os.path.isdir(path) or os.path.isdir(os.path.dirname(os.path.normpath(path)))


def _retire(run: _Run, file_id: int) -> None:
    """Move a row out of the way of its path (marked gone, never deleted): its file is elsewhere now."""
    run.tx.execute("UPDATE files SET rel_path=rel_path || ?, present=0 WHERE id=?", (f"{GONE}{file_id}", file_id))


def _set_place(run: _Run, file_id: int, root: str, rel: str) -> None:
    """Point the row at its new place; a different row still recorded there is moved out of the way."""
    for (other,) in run.tx.execute(
        "SELECT id FROM files WHERE root=? AND rel_path=? AND id<>?", (root, rel, file_id)
    ).fetchall():
        _retire(run, other)
    run.tx.execute("UPDATE files SET root=?, rel_path=? WHERE id=?", (root, rel, file_id))


def _scan_root(run: _Run, root: Root, label: str) -> tuple[list[int], list[int]]:
    """Returns (ids of the image/video rows made new, ids of the image/video rows found missing) in this scan, for
    _join_moves."""
    report, s, emit = run.report, run.settings, run.emit
    new_ids: list[int] = []
    gone_ids: list[int] = []
    count = 0

    def step() -> None:
        nonlocal count
        count += 1
        emit.progress("walk", count, None)

    emit.phase("walk", label, None)
    found, dirs, failed = _walk(run, root, step)
    emit.progress("walk", count, None, force=True)
    if "" in failed and not root_answers(root.path):  # the share itself is not answering: nothing of it was read
        report.unreachable.append(root.name)
        emit.item("error", f"最上位フォルダ {root.name} に届きません", path=root.path)
    existing = {
        r["rel_path"]: r
        for r in run.rows(
            "SELECT id, rel_path, kind, size, mtime_ns, fp, present FROM files WHERE root=?", (root.name,)
        )
    }
    # the share does not tell names apart by case (or NFC/NFD): a row whose path differs only so is the same file
    # under its new spelling, kept with its analysis, never a new row (one candidate only, else exact)
    by_key: dict[str, list[sqlite3.Row]] = {}
    for rel, r in existing.items():
        by_key.setdefault(name_key(rel), []).append(r)
    found_rels = {f.rel_path for f in found}
    seen: set[str] = set()

    # reading parts of each new or changed video is the slow part: count it too
    need = sum(
        1
        for f in found
        if f.kind == "video"
        and f.size is not None
        and (f.rel_path not in existing or not _unchanged(f, existing[f.rel_path]))
    )
    fp_done = 0
    if need:
        emit.phase("video_fp", "動画の指紋", need)

    def compute_fp(f: _Found) -> str | None:
        nonlocal fp_done
        if f.kind != "video" or f.size is None:
            return None
        run.tx.commit()  # never hold the database while reading the share
        fp_done += 1
        emit.progress("video_fp", fp_done, need, force=fp_done == need)
        try:
            return video_fp(f.full_path, f.size, s.video_fp_points, s.video_fp_chunk_bytes)
        except OSError as e:
            run.warn(f.full_path, e)
            return None

    for f in found:
        run.boundary()
        seen.add(f.rel_path)
        # decide first (reads only), then read the share if needed, then write: each file is written whole
        row = existing.get(f.rel_path)
        respelled = None
        if row is None:
            same = by_key.get(name_key(f.rel_path), [])
            if len(same) == 1 and same[0]["rel_path"] not in found_rels:
                row = respelled = same[0]
        retire_id = None
        if row is not None and not row["present"] and not _unchanged(f, row):
            retire_id = row["id"]  # a file gone earlier, another one here now: it may be a moved file
            row = None
        fp = compute_fp(f) if row is None or not _unchanged(f, row) else None

        if respelled is not None:
            run.tx.execute("UPDATE files SET rel_path=? WHERE id=?", (f.rel_path, respelled["id"]))
            seen.add(respelled["rel_path"])  # its old spelling is this file: not missing
            report.renamed += 1
        if retire_id is not None:
            _retire(run, retire_id)
        if row is None:
            cur = run.tx.execute(
                "INSERT INTO files (root, rel_path, kind, size, mtime_ns, fp, present) VALUES (?,?,?,?,?,?,1)",
                (root.name, f.rel_path, f.kind, f.size, f.mtime_ns, fp),
            )
            report.new += 1
            if f.kind in ("image", "video"):
                assert cur.lastrowid is not None
                new_ids.append(cur.lastrowid)
        elif _unchanged(f, row):
            if not row["present"]:  # an unchanged file that was seen before needs no write
                run.tx.execute("UPDATE files SET present=1 WHERE id=?", (row["id"],))
            report.unchanged += 1
        else:
            run.tx.execute(
                "UPDATE files SET kind=?, size=?, mtime_ns=?, fp=?, full_hash=NULL, analysis_state='pending',"
                " analysis_error=NULL, present=1, codec=NULL, duration=NULL, width=NULL, height=NULL,"
                " frame_interval_s=NULL, keyframe_interval_s=NULL WHERE id=?",
                (f.kind, f.size, f.mtime_ns, fp, row["id"]),
            )
            report.changed += 1

    for rel, row in existing.items():
        if rel in seen or not row["present"]:
            continue
        if any(_under(rel, p) for p in failed):
            continue  # could not list that folder: do not claim its files are gone
        run.boundary()
        run.tx.execute("UPDATE files SET present=0 WHERE id=?", (row["id"],))
        report.missing += 1
        if row["kind"] in ("image", "video"):
            gone_ids.append(row["id"])

    _classify_sidecars(run, root)
    if root.kind == "person":
        _sync_folders(run, root, dirs, failed)
    run.tx.commit()
    return new_ids, gone_ids


def _sync_folders(run: _Run, root: Root, dirs: list[str], failed: list[str]) -> None:
    """Give every folder seen a present row, and mark the rows of folders no longer there present=0 (rows stay)."""
    report = run.report
    existing = {
        r["rel_dir"]: r for r in run.rows("SELECT id, rel_dir, present FROM folders WHERE root=?", (root.name,))
    }
    by_key: dict[str, list[sqlite3.Row]] = {}
    for rel, r in existing.items():
        by_key.setdefault(name_key(rel), []).append(r)
    dir_set = set(dirs)
    seen: set[str] = set()
    for d in dirs:
        run.boundary()
        seen.add(d)
        row = existing.get(d)
        if row is None:
            # the same folder with its name spelled in other case keeps its row (and the owner's role)
            same = by_key.get(name_key(d), [])
            if len(same) == 1 and same[0]["rel_dir"] not in dir_set:
                row = same[0]
                run.tx.execute("UPDATE folders SET rel_dir=? WHERE id=?", (d, row["id"]))
                seen.add(row["rel_dir"])
        if row is None:
            run.tx.execute("INSERT INTO folders (root, rel_dir, present) VALUES (?, ?, 1)", (root.name, d))
            report.folders_new += 1
        elif not row["present"]:
            run.tx.execute("UPDATE folders SET present=1 WHERE id=?", (row["id"],))
    for rel, row in existing.items():
        if rel in seen or not row["present"]:
            continue
        if any(_under(rel, p) for p in failed):
            continue  # could not list there: do not claim it is gone
        run.boundary()
        run.tx.execute("UPDATE folders SET present=0 WHERE id=?", (row["id"],))
        report.folders_gone += 1


def _same_content(run: _Run, old: sqlite3.Row, new: sqlite3.Row, hashes: dict[int, str | None]) -> bool:
    """The missing row `old` and the new row `new` (same kind and size) are one file."""
    if new["kind"] == "video":
        return bool(old["fp"]) and old["fp"] == new["fp"]
    known = old["full_hash"] or (old["fp"] if old["fp"] and old["fp"].startswith("b2:") else None)
    if known is None:
        was = old["rel_path"].split(GONE)[0]  # a row moved out of the way keeps its name before the mark
        return (
            name_key(os.path.basename(was)) == name_key(os.path.basename(new["rel_path"]))
            and old["mtime_ns"] is not None
            and old["mtime_ns"] == new["mtime_ns"]
        )
    if new["id"] not in hashes:
        run.cancel.check()
        root = next(r for r in run.settings.roots if r.name == new["root"])
        path = os.path.join(root.path, new["rel_path"])
        try:
            hashes[new["id"]] = full_hash(path)
        except OSError as e:
            run.warn(path, e)
            hashes[new["id"]] = None
    return hashes[new["id"]] == known


def _by_ids(run: _Run, cols: str, ids: list[int]) -> list[sqlite3.Row]:
    out: list[sqlite3.Row] = []
    for i in range(0, len(ids), 500):
        part = ids[i : i + 500]
        out += run.rows(f"SELECT {cols} FROM files WHERE id IN ({','.join('?' * len(part))})", part)
    return out


_JOIN_COLS = "id, root, rel_path, kind, size, mtime_ns, fp, full_hash"


def _join_moves(run: _Run, new_ids: list[int], gone_ids: list[int]) -> None:
    """A file moved elsewhere (another folder or root, e.g. in Explorer) keeps its row, like a move by the app: its
    analysis, faces and the owner's verdicts stay with it. Only one-to-one matches.

    First what this scan made new and found missing. Then what an earlier scan left: one stopped after it had written
    the file's new place but before this step, or one of only some roots (`--roots`). Such a new row has nothing of its
    own yet: not analysed, no verdict, no operation, no frame-grab match. A row the app retreated is never joined: its
    file is in the retreat folder, and the undo needs the row."""
    news_of, gones_of = set(new_ids), set(gone_ids)
    _join(run, _by_ids(run, _JOIN_COLS, new_ids), _by_ids(run, _JOIN_COLS, gone_ids), news_of, gones_of)
    left_gone = run.rows(
        f"SELECT {_JOIN_COLS} FROM files f WHERE present=0 AND kind IN ('image','video') AND size IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM move_log m WHERE m.file_id=f.id AND m.action='retreat'"
        " AND m.state IN ('planned','done','undo_failed'))"
    )
    if not left_gone:
        return
    left_new = run.rows(
        f"SELECT {_JOIN_COLS} FROM files f WHERE present=1 AND kind IN ('image','video') AND analysis_state='pending'"
        " AND NOT EXISTS (SELECT 1 FROM frames WHERE file_id=f.id)"
        " AND NOT EXISTS (SELECT 1 FROM verdicts WHERE file_id=f.id)"
        " AND NOT EXISTS (SELECT 1 FROM move_log WHERE file_id=f.id)"
        " AND NOT EXISTS (SELECT 1 FROM framegrab_matches WHERE image_id=f.id OR video_id=f.id)"
        " AND NOT EXISTS (SELECT 1 FROM framegrab_checked WHERE image_id=f.id)"
    )
    known = {r.name for r in run.settings.roots}
    _join(run, [r for r in left_new if r["root"] in known], left_gone, news_of, gones_of)


def _join(run: _Run, made: list[sqlite3.Row], gone: list[sqlite3.Row], new_ids: set[int], gone_ids: set[int]) -> None:
    """Join the rows of `made` to those of `gone` that are the same file. `new_ids`, `gone_ids`: what the report has
    counted as new and missing."""
    report = run.report
    gone_by: dict[tuple[str, int], list[sqlite3.Row]] = {}
    for r in gone:
        if r["size"] is not None:
            gone_by.setdefault((r["kind"], r["size"]), []).append(r)
    news = [r for r in made if (r["kind"], r["size"]) in gone_by]
    # all reads of the share first (full hashes), outside any transaction
    hashes: dict[int, str | None] = {}
    match_new: dict[int, list[int]] = {}
    match_old: dict[int, list[int]] = {}
    new_row = {r["id"]: r for r in news}
    for n in news:
        for o in gone_by[(n["kind"], n["size"])]:
            if _same_content(run, o, n, hashes):
                match_new.setdefault(n["id"], []).append(o["id"])
                match_old.setdefault(o["id"], []).append(n["id"])
    for nid, olds in match_new.items():
        if len(olds) != 1 or len(match_old[olds[0]]) != 1:
            continue
        run.boundary()
        oid, n = olds[0], new_row[nid]
        # an analysis running beside this scan may have come to the new row meanwhile: then it stays
        if run.tx.execute("SELECT 1 FROM frames WHERE file_id=?", (nid,)).fetchone():
            continue
        run.tx.execute("UPDATE files SET parent_id=? WHERE parent_id=?", (oid, nid))
        run.tx.execute("DELETE FROM files WHERE id=?", (nid,))
        _set_place(run, oid, n["root"], n["rel_path"])
        run.tx.execute(
            "UPDATE files SET size=?, mtime_ns=?, fp=COALESCE(?, fp), present=1 WHERE id=?",
            (n["size"], n["mtime_ns"], n["fp"], oid),
        )
        report.new -= nid in new_ids
        report.missing -= oid in gone_ids
        report.moved += 1


# the language (or the use) players put between a video's name and the subtitle's extension: "z.ja.srt", "z.zh-Hans.ass"
_SUBTITLE_TAG = re.compile(r"\.(?:[a-z]{2,3}(?:[-_][a-z0-9]{2,8})*|forced|default)", re.IGNORECASE)
_SUBTITLE_EXTS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi", ".sup"})


def _sidecar_stems(stem: str, ext: str) -> Iterator[str]:
    """What the media file of the sidecar `stem` + `ext` may be called without its extension, the likeliest first."""
    yield stem
    for _ in range(2 if ext in _SUBTITLE_EXTS else 0):  # "z.ja.forced.srt"
        stem, tag = os.path.splitext(stem)
        if not _SUBTITLE_TAG.fullmatch(tag):
            return
        yield stem


def _classify_sidecars(run: _Run, root: Root) -> None:
    """Join each sidecar to the photo or video beside it: the one whose whole name it carries ("x.jpg.xmp"), else the
    one of the same stem ("x.xmp"), else, for subtitles, without the language ("x.ja.srt")."""
    sidecar_exts = run.settings.sidecar_exts
    rows = run.rows("SELECT id, rel_path, kind, parent_id FROM files WHERE root=? AND present=1", (root.name,))
    # (folder, stem) keys -> (media id, kind); videos win over images
    media: dict[tuple[str, str], tuple[int, str]] = {}
    whole: dict[tuple[str, str], int] = {}  # (folder, whole name) -> media id
    for r in rows:
        if r["kind"] in ("image", "video"):
            folder, name = os.path.split(r["rel_path"])
            whole[(name_key(folder), name_key(name))] = r["id"]
            key = (name_key(folder), name_key(os.path.splitext(name)[0]))
            cur = media.get(key)
            if cur is None or (r["kind"] == "video" and cur[1] == "image"):
                media[key] = (r["id"], r["kind"])
    for r in rows:
        if r["kind"] in ("image", "video"):
            if r["parent_id"] is not None:  # only the rows that change are written
                run.tx.execute("UPDATE files SET parent_id=NULL WHERE id=?", (r["id"],))
            continue
        folder, name = os.path.split(r["rel_path"])
        stem, ext = os.path.splitext(name)
        parent = None
        if ext.lower() in sidecar_exts:
            in_folder = name_key(folder)
            parent = whole.get((in_folder, name_key(stem)))
            for s in _sidecar_stems(stem, ext.lower()) if parent is None else ():
                if found := media.get((in_folder, name_key(s))):
                    parent = found[0]
                    break
        if parent is not None:
            if (r["kind"], r["parent_id"]) != ("sidecar", parent):
                run.tx.execute("UPDATE files SET kind='sidecar', parent_id=? WHERE id=?", (parent, r["id"]))
        elif (r["kind"], r["parent_id"]) != ("other", None):
            run.tx.execute("UPDATE files SET kind='other', parent_id=NULL WHERE id=?", (r["id"],))


def fp_settings_json(settings: Settings) -> str:
    """meta.video_fp_settings for these settings, spelled as the old pmm's fpsettings did (the database's first value came from it)."""
    return json.dumps({"points": list(settings.video_fp_points), "chunk_bytes": settings.video_fp_chunk_bytes})


def check_fp_settings(conn: sqlite3.Connection, settings: Settings) -> None:
    """The video fingerprint settings the database's fingerprints were taken with, kept in meta: with other settings
    every recorded video would read as changed. Recorded the first time; afterwards a difference stops the scan
    before anything is read (exit code 4)."""
    now = fp_settings_json(settings)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (FP_SETTINGS_KEY, now))
        (was,) = conn.execute("SELECT value FROM meta WHERE key=?", (FP_SETTINGS_KEY,)).fetchone()
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if was != now:
        raise WorkerError(
            ExitCode.BAD_ARGS,
            "config",
            "設定の analysis.video_fp_points・video_fp_chunk_bytes が、この DB で動画の指紋を取ったときと違います。"
            "このままでは記録した動画がすべて変わったと読まれるので、何もせずに止めました",
            f"video fingerprint settings {now} differ from the database's {was}",
        )


def pick_roots(settings: Settings, names: str | None) -> list[Root]:
    """The roots named in --roots (comma separated, case-insensitive), or all of them."""
    if not names:
        return list(settings.roots)
    by_name = {r.name.casefold(): r for r in settings.roots}
    wanted = [n.strip() for n in names.split(",") if n.strip()]
    unknown = [n for n in wanted if n.casefold() not in by_name]
    if unknown or not wanted:
        raise WorkerError(ExitCode.BAD_ARGS, "config", "--roots に設定に無い名前があります", f"unknown roots {unknown}")
    return list(dict.fromkeys(by_name[n.casefold()] for n in wanted))


def scan_roots(
    conn: sqlite3.Connection,
    settings: Settings,
    emit: Emitter,
    cancel: CancelWatch,
    roots: list[Root] | None = None,
) -> ScanReport:
    check_fp_settings(conn, settings)
    run = _Run(conn, settings, emit, cancel)
    roots = list(settings.roots) if roots is None else roots
    new_ids: list[int] = []
    gone_ids: list[int] = []
    try:
        for i, root in enumerate(roots, 1):
            label = "読み込み" if len(roots) == 1 else f"読み込み {i}/{len(roots)}"
            made, gone = _scan_root(run, root, label)
            new_ids += made
            gone_ids += gone
        _join_moves(run, new_ids, gone_ids)
        run.tx.commit()
    except Cancelled:
        run.tx.commit()  # each file was written whole: keep what was done
        raise
    except BaseException:
        run.tx.rollback()
        raise
    return run.report
