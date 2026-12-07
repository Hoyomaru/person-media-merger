"""Pre by person (spec 2026-11-27-pre-by-person 4.1): every Pre folder whose own files make a candidate, under its
top candidate, in tiers 確実 / 高 / 中; and the one click that moves a person's picked folders (4.3)."""
from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from statistics import median

from pmm.config import Settings
from pmm.fs.winmove import move_no_replace
from pmm.lookup.index import LookupIndex
from pmm.lookup.move import MoveResult, PlanBlocked, run_lookup_move
from pmm.lookup.view import Cand, _path, judge
from pmm.move.executor import OneBackup

TIERS = ("確実", "高", "中")
SURE_GAP = 0.10  # 確実 by faces: the person's files lead the next other person by this much (median), 2026-11-29


@dataclass(frozen=True)
class FolderRow:
    key: tuple[str, str]  # (Pre root, rel lower-cased): an element of LookupIndex.folders
    path: str
    fids: tuple[int, ...]  # the folder's own files, ascending
    tier: str
    cand: Cand  # the top candidate
    second: str  # the second candidate's name, or ""
    mark: str  # folder_mark(fids)
    close: bool = False  # faces lead the next other person by less than SURE_GAP: unticked at first (2026-11-29)
    take: tuple[int, ...] = ()  # what a click moves: the files counted for the person (2026-11-29); the rest stay


@dataclass(frozen=True)
class PersonGroup:
    person: tuple[str, str]
    name: str
    kind_word: str
    dest: str
    rows: tuple[FolderRow, ...]  # 確実, 高, 中; within a tier in path order

    def count(self, tier: str) -> tuple[int, int]:
        """(folders, files a click moves) of a tier."""
        rows = [r for r in self.rows if r.tier == tier]
        return len(rows), sum(len(r.take) for r in rows)


def direct_files(index: LookupIndex) -> dict[tuple[str, str], list[int]]:
    """Each Pre folder's own files (not its subfolders')."""
    direct: dict[tuple[str, str], list[int]] = {}
    for (root, rel), (fid, _) in index.files.items():
        i = rel.rfind("\\")
        direct.setdefault((root, rel[:i] if i >= 0 else ""), []).append(fid)
    return direct


def folder_mark(fids: Iterable[int]) -> str:
    """A short mark of a set of files: the same files, the same mark."""
    return hashlib.sha1(",".join(map(str, sorted(fids))).encode()).hexdigest()[:16]


def tier_of(cands: tuple[Cand, ...], holds_share: bool = True, clear_lead: bool = True) -> str:
    """確実 only when the top person also holds the folder's share (judge's rule): one same file in a big folder of
    others is not sure (final review). By faces alone, also only when they lead the next person clearly: a file at
    0.72 with another person at 0.70 is one candidate yet not sure (2026-11-29)."""
    top = cands[0]
    if holds_share and (top.n_same > 0 or (top.level == "高" and len(cands) == 1 and clear_lead)):
        return "確実"
    return "高" if top.level == "高" else "中"


def _holds_share(index: LookupIndex, fids: list[int], top: Cand) -> bool:
    base = len({f for f in fids if f in index.rows or f in index.same})
    need = 1 if base == 1 else max(2, index.lookup.folder_share * base)
    return top.n_files >= need


def _runner_up(index: LookupIndex, fids: list[int], top: Cand) -> tuple[float, tuple[str, str] | None]:
    """Over the files the top person tops: the median lead over each file's next other person, and the person most
    often next (the folder's second when no other person tops a file). A folder inside the top person's own folder
    (kanon\\健全 under kanon) is not another person."""
    root, base = top.person[0], top.person[1].replace("/", "\\").lower()

    def other(p: tuple[str, str]) -> bool:
        d = p[1].replace("/", "\\").lower()
        return p != top.person and not (p[0] == root and (base == "" or d.startswith(base + "\\")))

    gaps, nexts = [], {}
    for f in fids:
        rows = index.rows.get(f)
        if not rows or rows[0][0] != top.person:
            continue
        nxt = next((r for r in rows[1:] if other(r[0])), None)
        gaps.append(rows[0][1] - (nxt[1] if nxt else 0.0))
        if nxt:
            nexts[nxt[0]] = nexts.get(nxt[0], 0) + 1
    second = max(sorted(nexts), key=nexts.get) if nexts else None
    return (median(gaps) if gaps else 1.0), second


