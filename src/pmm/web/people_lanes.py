"""Stage 1b lanes: which proposals of the latest `pmm people` run are still open under the current decisions."""
from __future__ import annotations

import sqlite3

from pmm.people.decisions import Persons, file_rejections, file_verdicts, kind_overrides, mix_verdicts

PEOPLE_LANES = ("pairs", "files", "mix", "kinds")
PEOPLE_LANE_LABELS = {"pairs": "フォルダの組", "files": "1件ずつのファイル", "mix": "混入の疑い", "kinds": "フォルダの種類"}
SUBS = ("normal", "attention")
SUB_LABELS = {"normal": "普通", "attention": "要注意"}


def latest_run(conn: sqlite3.Connection) -> int | None:
    return conn.execute("SELECT MAX(id) FROM people_runs").fetchone()[0]


def _rows(conn: sqlite3.Connection, run: int, lane: str | None):
    q = ("SELECT p.id, p.lane, p.sub, p.file_id, fa.root, fa.rel_dir, fb.root, fb.rel_dir FROM people_proposals p"
         " JOIN people_folders fa ON fa.id=p.a_folder_id LEFT JOIN people_folders fb ON fb.id=p.b_folder_id"
         " WHERE p.run_id=?")
    args: tuple = (run,)
    if lane:
        q += " AND p.lane=?"
        args += (lane,)
    return conn.execute(q + " ORDER BY p.id", args).fetchall()


def _open(conn: sqlite3.Connection, lane: str | None) -> list[tuple[int, str, str]]:
    """(id, lane, sub) of the open proposals, in lane order."""
    run = latest_run(conn)
    if run is None:
        return []
    persons = Persons.load(conn)
    files, mixes, kinds = file_verdicts(conn), mix_verdicts(conn), kind_overrides(conn)
    rejected = {(fid, persons.person_of(f)) for fid, fs in file_rejections(conn).items() for f in fs}
    out = []
    for pid, ln, sub, fid, ar, ad, br, bd in _rows(conn, run, lane):
        if ln == "pairs":
            pa, pb = persons.person_of((ar, ad)), persons.person_of((br, bd))
            if pa == pb or persons.different(pa, pb):
                continue
        elif ln == "files" and (fid in files or (fid, persons.person_of((br, bd))) in rejected):
            continue
        elif ln == "mix" and (fid in mixes or fid in files  # moved to a person named: decided too
                              or (br is not None and (fid, persons.person_of((br, bd))) in rejected)):
            continue
        elif ln == "kinds" and (ar, ad) in kinds:
            continue
        out.append((pid, ln, sub))
    return out


def open_all(conn: sqlite3.Connection) -> list[tuple[int, str, str]]:
    """Every open proposal as (id, lane, sub): work it out once per page and derive the rest from it."""
    return _open(conn, None)


def pick(rows: list[tuple[int, str, str]], lane: str, sub: str | None = None) -> list[int]:
    return [pid for pid, ln, s in rows if ln == lane and (sub is None or s == sub)]


def counts_of(rows: list[tuple[int, str, str]]) -> dict[str, dict[str, int]]:
    out = {lane: {s: 0 for s in SUBS} for lane in PEOPLE_LANES}
    for _, lane, sub in rows:
        out[lane][sub] += 1
    return out


def open_proposals(conn: sqlite3.Connection, lane: str, sub: str | None = None) -> list[int]:
    return pick(_open(conn, lane), lane, sub)


def new_since(conn: sqlite3.Connection) -> str | None:
    """Spec 1c-3 2.2: the time of the last op of the person move that finished last (undone ones do not count);
    files analysed after it are "new". None before any person move."""
    return conn.execute(
        "SELECT MAX(o.updated_at) FROM move_ops o JOIN batches b ON b.id=o.batch_id"
        " WHERE b.kind='person_move' AND b.state='done'").fetchone()[0]


