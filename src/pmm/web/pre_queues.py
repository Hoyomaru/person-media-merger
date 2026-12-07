"""What the Pre pages still ask, in the order they ask it: the Pre people waiting for a person (/pre/match) and
the files whose main people are open (/pre/main). Read by those pages, the home screen's next step and the
undo of a move (no routes here)."""
from __future__ import annotations

import sqlite3

from pmm.lumps.pre_fresh import current_heads
from pmm.people.pre_main import keys_of, people_text


def match_queue(conn: sqlite3.Connection, settings, run: int) -> tuple[list[int], dict[int, list[tuple]], dict[int, int]]:
    """Pre people still waiting for a person: heads of the latest run's candidates that are heads still and none
    of whose members has an answer yet; those with a duplicate's person first, then the largest. Also each one's
    candidate rows by rank, and member -> head."""
    rows: dict[int, list[tuple]] = {}
    for r in conn.execute("SELECT head_file_id, rank, person_root, person_dir, score, n_matched, n_reps, via_dup, via_scene"
                          " FROM pre_match_candidates WHERE run_id=? ORDER BY head_file_id, rank", (run,)):
        rows.setdefault(r[0], []).append(tuple(r))
    if not rows:
        return [], rows, {}
    heads = current_heads(conn, settings)
    size: dict[int, int] = {}
    for h in heads.values():
        size[h] = size.get(h, 0) + 1
    answered = {heads.get(r[0], r[0]) for r in conn.execute(
        "SELECT DISTINCT file_id FROM pre_person_links WHERE verdict != 'different'")}
    live = [h for h in rows if heads.get(h) == h and h not in answered]
    live.sort(key=lambda h: (-max(r[7] for r in rows[h]), -size.get(h, 0), h))
    return live, rows, heads


def answered_again(conn: sqlite3.Connection, row: dict) -> bool:
    """The file was answered again (for another person) after this row was written."""
    mine = conn.execute("SELECT rowid FROM pre_person_links WHERE file_id=? AND person_root=? AND person_dir=?",
                        (int(row["file_id"]), str(row["person_root"]), str(row["person_dir"]))).fetchone()
    if mine is None:
        return False  # gone or replaced: undo_match decides
    return conn.execute("SELECT 1 FROM pre_person_links WHERE file_id=? AND rowid>?",
                        (int(row["file_id"]), mine[0])).fetchone() is not None


def main_answers(conn: sqlite3.Connection) -> tuple[set[int], set[tuple[int, str]]]:
    """Files answered "same" (for any people), and (file, people keys JSON) said "different"."""
    same: set[int] = set()
    different: set[tuple[int, str]] = set()
    for fid, text, verdict in conn.execute("SELECT file_id, people, verdict FROM pre_main_links"):
        if verdict == "same":
            same.add(fid)
        else:
            different.add((fid, people_text(keys_of(text))))
    return same, different


def main_order(info: dict[int, tuple]) -> list[int]:
    """Sets of people first (the largest first), then the borderline files."""
    return sorted(info, key=lambda c: (info[c][1], -info[c][2], c))


def main_queue(conn: sqlite3.Connection, run: int) -> tuple[list[int], dict[int, tuple], dict[int, list[int]]]:
    """The latest run's main-people candidates with files still open (no "same" answer, not said "different" to
    these people), in the order they are asked; each candidate's (people, borderline, n_open); open files."""
    same, different = main_answers(conn)
    info = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT id, people, borderline, n_open FROM pre_main_candidates WHERE run_id=?", (run,))}
    files: dict[int, list[int]] = {}
    if info:
        for cid, fid in conn.execute(
                "SELECT f.candidate_id, f.file_id FROM pre_main_candidate_files f JOIN pre_main_candidates c"
                " ON c.id=f.candidate_id WHERE c.run_id=? ORDER BY f.candidate_id, f.file_id", (run,)):
            if fid not in same and (fid, info[cid][0]) not in different:
                files.setdefault(cid, []).append(fid)
    return [c for c in main_order(info) if c in files], info, files