def taken(index: LookupIndex, fids: Iterable[int], person: tuple[str, str]) -> tuple[int, ...]:
    """The files a click moves for this person: a file of the same content in their folders, or their face on top
    (at least `mid`, judge's count). Faceless, unanalysed and other people's files stay in Pre, so nothing unknown
    reaches the person folder: there, a faceless file would follow its folder for good (2026-11-29)."""
    out = []
    for f in fids:
        rows = index.rows.get(f)
        if person in index.same.get(f, ()) or (rows and rows[0][0] == person and rows[0][1] >= index.lookup.mid):
            out.append(f)
    return tuple(sorted(out))


def file_words(index: LookupIndex, row: FolderRow) -> list[tuple[int, str, bool]]:
    """Each file of the folder: (file id, a word for it, whether a click moves it without 全部). The word is the
    name of the person its face is most like, 似た人なし below `mid`, 顔なし or 未解析."""
    take, out = set(row.take), []
    for f in row.fids:
        rows = index.rows.get(f)
        if f in take:
            word = row.cand.name
        elif rows:
            p = index.people.get(rows[0][0])
            word = (p.name if p else rows[0][0][1].rsplit("\\", 1)[-1]) if rows[0][1] >= index.lookup.mid                 else "似た人なし"
        else:
            word = "顔なし" if index.analysed.get(f) else "未解析"
        out.append((f, word, f in take))
    return out


_NO_PERSON = ("似た人なし", "顔なし", "未解析")


def stay_reasons(words: list[tuple[int, str, bool]]) -> list[str]:
    """Why the files a click leaves in Pre stay, counted, so the row says it without 中を見る (2026-11-29):
    other people's faces first (most first), then 似た人なし, 顔なし, 未解析."""
    n: dict[str, int] = {}
    for _, word, take in words:
        if not take:
            n[word] = n.get(word, 0) + 1
    people = sorted((w for w in n if w not in _NO_PERSON), key=lambda w: (-n[w], w))
    return [f"{w} の顔 {n[w]}" for w in people] + [f"{w} {n[w]}" for w in _NO_PERSON if w in n]


def mix_kind(words: list[tuple[int, str, bool]]) -> str:
    """The row's mark (owner's words, 2026-11-30): 混在 when a file left in Pre has another person's face,
    顔なし入り when only 顔なし / 似た人なし / 未解析 files are left, "" when a click moves every file."""
    stay = {word for _, word, take in words if not take}
    if not stay:
        return ""
    return "混在" if stay - set(_NO_PERSON) else "顔なし入り"


def row_of(index: LookupIndex, key: tuple[str, str], fids: Iterable[int]) -> FolderRow | None:
    """The folder's row, or None when its files make no candidate."""
    got = tuple(sorted(fids))
    cands, has = judge(index, list(got))
    if not has:
        return None
    gap, nxt = _runner_up(index, list(got), cands[0])
    if len(cands) > 1:
        second = cands[1].name
    else:
        p = index.people.get(nxt) if nxt else None
        second = (p.name if p else nxt[1].replace("/", "\\").rsplit("\\", 1)[-1]) if nxt else ""
    tier = tier_of(cands, _holds_share(index, list(got), cands[0]), gap >= SURE_GAP)
    close = tier != "確実" and cands[0].n_same == 0 and gap < SURE_GAP
    return FolderRow(key, _path(index, key), got, tier, cands[0], second, folder_mark(got), close,
                     taken(index, got, cands[0].person))


def group_by_person(index: LookupIndex, hide: dict[tuple[str, str], str] | None = None) -> list[PersonGroup]:
    """The people with at least one folder, most 確実 folders first, then most files, then by name. `hide`: folder
    -> mark of the folders the owner skipped (見送る); one whose files changed since is shown again."""
    hide = hide or {}
    by: dict[tuple[str, str], list[FolderRow]] = {}
    for key, fids in sorted(direct_files(index).items()):
        row = row_of(index, key, fids)
        if row is not None and hide.get(key) != row.mark:
            by.setdefault(row.cand.person, []).append(row)
    groups = []
    for person, rows in by.items():
        rows.sort(key=lambda r: (TIERS.index(r.tier), r.key))
        top = rows[0].cand
        groups.append(PersonGroup(person, top.name, top.kind_word, top.dest, tuple(rows)))
    groups.sort(key=lambda g: (-g.count("確実")[0], -sum(len(r.take) for r in g.rows), g.name))
    return groups


BREAKDOWN = ("確実", "高", "中", "予定", "残る", "見送り", "移した残り", "候補なし")


