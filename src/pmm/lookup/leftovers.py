"""What a move to a person left in its Pre folder (spec 2026-12-06-pre-leftovers): the by-person page and the lookup
window move only the files with the person's face or the same content (2026-11-29), so the faceless, unanalysed and
like-nobody files of a folder stay in Pre. The move history knows where the folder's other files went; this offers
the files left to go there too, folder by folder, the owner picking. Reads the database only; the NAS only when
moving (run_lookup_move)."""
from __future__ import annotations

import ntpath
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field

from pmm.config import Settings
from pmm.fs.winmove import move_no_replace
from pmm.lookup.by_person import direct_files, folder_mark
from pmm.lookup.index import FolderKey, LookupIndex
from pmm.lookup.move import PlanBlocked, run_lookup_move
from pmm.lookup.view import _path
from pmm.move.executor import OneBackup
from pmm.move.relocate import split

PICKED = ("顔なし", "未解析")  # ticked at first: most likely the same shoot as the files that went
NOBODY = "似た人なし"  # a face like no one: perhaps someone else, unticked at first


@dataclass(frozen=True)
class Dest:
    path: str  # absolute folder the files went to
    name: str  # the person's name, or the folder's last part
    n: int  # photos and videos of the folder that went there and are still there
    last: str  # when the last of them went


@dataclass(frozen=True)
class LeftFile:
    fid: int
    word: str  # 顔なし | 未解析 | 似た人なし
    pick: bool  # ticked at first


@dataclass(frozen=True)
class Leftover:
    key: FolderKey  # (Pre root, rel lower-cased), as LookupIndex.folders
    path: str
    files: tuple[LeftFile, ...]  # the files left with no person, ascending
    others: tuple[str, ...]  # the files left with a person, counted ("Q の顔 2"): the by-person page or the window
    dests: tuple[Dest, ...]  # most files first
    mark: str  # folder_mark of all the folder's own files: changed files, another mark
    last: str  # the latest move from the folder

    @property
    def checked(self) -> bool:
        return any(f.pick for f in self.files)


def _norm(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path))


def origins(conn: sqlite3.Connection, settings: Settings) -> dict[FolderKey, list[Dest]]:
    """Pre folder -> where its photos and videos went by a finished move to a person (person_move, op done) and
    still are: the file's place now is the move's destination. Undone moves and files moved on since are no clue."""
    kinds = {r.name: r.kind for r in settings.roots}
    got: dict[FolderKey, dict[str, list]] = {}
    for src, dst, root, rel, at in conn.execute(
            "SELECT o.src, o.dst, f.root, f.rel_path, o.updated_at FROM move_ops o"
            " JOIN batches b ON b.id=o.batch_id JOIN files f ON f.id=o.file_id"
            " WHERE b.kind='person_move' AND o.state='done' AND f.present=1 AND f.kind IN ('image','video')"):
        frm, to = split(settings, src), split(settings, dst)
        if frm is None or to is None or kinds.get(frm[0]) != "unsorted" or kinds.get(to[0]) == "unsorted":
            continue
        if (root, _norm(rel)) != (to[0], _norm(to[1])):
            continue  # moved on (or back) since
        rel_dir = ntpath.dirname(frm[1]).replace("/", "\\").lower()
        place = ntpath.normpath(ntpath.dirname(dst))
        slot = got.setdefault((frm[0], rel_dir), {}).setdefault(_norm(place), [place, 0, ""])
        slot[1] += 1
        slot[2] = max(slot[2], at or "")
    return {k: [Dest(p, "", n, last) for p, n, last in v.values()] for k, v in got.items()}


def _name(index: LookupIndex, path: str) -> str:
    want = _norm(path)
    p = next((p for p in index.people.values() if p.dest and _norm(p.dest) == want), None)
    return p.name if p else ntpath.basename(ntpath.normpath(path))


def _word(index: LookupIndex, fid: int) -> str | None:
    """The file's word when no person has it (顔なし, 未解析, 似た人なし), else None."""
    if index.same.get(fid):
        return None
    rows = index.rows.get(fid)
    if rows:
        return None if rows[0][1] >= index.lookup.mid else NOBODY
    return "顔なし" if index.analysed.get(fid) else "未解析"


def _person_word(index: LookupIndex, fid: int) -> str:
    rows = index.rows.get(fid)
    key = rows[0][0] if rows else index.same[fid][0]
    p = index.people.get(key)
    return p.name if p else key[1].replace("/", "\\").rsplit("\\", 1)[-1]