def is_new(conn: sqlite3.Connection, p, since: str) -> bool:
    """A pair with a file analysed after `since` in either folder; a file analysed after it. No time: not new."""
    if p["lane"] == "files":
        row = conn.execute("SELECT analyzed_at FROM files WHERE id=?", (p["file_id"],)).fetchone()
        return bool(row and row[0] and row[0] > since)
    if p["lane"] != "pairs":
        return False
    return conn.execute(
        "SELECT 1 FROM people_members m JOIN files f ON f.id=m.file_id WHERE m.folder_id IN (?, ?)"
        " AND f.analyzed_at > ? LIMIT 1", (p["a_folder_id"], p["b_folder_id"], since)).fetchone() is not None


def only_new(conn: sqlite3.Connection, rows: list[tuple[int, str, str]], since: str) -> list[tuple[int, str, str]]:
    """The pair and file rows of `rows` that are new (other lanes are dropped). The same rule as is_new, in three
    queries for the whole page instead of one or two per proposal."""
    new_files = {r[0] for r in conn.execute("SELECT id FROM files WHERE analyzed_at > ?", (since,))}
    new_folders = {r[0] for r in conn.execute(
        "SELECT DISTINCT m.folder_id FROM people_members m JOIN files f ON f.id=m.file_id WHERE f.analyzed_at > ?",
        (since,))}
    run = latest_run(conn)
    props = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT id, a_folder_id, b_folder_id, file_id FROM people_proposals WHERE run_id=? AND lane IN ('pairs','files')",
        (run,))}
    out = []
    for pid, lane, sub in rows:
        p = props.get(pid)
        if p is None:
            continue
        a, b, fid = p
        if (lane == "files" and fid in new_files) or (lane == "pairs" and (a in new_folders or b in new_folders)):
            out.append((pid, lane, sub))
    return out


def people_counts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    return counts_of(_open(conn, None))


def fixed_folders(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """The folders of numbered (stage 1c) people. Their pairs are left out of bulk accept: undo refuses to split
    them, so a bulk "same" on them could not be taken back in one Z."""
    try:
        return {(r, d) for r, d in conn.execute("SELECT root, rel_dir FROM person_folders")}
    except sqlite3.OperationalError:  # a database from before stage 1c
        return set()


def bulk_ok(p, people, fixed: set[tuple[str, str]]) -> bool:
    """Whether a proposal (a row with lane, sub, score, n_matched, n_reps, a_root/a_dir, b_root/b_dir) may be
    accepted in bulk. Being still open is checked by the caller."""
    if p["sub"] != "normal" or p["score"] is None or p["score"] < people.bulk_min_score:
        return False
    if p["lane"] == "pairs":
        return ((p["n_matched"] or 0) >= people.bulk_min_matched
                and (p["a_root"], p["a_dir"]) not in fixed and (p["b_root"], p["b_dir"]) not in fixed)
    if p["lane"] == "files":
        return p["n_reps"] is not None and p["n_matched"] == p["n_reps"]
    return False


def bulk_candidates(conn: sqlite3.Connection, people, lane: str, rows: list[tuple[int, str, str]]) -> list[int]:
    """The open proposals of `rows` in `lane` that may be accepted in bulk, highest score first (then by id)."""
    if lane not in ("pairs", "files"):
        return []
    want = set(pick(rows, lane, "normal"))
    if not want:
        return []
    fixed = fixed_folders(conn)
    prev = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute(
            "SELECT p.id, p.lane, p.sub, p.score, p.n_matched, p.n_reps, fa.root AS a_root, fa.rel_dir AS a_dir,"
            " fb.root AS b_root, fb.rel_dir AS b_dir FROM people_proposals p"
            " JOIN people_folders fa ON fa.id=p.a_folder_id LEFT JOIN people_folders fb ON fb.id=p.b_folder_id"
            " WHERE p.run_id=? AND p.lane=?", (latest_run(conn), lane)).fetchall()
    finally:
        conn.row_factory = prev
    ok = [p for p in found if p["id"] in want and bulk_ok(p, people, fixed)]
    return [p["id"] for p in sorted(ok, key=lambda p: (-p["score"], p["id"]))]