def pre_breakdown(index: LookupIndex, groups: list[PersonGroup], hide: dict[tuple[str, str], str],
                  plan: Iterable[tuple[str, str]],
                  leftover: Iterable[tuple[str, str]] = ()) -> dict[str, tuple[int, int]]:
    """What is left in Pre, by why (2026-12-01, the goal Pre -> 0): word -> (folders, files). 確実 / 高 / 中: the
    files a click would move from folders not yet in the plan; 予定: those in the plan; 残る: the files a click
    leaves in Pre (no face, another person's); 見送り: skipped folders; 移した残り: folders this page does not show
    that a move to a person left files in (`leftover`, the page /pre/leftovers, 2026-12-06); 候補なし: the other
    folders this page does not show (no candidate, many people; the lookup window). Every Pre file is in exactly
    one."""
    plan, leftover = set(plan), set(leftover)
    out = {w: [0, 0] for w in BREAKDOWN}

    def add(word: str, n: int, folder: bool = True) -> None:
        if n:
            out[word][0] += int(folder)
            out[word][1] += n

    shown = set()
    for g in groups:
        for r in g.rows:
            shown.add(r.key)
            add("予定" if r.key in plan else r.tier, len(r.take))
            add("残る", len(r.fids) - len(r.take))
    for key, fids in direct_files(index).items():
        if key not in shown:
            add("見送り" if key in hide else "移した残り" if key in leftover else "候補なし", len(fids))
    return {w: (f, n) for w, (f, n) in out.items()}


@dataclass(frozen=True)
class Pick:
    folder: tuple[str, str]  # FolderRow.key
    tier: str
    mark: str
    whole: bool = False  # every file of the folder, not only the person's (the owner looked inside, 2026-11-29)


@dataclass
class GroupMove:
    result: MoveResult | None  # None: nothing to move
    changed: int  # picked folders not moved because they changed since the page was made


def still_same(index: LookupIndex, person: tuple[str, str], picks: list[Pick],
               any_tier: bool = False) -> tuple[list[FolderRow], int]:
    """The picked folders as they are now, kept only when this person still tops them with the same tier and the
    same files (spec 4.3); the rest are counted as changed."""
    direct = direct_files(index)
    rows, changed = [], 0
    whole = {p.folder for p in picks if p.whole}
    for p in dict.fromkeys(picks):
        fids = direct.get(p.folder)
        row = row_of(index, p.folder, fids) if fids else None
        if row is None or row.cand.person != person or (row.tier != p.tier and not any_tier) or row.mark != p.mark:
            changed += 1
        elif row.key not in {r.key for r in rows}:
            rows.append(replace(row, take=row.fids) if row.key in whole else row)
    return rows, changed


def move_group(conn: sqlite3.Connection, settings: Settings, index: LookupIndex, person: tuple[str, str],
               picks: list[Pick], snapshot, mover=move_no_replace, backup: OneBackup | None = None) -> GroupMove:
    """One click: the files of the picked folders still the same, into the person's folder, by one
    run_lookup_move (SnapshotRequired / BatchBusy as it raises them). Nothing left: GroupMove(None, changed), no
    batch."""
    rows, changed = still_same(index, person, picks)
    if not rows:
        return GroupMove(None, changed)
    p = index.people.get(person)
    if p is None or not p.dest:
        raise ValueError("移す先の人物別フォルダが分かりません")
    fids = [f for r in rows for f in r.take]
    try:
        result = run_lookup_move(conn, settings, fids, p.dest, [r.path for r in rows], snapshot, mover,
                                 backup=backup)
    except PlanBlocked:
        return GroupMove(None, changed)
    return GroupMove(result, changed)


# -- 予定制 (2026-11-29): the page puts folders in a plan, one run moves the plan ---------------------------------


@dataclass(frozen=True)
class PlanRow:
    folder: tuple[str, str]  # FolderRow.key
    person: tuple[str, str]
    tier: str
    mark: str
    whole: bool
    n: int  # the files it would move when it was put in the plan
    added_at: str


def planned(conn: sqlite3.Connection) -> dict[tuple[str, str], PlanRow]:
    return {(r[0], r[1]): PlanRow((r[0], r[1]), (r[2], r[3]), r[4], r[5], bool(r[6]), r[7], r[8])
            for r in conn.execute("SELECT root, rel, person_root, person_dir, tier, mark, whole, n, added_at"
                                  " FROM bp_plans ORDER BY person_root, person_dir, root, rel")}