def leftovers(conn: sqlite3.Connection, settings: Settings, index: LookupIndex,
              hide: dict[FolderKey, str] | None = None) -> list[Leftover]:
    """The Pre folders some files went from to a person, with files left that no person has; the latest moved
    first. `hide`: folder -> the mark it was skipped with (a folder whose files changed since is shown again)."""
    hide = hide or {}
    went = origins(conn, settings)
    direct = direct_files(index)
    out = []
    for key, dests in went.items():
        fids = sorted(direct.get(key, ()))
        if not fids:
            continue
        mark = folder_mark(fids)
        if hide.get(key) == mark:
            continue
        files, others = [], {}
        for f in fids:
            word = _word(index, f)
            if word is None:
                name = _person_word(index, f)
                others[name] = others.get(name, 0) + 1
            else:
                files.append(LeftFile(f, word, word in PICKED))
        if not files:
            continue
        ds = sorted((Dest(d.path, _name(index, d.path), d.n, d.last) for d in dests), key=lambda d: (-d.n, d.name))
        out.append(Leftover(key, _path(index, key), tuple(files),
                            tuple(f"{w} の顔 {n}" for w, n in sorted(others.items(), key=lambda x: (-x[1], x[0]))),
                            tuple(ds), mark, max(d.last for d in ds)))
    out.sort(key=lambda r: (r.last, r.key), reverse=True)
    return out


@dataclass(frozen=True)
class LeftPick:
    folder: FolderKey
    mark: str  # Leftover.mark when the page was made
    dest: str  # one of the folder's Dest.path
    fids: tuple[int, ...]  # the ticked files


@dataclass
class LeftRun:
    dests_total: int = 0
    dests_done: int = 0
    current: str = ""  # the name of the place being moved to
    moved: int = 0
    dups: int = 0
    changed: int = 0  # picks not moved: the folder changed, the place or a file is not offered any more
    skipped: dict = field(default_factory=dict)
    removed: int = 0
    left: int = 0
    stopped: list = field(default_factory=list)
    batch_ids: list = field(default_factory=list)


def run_leftovers(conn: sqlite3.Connection, settings: Settings, index: LookupIndex, picks: Iterable[LeftPick],
                  snapshot, mover=move_no_replace, progress=None, after=None) -> LeftRun:
    """Move the picked files, checked against the leftovers as they are now (not the skips): the folder's files
    the same (mark), the place one of its places, every file one left with no person; else the pick is counted as
    changed and nothing of it moves. One run_lookup_move per place (SnapshotRequired / BatchBusy raised before it);
    a move that stopped ends the run. `after(batch id)` after each batch, `progress(LeftRun)` after each place.
    The whole run keeps one copy of the database."""
    now = {r.key: r for r in leftovers(conn, settings, index)}
    run = LeftRun()
    places: dict[str, tuple[Dest, list[int], list[str]]] = {}
    for p in picks:
        row = now.get(p.folder)
        d = next((d for d in row.dests if _norm(d.path) == _norm(p.dest)), None) if row else None
        free = {f.fid for f in row.files} if row else set()
        if row is None or row.mark != p.mark or d is None or not p.fids or not set(p.fids) <= free:
            run.changed += 1
            continue
        slot = places.setdefault(_norm(d.path), (d, [], []))
        slot[1].extend(f for f in p.fids if f not in slot[1])
        if row.path not in slot[2]:
            slot[2].append(row.path)
    run.dests_total = len(places)
    backup = OneBackup()
    for d, fids, folders in places.values():
        run.current = d.name
        if progress:
            progress(run)
        try:
            r = run_lookup_move(conn, settings, fids, d.path, folders, snapshot, mover, backup=backup)
        except PlanBlocked:
            r = None
        if r is not None:
            run.moved += r.moved
            run.dups += r.dups
            for k, v in r.skipped.items():
                run.skipped[k] = run.skipped.get(k, 0) + v
            run.removed += len(r.removed)
            run.left += len(r.folders_left)
            run.batch_ids += r.batch_ids
            for bid in r.batch_ids:
                if after:
                    after(bid)
            if r.stopped:
                run.stopped.append(d.name)
        run.dests_done += 1
        if progress:
            progress(run)
        if r is not None and r.stopped:
            break
    run.current = ""
    if progress:
        progress(run)  # the end, also when every pick had changed and nothing moved
    return run


# -- 見送る: folders the owner looked at and leaves in Pre for now -----------------------------------------------


def skipped_leftovers(conn: sqlite3.Connection) -> dict[FolderKey, str]:
    """folder -> the mark it was skipped with."""
    return {(r[0], r[1]): r[2] for r in conn.execute("SELECT root, rel, mark FROM leftover_skips")}


def skip_leftovers(conn: sqlite3.Connection, folders: Iterable[tuple[FolderKey, str]], now=None) -> int:
    from pmm.move.journal import now_iso

    at = (now or now_iso)()
    rows = [(*key, mark, at) for key, mark in dict(folders).items()]
    conn.executemany("INSERT OR REPLACE INTO leftover_skips(root, rel, mark, skipped_at) VALUES (?,?,?,?)", rows)
    conn.commit()
    return len(rows)


def unskip_leftovers(conn: sqlite3.Connection, folders: Iterable[FolderKey]) -> None:
    conn.executemany("DELETE FROM leftover_skips WHERE root=? AND rel=?", list(folders))
    conn.commit()
