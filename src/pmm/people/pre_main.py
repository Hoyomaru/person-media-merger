"""Stage 3: who is mainly in a Pre file of two or more people, or a borderline one (spec 2026-11-21-lumps-design
5.5; owner's decision 2026-11-22).

pmm pre works the main people out again against the people (person_units' representative faces) and asks once
per set of people ("these N files are A and B?"); the owner unchecks the wrong files. Only a borderline file is
asked on its own. Every answer is the owner's fact about a file and a set of people (pre_main_links), each person
kept by its folder key and its fixed person's number when it has one, so rebuilding the people or the candidates
never loses it. A file answered "same" goes to those people (assemble); one answered "different" is not asked
with that set again.
"""
from __future__ import annotations

import json
import sqlite3

import numpy as np

from pmm.config import Settings
from pmm.db import rows_in
from pmm.people.decisions import Persons
from pmm.people.pre_people import key_resolver, number_of
from pmm.people.score import Unit
from pmm.people.source import FaceSet, FolderKey

COLS = ("file_id", "file_fp", "people", "verdict", "decided_at")
VERDICTS = ("same", "different")


def people_text(keys) -> str:
    """A candidate's people: the sorted keys as JSON (the form pre_main_candidates.people keeps)."""
    return json.dumps([list(k) for k in sorted({(str(k[0]), str(k[1])) for k in keys})], ensure_ascii=False)


def keys_of(text: str) -> list[FolderKey]:
    """The keys of a people JSON (of a candidate, or of an answer with numbers)."""
    return [(str(p[0]), str(p[1])) for p in json.loads(text)]


def answer_keys(conn: sqlite3.Connection, persons: Persons | None = None):
    """A function giving the current 1b people of an answer's people JSON (sorted, numbers followed)."""
    current = key_resolver(conn, persons)

    def keys(text: str) -> list[FolderKey]:
        return sorted({current((p[0], p[1]), p[2] if len(p) > 2 else None) for p in json.loads(text)})
    return keys


def _row(r) -> dict:
    return {k: r[i] for i, k in enumerate(COLS)}


def _get(conn: sqlite3.Connection, file_id: int, people: str) -> dict | None:
    r = conn.execute(f"SELECT {', '.join(COLS)} FROM pre_main_links WHERE file_id=? AND people=?",
                     (file_id, people)).fetchone()
    return _row(r) if r else None


def _put(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(f"INSERT OR REPLACE INTO pre_main_links({', '.join(COLS)}) VALUES (?,?,?,?,?)",
                 tuple(row[k] for k in COLS))


def record_main(conn: sqlite3.Connection, same: list[int], different: list[int], people: list[FolderKey],
                now: str) -> dict:
    """Write the owner's answers: the files of `same` are mainly these people, those of `different` are not (an
    answer for the same file and people is replaced). Returns {"rows": written, "replaced": the rows they
    replaced}, for undo."""
    keys = sorted({(str(k[0]), str(k[1])) for k in people})
    if not keys:
        raise ValueError("an answer needs people")
    text = json.dumps([[r, d, number_of(conn, (r, d))] for r, d in keys], ensure_ascii=False)
    rows, replaced = [], []
    try:
        for verdict, files in (("same", same), ("different", different)):
            for fid in sorted({int(f) for f in files}):
                fp = conn.execute("SELECT fp FROM files WHERE id=?", (fid,)).fetchone()
                row = {"file_id": fid, "file_fp": fp[0] if fp else None, "people": text, "verdict": verdict,
                       "decided_at": now}
                old = _get(conn, fid, text)
                if old is not None:
                    replaced.append(old)
                _put(conn, row)
                rows.append(row)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"rows": rows, "replaced": replaced}


def undo_main(conn: sqlite3.Connection, rows: list[dict], replaced: list[dict]) -> list[int]:
    """Take back answers written by record_main and put back the ones they replaced. A row changed since (another
    answer for the same file and people) is left as it is: its file id is returned, and its earlier row is not
    put back."""
    skipped: list[int] = []
    kept: set[tuple[int, str]] = set()
    try:
        for row in rows:
            key = (int(row["file_id"]), str(row["people"]))
            now = _get(conn, *key)
            if now is not None and (now["verdict"], now["decided_at"]) != (row["verdict"], row["decided_at"]):
                skipped.append(key[0])
                kept.add(key)
                continue
            conn.execute("DELETE FROM pre_main_links WHERE file_id=? AND people=?", key)
        for row in replaced:
            key = (int(row["file_id"]), str(row["people"]))
            if key in kept or row["verdict"] not in VERDICTS:
                continue
            json.loads(key[1])  # a people JSON, or the undo is refused
            _put(conn, {**{k: row.get(k) for k in COLS}, "file_id": key[0], "people": key[1],
                        "decided_at": str(row["decided_at"])})
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return skipped


