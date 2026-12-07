"""Which files belong to each fixed person (person_files), and who is mainly in a file of a mix / several-people
folder. Files of a one-person folder stay with that person even when several people are in them (owner's call).
"""
from __future__ import annotations

import json
import sqlite3

import numpy as np

from pmm.config import FacesSettings, Settings
from pmm.db import rows_in
from pmm.people.decisions import Persons, file_verdicts, mix_verdicts
from pmm.people.source import load_faces
from pmm.structure.persons import candidates, person_of_folder, resolve

BORDER = 0.1  # a ratio this close to the line is asked, not decided
MAIN_KINDS = ("mixed", "multi")


def judge(faces: list[tuple[int, float, int | None]], kind: str, fs: FacesSettings):
    """faces: (frame id, area, person id or None). Returns (main people sorted, ratio per person, borderline).
    Image: a person's largest face against the largest face of all. Video: the share of frames with a face in
    which the person appears."""
    if not faces:
        return [], {}, False
    ratios: dict[int, float] = {}
    if kind == "video":
        frames = {f for f, _, _ in faces}
        line = fs.main_video_presence
        for p in {p for _, _, p in faces if p is not None}:
            ratios[p] = len({f for f, _, q in faces if q == p}) / len(frames)
    else:
        biggest = max(a for _, a, _ in faces) or 1.0
        line = fs.main_image_area_ratio
        for p in {p for _, _, p in faces if p is not None}:
            ratios[p] = max(a for _, a, q in faces if q == p) / biggest
    people = sorted(p for p, r in ratios.items() if r >= line)
    border = any(abs(r - line) <= BORDER for r in ratios.values())
    return people, ratios, border


def _fixed(conn: sqlite3.Connection) -> list[int]:
    return [r[0] for r in conn.execute("SELECT id FROM persons WHERE merged_into IS NULL ORDER BY number")]


def _folder(conn: sqlite3.Connection, key):
    return conn.execute("SELECT * FROM people_folders WHERE root=? AND rel_dir=?", key).fetchone()


def main_by_reps(conn: sqlite3.Connection, store, settings: Settings, file_ids: set[int],
                 rep_owner: dict[int, object]) -> dict[int, dict]:
    """Who is mainly in each file, against representative faces read from the store. rep_owner: representative
    face id -> owner (a fixed person's id, or a 1b person's key). No store, nothing."""
    if store is None or not rep_owner or not file_ids:
        return {}
    reps = list(rep_owner)
    wanted = set(file_ids)
    wanted |= {r[0] for r in rows_in(conn, "SELECT file_id FROM faces WHERE id IN ({marks})", reps)}
    fs = load_faces(conn, store, settings.people, wanted)
    row_of = {int(f): i for i, f in enumerate(fs.face_ids.tolist())}
    rep_rows = [row_of[f] for f in reps if f in row_of]
    if not rep_rows:
        return {}
    return main_by_vecs(conn, fs, file_ids, fs.vecs[rep_rows], [rep_owner[f] for f in reps if f in row_of], settings)