def add_to_plan(conn: sqlite3.Connection, index: LookupIndex, person: tuple[str, str], picks: list[Pick],
                now=None) -> tuple[int, int]:
    """Put the picked folders still the same (still_same) in the plan, replacing a folder already there. Moves
    nothing. Returns (folders put in, picks that had changed)."""
    from pmm.move.journal import now_iso

    rows, changed = still_same(index, person, picks)
    whole = {p.folder for p in picks if p.whole}
    at = (now or now_iso)()
    conn.executemany("INSERT OR REPLACE INTO bp_plans(root, rel, person_root, person_dir, tier, mark, whole, n,"
                     " added_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     [(*r.key, *person, r.tier, r.mark, int(r.key in whole), len(r.take), at) for r in rows])
    conn.commit()
    return len(rows), changed


def remove_from_plan(conn: sqlite3.Connection, folders: Iterable[tuple[str, str]]) -> None:
    conn.executemany("DELETE FROM bp_plans WHERE root=? AND rel=?", list(folders))
    conn.commit()


@dataclass
class PlanRun:
    people_total: int = 0
    people_done: int = 0
    current: str = ""  # the person being moved
    moved: int = 0
    dups: int = 0
    changed: int = 0
    skipped: dict = field(default_factory=dict)
    removed: int = 0
    left: int = 0
    stopped: list = field(default_factory=list)  # names of people whose move stopped (continue from the history)
    batch_ids: list = field(default_factory=list)


def run_plan(conn: sqlite3.Connection, settings: Settings, index: LookupIndex, snapshot, mover=move_no_replace,
             progress=None, after=None) -> PlanRun:
    """Move the plan, one person at a time, each by move_group (checked again: what changed since it was put in
    stays in Pre and is counted). A person's rows leave the plan once their move ran (its batch is in the
    history). SnapshotRequired / BatchBusy before a person's move: raised, that person and the rest stay in the
    plan. A move that stopped (the NAS not answering): the run stops there. `after(batch id)` runs after each
    batch (the lumps); `progress(PlanRun)` after each person. The whole run keeps one copy of the database."""
    rows = planned(conn)
    people: dict[tuple[str, str], list[PlanRow]] = {}
    for r in rows.values():
        people.setdefault(r.person, []).append(r)
    run = PlanRun(people_total=len(people))
    backup = OneBackup()
    for person, mine in people.items():
        p = index.people.get(person)
        run.current = p.name if p else person[1]
        if progress:
            progress(run)
        try:
            got = move_group(conn, settings, index, person, [Pick(r.folder, r.tier, r.mark, r.whole) for r in mine],
                             snapshot, mover, backup)
        except ValueError:  # the person's folder is not known any more: nothing of theirs can move
            got = GroupMove(None, len(mine))
        remove_from_plan(conn, [r.folder for r in mine])
        run.changed += got.changed
        r = got.result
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
                run.stopped.append(run.current)
        run.people_done += 1
        if progress:
            progress(run)
        if r is not None and r.stopped:
            break
    run.current = ""
    return run


# -- 見送る (2026-11-29): folders the owner looked at and will not move from this page -----------------------------


def skipped(conn: sqlite3.Connection) -> dict[tuple[str, str], tuple[tuple[str, str], str, str]]:
    """folder -> (the person it was under, its mark, when)."""
    return {(r[0], r[1]): ((r[2], r[3]), r[4], r[5]) for r in conn.execute(
        "SELECT root, rel, person_root, person_dir, mark, skipped_at FROM bp_skips ORDER BY skipped_at DESC, root, rel")}


def hidden(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """For group_by_person: folder -> the mark it was skipped with."""
    return {k: v[1] for k, v in skipped(conn).items()}


def skip_folders(conn: sqlite3.Connection, index: LookupIndex, person: tuple[str, str],
                 folders: list[tuple[tuple[str, str], str]], now=None) -> tuple[int, int]:
    """Skip the folders still under this person with the files the page showed (folder, mark); a folder in the
    plan leaves it. Returns (skipped, changed)."""
    from pmm.move.journal import now_iso

    rows, changed = still_same(index, person, [Pick(f, "", m) for f, m in folders], any_tier=True)
    at = (now or now_iso)()
    conn.executemany("INSERT OR REPLACE INTO bp_skips(root, rel, person_root, person_dir, mark, skipped_at)"
                     " VALUES (?,?,?,?,?,?)", [(*r.key, *person, r.mark, at) for r in rows])
    conn.executemany("DELETE FROM bp_plans WHERE root=? AND rel=?", [r.key for r in rows])
    conn.commit()
    return len(rows), changed


def unskip_folders(conn: sqlite3.Connection, folders: Iterable[tuple[str, str]]) -> None:
    conn.executemany("DELETE FROM bp_skips WHERE root=? AND rel=?", list(folders))
    conn.commit()