def deny_latest(conn: sqlite3.Connection, file_id: int, now: str) -> dict | None:
    """The owner says a Pre file is not mainly the people of its latest "same" answer (X in A): that answer
    becomes "different" (same file and people, so the answer is replaced and not asked with them again). None
    when the file has no "same" answer. Returns {"rows", "replaced"} as record_main does, for undo_main."""
    r = conn.execute(f"SELECT {', '.join(COLS)} FROM pre_main_links WHERE file_id=? AND verdict='same'"
                     " ORDER BY decided_at DESC, rowid DESC LIMIT 1", (int(file_id),)).fetchone()
    if r is None:
        return None
    old = _row(r)
    row = {**old, "verdict": "different", "decided_at": now}
    try:
        _put(conn, row)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"rows": [row], "replaced": [old]}


def main_destinations(conn: sqlite3.Connection, persons: Persons, files: set[int] | None = None,
                      follow=None) -> dict[int, list[FolderKey]]:
    """File -> the current 1b people of its latest "same" answer. `files`: of these files only. `follow`: a
    function a key is passed through (a new person followed to where its Pre person goes)."""
    sql = "SELECT file_id, people, decided_at, rowid FROM pre_main_links WHERE verdict='same'"
    if files is None:
        rows = conn.execute(sql).fetchall()
    else:  # these files only, by the primary key: the cost follows them, not every answer
        rows = list(rows_in(conn, sql + " AND file_id IN ({marks})", sorted({int(f) for f in files})))
    if not rows:
        return {}
    latest: dict[int, str] = {}
    for fid, text, _, _ in sorted(rows, key=lambda r: (r[2], r[3])):
        latest[fid] = text
    keys = answer_keys(conn, persons)
    out: dict[int, list[FolderKey]] = {}
    for fid, text in latest.items():
        got = keys(text)
        if follow is not None:
            got = sorted({follow(k) for k in got})
        if got:
            out[fid] = got
    return out


def _skipped(conn: sqlite3.Connection) -> set[int]:
    """Pre files that are not asked here: answered "same" here already, in a Pre person (a member or an anchor of
    a "same" answer of stage 2), or matched with a person (stage 3)."""
    out = {r[0] for r in conn.execute("SELECT file_id FROM pre_main_links WHERE verdict='same'")}
    for f, a in conn.execute("SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='same'"):
        out |= {f, a}
    out |= {r[0] for r in conn.execute("SELECT file_id FROM pre_person_links WHERE verdict != 'different'")}
    return out


def build_main(conn: sqlite3.Connection, settings: Settings, faces: FaceSet, units: list[Unit]) -> dict[str, int]:
    """Write pre_main_candidates again for the latest pmm pre run (no commit). Each Pre file marked combo or
    pending is worked out against the units' representative faces (main_by_vecs): main people and not
    borderline: asked with every file of the same people at once; borderline: asked on its own, with the people
    the judgement showed; no face of anyone: not asked. A file said not to be a set of people is not asked with
    it again. `faces`: the Pre faces build_pre loaded; `units`: person_units."""
    from pmm.structure.members import main_by_vecs

    conn.execute("DELETE FROM pre_main_candidate_files")
    conn.execute("DELETE FROM pre_main_candidates")
    st = {"main_groups": 0, "main_files": 0, "main_borderline": 0}
    run = conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]
    units = [u for u in units if len(u.rep_vecs)]
    if run is None or not units or not len(faces):
        return st
    marked = {r[0] for r in conn.execute("SELECT file_id FROM pre_file_marks WHERE mark IN ('combo','pending')")}
    wanted = marked - _skipped(conn)
    if not wanted:
        return st
    vecs = np.concatenate([u.rep_vecs for u in units]).astype(np.float32)
    owners = [u.key for u in units for _ in range(len(u.rep_vecs))]
    got = main_by_vecs(conn, faces, wanted, vecs, owners, settings)
    keys = answer_keys(conn)
    said_not: dict[int, set[str]] = {}
    for fid, text in conn.execute("SELECT file_id, people FROM pre_main_links WHERE verdict='different'"):
        said_not.setdefault(fid, set()).add(people_text(keys(text)))
    groups: dict[str, dict[int, str]] = {}  # people -> file -> its ratios
    lone: list[tuple[str, int, str]] = []
    for fid in sorted(got):
        m = got[fid]
        people = m["people"] or (sorted(m["ratios"]) if m["borderline"] else [])
        if not people:
            continue
        text = people_text(people)
        if text in said_not.get(fid, ()):
            continue
        ratios = json.dumps([[k[0], k[1], round(float(r), 4)] for k, r in sorted(m["ratios"].items())],
                            ensure_ascii=False)
        if m["borderline"]:
            lone.append((text, fid, ratios))
        else:
            groups.setdefault(text, {})[fid] = ratios

    def add(text: str, borderline: int, files: dict[int, str]) -> None:
        cid = conn.execute("INSERT INTO pre_main_candidates(run_id, people, borderline, n_open) VALUES (?,?,?,?)",
                           (run, text, borderline, len(files))).lastrowid
        conn.executemany("INSERT INTO pre_main_candidate_files(candidate_id, file_id, ratios) VALUES (?,?,?)",
                         [(cid, f, r) for f, r in sorted(files.items())])

    for text, files in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        add(text, 0, files)
    for text, fid, ratios in lone:
        add(text, 1, {fid: ratios})
    st["main_groups"] = len(groups)
    st["main_files"] = sum(len(f) for f in groups.values())
    st["main_borderline"] = len(lone)
    return st