def main_by_vecs(conn: sqlite3.Connection, faces, file_ids: set[int], rep_vecs: np.ndarray, owners: list,
                 settings: Settings) -> dict[int, dict]:
    """Who is mainly in each file: each of its faces in `faces` goes to the owner of its most alike representative
    (rep_vecs[i] belongs to owners[i]) when alike enough, then judge() decides. Returns file id ->
    {"people", "ratios", "borderline", "best"}; best: owner -> (similarity, face row, representative index) of
    that owner's most alike face. Files without a usable face are left out."""
    if not len(rep_vecs) or not file_ids:
        return {}
    ids = sorted(file_ids)
    kinds = dict(rows_in(conn, "SELECT id, kind FROM files WHERE id IN ({marks})", ids))
    wanted = set(ids)
    rows_of: dict[int, list[int]] = {}  # file id -> face rows, built once
    for i, f in enumerate(faces.file_ids.tolist()):
        if f in wanted:
            rows_of.setdefault(int(f), []).append(i)
    wanted_faces = [int(faces.face_ids[r]) for fid in ids for r in rows_of.get(fid, [])]
    boxes = {r[0]: (r[1], r[2], r[3], r[4], r[5])
             for r in rows_in(conn, "SELECT id, frame_id, x1, y1, x2, y2 FROM faces WHERE id IN ({marks})", wanted_faces)}
    all_rows = [r for fid in ids for r in rows_of.get(fid, [])]
    top: dict[int, tuple[int, float]] = {}  # face row -> (most alike representative, similarity)
    for i in range(0, len(all_rows), 4096):  # one matrix product per block of faces
        block = all_rows[i:i + 4096]
        sims = faces.vecs[block] @ rep_vecs.T
        arg = sims.argmax(axis=1)
        for r, j, v in zip(block, arg.tolist(), sims[np.arange(len(block)), arg].tolist(), strict=True):
            top[r] = (j, v)
    out = {}
    for fid in ids:
        rows = rows_of.get(fid, [])
        if not rows:
            continue
        found = []
        best: dict = {}
        for r in rows:
            face = boxes[int(faces.face_ids[r])]
            j, v = top[r]
            who = owners[j] if v >= settings.people.review_threshold else None
            found.append((face[0], (face[3] - face[1]) * (face[4] - face[2]), who))
            if who is not None and (who not in best or v > best[who][0]):
                best[who] = (float(v), r, j)
        people, ratios, border = judge(found, kinds.get(fid, "image"), settings.faces)
        if ratios:
            out[fid] = {"people": people, "ratios": ratios, "borderline": border, "best": best}
    return out


def main_people(conn: sqlite3.Connection, store, settings: Settings, skip: set[int] | None = None) -> list[dict]:
    """Files of mix / several-people folders with a face of a fixed person: who is mainly in each. Files in
    `skip` are left out."""
    rep_owner: dict[int, int] = {}
    for pid in _fixed(conn):
        for (face_id,) in conn.execute(
                "SELECT r.face_id FROM people_reps r JOIN people_folders f ON f.id=r.folder_id"
                " JOIN person_folders pf ON pf.root=f.root AND pf.rel_dir=f.rel_dir WHERE pf.person_id IN"
                " (SELECT id FROM persons WHERE id=? OR merged_into=?)", (pid, pid)):
            rep_owner.setdefault(face_id, pid)
    files = {r[0] for r in conn.execute(
        "SELECT m.file_id FROM people_members m JOIN people_folders pf ON pf.id=m.folder_id"
        " WHERE m.has_face=1 AND pf.est_kind IN ('mixed','multi')")} - (skip or set())
    got = main_by_reps(conn, store, settings, files, rep_owner)
    return [{"file_id": fid, **got[fid]} for fid in sorted(got)]


def choose_main(conn: sqlite3.Connection, file_id: int, person_ids: list[int], now: str) -> None:
    conn.execute("INSERT OR REPLACE INTO main_choices(file_id, persons, decided_at) VALUES (?,?,?)",
                 (file_id, ",".join(str(p) for p in sorted(person_ids)), now))
    conn.commit()


def _combo(conn: sqlite3.Connection, people: list[int]) -> int:
    key = ",".join(str(p) for p in sorted(people))
    row = conn.execute("SELECT id FROM combos WHERE persons=?", (key,)).fetchone()
    if row:
        return row[0]
    number = None
    if len(people) >= 3:
        conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES ('G', 0)")
        conn.execute("UPDATE counters SET value=value+1 WHERE name='G'")
        number = conn.execute("SELECT value FROM counters WHERE name='G'").fetchone()[0]
    return conn.execute("INSERT INTO combos(number, persons) VALUES (?, ?)", (number, key)).lastrowid


def _fixed_by_key(conn: sqlite3.Connection) -> dict:
    """1b person key -> the fixed person that owns any of its folders (merges followed)."""
    persons = Persons.load(conn)
    return {persons.person_of((root, rel)): resolve(conn, pid)
            for pid, root, rel in conn.execute("SELECT person_id, root, rel_dir FROM person_folders")}


_PRE_PERSON = ("pre", "pre_person", "pre_main", "dup", "scene")  # Pre lumps that can have a person (stage 3, scene)


def _lump_rows(conn: sqlite3.Connection) -> tuple[dict[int, tuple[int | None, int | None, str]], set[int], int]:
    """person_files rows from the lumps (spec 2026-11-21-lumps-design 6.1): a row only when the destination is a
    fixed person (a combo: every person fixed). Person-root lumps and the Pre lumps that can have a person (the
    owner's stage 3 answers, duplicates): those give reason 'pre' ('dup' for a duplicate's lump); a new person
    from Pre has no number yet, so none. Also every file in those lumps, and how many combos were made."""
    fixed = _fixed_by_key(conn)
    flags = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT file_id, has_face, in_majority FROM people_members")}
    rows: dict[int, tuple[int | None, int | None, str]] = {}
    in_lumps: set[int] = set()
    combos = 0
    marks = ",".join("?" * len(_PRE_PERSON))
    for fid, dest, proot, pdir, combo, why in conn.execute(
            "SELECT f.file_id, l.dest, l.person_root, l.person_dir, l.combo, l.why FROM lump_files f"
            f" JOIN lumps l ON l.id=f.lump_id WHERE l.why NOT LIKE 'pre%' OR l.why IN ({marks})", _PRE_PERSON):
        in_lumps.add(fid)
        pre = "dup" if why == "dup" else "pre" if why in _PRE_PERSON else None
        if dest == "person":
            pid = fixed.get((proot, pdir))
            if pid is None:
                continue
            if pre:
                reason = pre
            elif why == "folder":
                has_face, in_major = flags.get(fid, (None, None))
                reason = "majority" if in_major else "faceless" if has_face == 0 else "folder"
            else:
                reason = "file" if why == "approved" else "main"
            rows[fid] = (pid, None, reason)
        elif dest == "combo":
            pids = [fixed.get(tuple(k)) for k in json.loads(combo)]
            if all(p is not None for p in pids):
                rows[fid] = (None, _combo(conn, sorted(set(pids))), pre or "combo")
                combos += 1
    return rows, in_lumps, combos


def refresh(conn: sqlite3.Connection, store, settings: Settings, timings=None) -> dict[str, int]:
    """Work out the lumps and person_files again. Person-root files take their fixed person from their lump;
    the other files from the latest 1b build, the 1b decisions and the owner's main choices, as before. The lumps
    commit first and person_files after them: both are worked out again in full, so a stop in between is mended
    by the next refresh."""
    from pmm.lumps.assemble import assemble

    if timings is not None:  # web/common.Timings: the lumps apart from the people's files
        with timings("refresh-lumps"):
            lumps = assemble(conn, settings, store, timings=timings)
    else:
        lumps = assemble(conn, settings, store)
    outsiders = {f for f, (v, _) in mix_verdicts(conn).items() if v == "outsider"}
    pre_roots = [r.name for r in settings.roots if r.kind == "unsorted"]  # Pre files get a person from stage 3 only
    # Pre files: also not from a 1b build or main people (people_members of Pre folders may be left from an
    # older build that still read Pre)
    pre = {r[0] for r in conn.execute("SELECT id FROM files WHERE root IN ({})".format(",".join(
        "?" * len(pre_roots))), pre_roots)} if pre_roots else set()
    from pmm.lumps.places import unknown_place_ids

    pre |= unknown_place_ids(conn, settings)  # worked out like Pre (spec lumps 5.5)
    rows: dict[int, tuple[int | None, int | None, str]] = {}
    # a one-file person's file stays with it (its folder is left behind by the move; spec 1c-3 2.4)
    for fid, pid in conn.execute("SELECT file_id, person_id FROM person_files WHERE reason='single'").fetchall():
        rows[fid] = (resolve(conn, pid), None, "single")
    from_lumps, in_lumps, combos = _lump_rows(conn)
    for fid, row in from_lumps.items():
        rows.setdefault(fid, row)
    for pid in _fixed(conn):
        keys = [(r[0], r[1]) for r in conn.execute(
            "SELECT root, rel_dir FROM person_folders WHERE person_id IN (SELECT id FROM persons WHERE id=? OR"
            " merged_into=?)", (pid, pid))]
        joined = len(keys) > 1
        for key in keys:
            folder = _folder(conn, key)
            if folder is None or folder["est_kind"] not in ("single", "few"):
                continue
            inherit = folder["est_kind"] == "single" or joined
            for fid, has_face, in_major in conn.execute(
                    "SELECT file_id, has_face, in_majority FROM people_members WHERE folder_id=?", (folder["id"],)):
                if fid in outsiders or fid in in_lumps or fid in pre:
                    continue
                if in_major:
                    rows.setdefault(fid, (pid, None, "majority"))
                elif not has_face and inherit:
                    rows.setdefault(fid, (pid, None, "faceless"))
    for fid, (_, target) in file_verdicts(conn).items():
        pid = person_of_folder(conn, target)
        if pid is not None and fid not in in_lumps and fid not in pre and rows.get(fid, (None, None, ""))[2] != "single":
            rows[fid] = (resolve(conn, pid), None, "file")
    choices = {r[0]: [int(x) for x in r[1].split(",") if x] for r in conn.execute("SELECT file_id, persons FROM main_choices")}
    pending = 0
    waiting: list[tuple[int, str, str, str]] = []
    for m in main_people(conn, store, settings, skip=in_lumps | pre):
        fid = m["file_id"]
        if fid in rows or fid in outsiders:
            continue
        people = choices.get(fid)
        if people is None:
            if m["borderline"]:
                pending += 1
                waiting.append((fid, ",".join(str(p) for p in sorted(m["ratios"])),
                                json.dumps({str(k): round(v, 3) for k, v in m["ratios"].items()}),
                                ",".join(str(p) for p in m["people"])))
                continue
            people = m["people"]
        if len(people) == 1:
            rows[fid] = (people[0], None, "main")
        elif len(people) >= 2:
            rows[fid] = (None, _combo(conn, people), "combo")
            combos += 1
    conn.execute("DELETE FROM main_pending")
    conn.executemany("INSERT INTO main_pending(file_id, persons, ratios, suggested) VALUES (?,?,?,?)", waiting)
    conn.execute("DELETE FROM person_files")
    conn.executemany("INSERT INTO person_files(file_id, person_id, combo_id, reason) VALUES (?,?,?,?)",
                     [(f, p, c, r) for f, (p, c, r) in rows.items()])
    per: dict[int, int] = {}
    for p, _, _ in rows.values():
        if p is not None:
            per[p] = per.get(p, 0) + 1
    # a one-file person with a second file is an ordinary person again: it shows among the people without a
    # category, and its category move takes the genre file along
    conn.executemany("UPDATE persons SET single=0 WHERE id=?",
                     [(p,) for (p,) in conn.execute(
                         "SELECT id FROM persons WHERE single=1 AND merged_into IS NULL").fetchall()
                      if per.get(p, 0) >= 2])
    conn.commit()
    return {"files": len(rows), "combos": combos, "pending_main": pending, "lumps": lumps}


def files_of(conn: sqlite3.Connection, person_id: int) -> list[tuple[int, str]]:
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT file_id, reason FROM person_files WHERE person_id=? ORDER BY file_id", (person_id,))]


def single_people(conn: sqlite3.Connection) -> list[dict]:
    """Candidates (not fixed yet) with one file: they go to the genre "undecided" folder, not to a category."""
    return [c for c in candidates(conn) if c["files"] == 1]
