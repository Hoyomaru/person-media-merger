"""Stage 4 (spec 2026-11-21-lumps-design ch. 6): what is left, and the owner's "send the rest to the unknown place".

unknown_rest: the undecided Pre lumps nobody asks about any more, which the owner can send to the unknown-person
place in one go (the owner's decision of 2026-11-23: what B still asks, and files of undecided duplicate groups,
stay). Person-root files are never in it (spec 2, 5.5).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3

from pmm.config import Settings
from pmm.lumps.assemble import pre_roots_of

REASONS = ("asked_group", "asked_match", "asked_main", "asked_faceless", "asked_scene", "open_dup", "planned")
WHYS = ("pre", "pre_open", "pre_faceless", "pre_combo", "pre_pending")


def _latest_run(conn: sqlite3.Connection) -> int | None:
    return conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]


def _asked_group(conn: sqlite3.Connection, run: int | None) -> set[int]:
    """Files of the open tiles of the latest run's stage 2 questions (as B asks them, pre-tiles 5.5: no "same"
    yet, no "different" to the question's anchor)."""
    if run is None:
        return set()
    return {r[0] for r in conn.execute(
        "SELECT f.file_id FROM pre_questions q JOIN pre_candidates c ON c.question_id=q.id"
        " JOIN pre_candidate_files f ON f.candidate_id=c.id WHERE q.run_id=?"
        " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.verdict='same')"
        " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.anchor_file_id=q.anchor_file_id"
        " AND l.verdict='different')"
        # a run made before the questions (v15): its candidates are still what B will ask once pmm pre runs again
        " UNION SELECT f.file_id FROM pre_candidates c JOIN pre_candidate_files f ON f.candidate_id=c.id"
        " WHERE c.run_id=? AND c.question_id IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.verdict='same')"
        " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.anchor_file_id=c.anchor_file_id"
        " AND l.verdict='different')", (run, run))}


def _asked_match(conn: sqlite3.Connection, run: int | None, heads: dict[int, int]) -> set[int]:
    """Members of the Pre people the matching page still asks: heads of the latest run's match candidates that
    are heads still and none of whose members has an answer yet."""
    if run is None:
        return set()
    asked = {r[0] for r in conn.execute("SELECT DISTINCT head_file_id FROM pre_match_candidates WHERE run_id=?", (run,))}
    answered = {heads.get(r[0], r[0]) for r in conn.execute(
        "SELECT DISTINCT file_id FROM pre_person_links WHERE verdict != 'different'")}
    live = {h for h in asked if heads.get(h) == h and h not in answered}
    return {f for f, h in heads.items() if h in live}


def _asked_main(conn: sqlite3.Connection, run: int | None) -> set[int]:
    """Files of the latest run's main-people candidates still open: no "same" answer, not said "different" to
    those people."""
    if run is None:
        return set()
    from pmm.people.pre_main import keys_of, people_text

    same, different = set(), set()
    for fid, people, verdict in conn.execute("SELECT file_id, people, verdict FROM pre_main_links"):
        if verdict == "same":
            same.add(fid)
        else:  # answers name the people with their numbers, candidates without (as B compares them)
            different.add((fid, people_text(keys_of(people))))
    return {fid for fid, people in conn.execute(
        "SELECT f.file_id, c.people FROM pre_main_candidate_files f JOIN pre_main_candidates c ON c.id=f.candidate_id"
        " WHERE c.run_id=?", (run,)) if fid not in same and (fid, people) not in different}


def _asked_faceless(conn: sqlite3.Connection, settings: Settings) -> set[int]:
    """The open faceless files of the folders the faceless check asks about."""
    from pmm.people.pre_faceless import World

    w = World(conn, settings)
    out: set[int] = set()
    for key in {w.folder_of[f] for f in w.head}:
        q = w.ask(key)
        if q is not None:
            out |= set(q["open"])
    return out


def _asked_scene(conn: sqlite3.Connection, settings: Settings) -> set[int]:
    """The files the scene check asks about (under any destination)."""
    from pmm.lumps.scene import scene_questions

    return {f["file_id"] for q in scene_questions(conn, settings) for f in q["files"]}


def _open_dup(conn: sqlite3.Connection) -> set[int]:
    return {r[0] for r in conn.execute(
        "SELECT m.file_id FROM dup_members m JOIN dup_groups g ON g.id=m.group_id WHERE g.status='open'")}


def _lumps(conn: sqlite3.Connection, settings: Settings, dest: str) -> dict[int, dict]:
    """Lumps of the Pre roots (not the unknown-person place) with this destination: id -> {kind, file_id, why,
    files}."""
    roots = sorted(pre_roots_of(settings))
    if not roots:
        return {}
    out: dict[int, dict] = {}
    for lid, kind, head, why, fid in conn.execute(
            "SELECT l.id, l.kind, l.file_id, l.why, f.file_id FROM lumps l JOIN lump_files f ON f.lump_id=l.id"
            f" WHERE l.dest=? AND l.root IN ({','.join('?' * len(roots))}) ORDER BY l.id, f.file_id", (dest, *roots)):
        out.setdefault(lid, {"kind": kind, "file_id": head, "why": why, "files": []})["files"].append(fid)
    return out


def token_of(heads: list[int], files: list[int] = ()) -> str:
    """The fingerprint of what would be answered: the heads and every file of their lumps."""
    text = ",".join(str(h) for h in sorted(heads)) + "|" + ",".join(str(f) for f in sorted(files))
    return hashlib.sha1(text.encode()).hexdigest()


def _reasons(conn: sqlite3.Connection, settings: Settings, asked: bool = True) -> dict[str, set[int]]:
    """Files still asked in B, per kind of question (empty sets when not `asked`: B only asks about Pre), and
    files of undecided duplicate groups and of planned batches."""
    from pmm.lumps.pre_fresh import current_heads

    if not asked:
        return {**{k: set() for k in REASONS}, "open_dup": _open_dup(conn), "planned": _planned_ids(conn)}
    run = _latest_run(conn)
    heads = current_heads(conn, settings)
    return {"asked_group": _asked_group(conn, run), "asked_match": _asked_match(conn, run, heads),
            "asked_main": _asked_main(conn, run), "asked_faceless": _asked_faceless(conn, settings),
            "asked_scene": _asked_scene(conn, settings),
            "open_dup": _open_dup(conn), "planned": _planned_ids(conn)}


def unknown_rest(conn: sqlite3.Connection, settings: Settings) -> dict:
    """The undecided Pre lumps the owner can send to the unknown-person place now. A lump is left out whole when
    any of its files is still asked in B (a stage 2 candidate, the matching of its Pre person, the main-people
    check, the faceless check of its folder, the scene check) or is in an undecided duplicate group. Returns
    {"files": every file of the lumps in it, "heads": the file each answer is written for (a Pre person's head,
    a lone file itself), "counts": files per lump why and "total", "left_out": files per reason (each left-out lump counted once,
    under its first reason), "token": the heads' fingerprint}."""
    reasons = _reasons(conn, settings)
    files: list[int] = []
    chosen: list[int] = []
    counts = dict.fromkeys(WHYS, 0)
    left_out = dict.fromkeys(REASONS, 0)
    for lump in _lumps(conn, settings, "undecided").values():
        hit = next((r for r in REASONS if any(f in reasons[r] for f in lump["files"])), None)
        if hit is not None:
            left_out[hit] += len(lump["files"])
            continue
        files += lump["files"]
        chosen.append(lump["file_id"])
        counts[lump["why"]] = counts.get(lump["why"], 0) + len(lump["files"])
    counts["total"] = len(files)
    chosen.sort()
    return {"files": sorted(files), "heads": chosen, "counts": counts, "left_out": left_out,
            "token": token_of(chosen, files)}


def send_rest(conn: sqlite3.Connection, settings: Settings, heads: list[int], now: str) -> dict:
    """Write an "unknown" answer (keyed REST_KEY: it yields to any answer of the owner's own, see
    pre_people.destinations) for each head in one transaction, except for a head whose Pre person (or the file
    itself) has an answer already (the lumps may not show it yet): the owner's answer stands. Returns {"rows",
    "replaced"} for undo_match and the heads "skipped"."""
    from pmm.lumps.pre_fresh import current_heads
    from pmm.people.pre_people import REST_KEY, _get, _put

    rows, replaced, skipped = [], [], []
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        answered = {r[0] for r in conn.execute("SELECT DISTINCT file_id FROM pre_person_links WHERE verdict != 'different'")}
        members = current_heads(conn, settings)  # Pre people as link_heads makes them (members only)
        held = {members.get(f, f) for f in answered}
        taken = answered | {f for f, h in members.items() if h in held}
        for h in heads:
            if h in taken:
                skipped.append(int(h))
                continue
            fp = conn.execute("SELECT fp FROM files WHERE id=?", (h,)).fetchone()
            row = {"file_id": int(h), "file_fp": fp[0] if fp else None, "verdict": "unknown",
                   "person_root": REST_KEY[0], "person_dir": REST_KEY[1], "person_id": None, "decided_at": now}
            old = _get(conn, int(h), REST_KEY)
            _put(conn, row)
            rows.append(row)
            if old is not None:
                replaced.append(old)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"rows": rows, "replaced": replaced, "skipped": skipped}


LEFT = ("undecided_asked", "undecided_dup", "undecided", "unknown_waiting", "person_unnumbered",
        "person_no_category", "person_waiting", "planned", "retreating", "not_media")


def _planned_ids(conn: sqlite3.Connection) -> set[int]:
    """Files with an op still to run in a planned (or stopped) batch."""
    return {r[0] for r in conn.execute(
        "SELECT o.file_id FROM move_ops o JOIN batches b ON b.id=o.batch_id"
        " WHERE b.state IN ('planned','running') AND o.state IN ('planned','running','ambiguous')")}


def _left(conn: sqlite3.Connection, settings: Settings, roots: set[str], pre: bool = True) -> dict:
    """Present files of these roots (the unknown-person place left out) counted by why they are still there."""
    from pmm.lumps.places import in_unknown_place, unknown_place
    from pmm.people.source import retreated_ids
    from pmm.structure.members import _fixed_by_key

    out = dict.fromkeys(LEFT, 0)
    if not roots:
        out["media"] = 0
        return out
    place = unknown_place(settings)
    marks = ",".join("?" * len(roots))
    media: list[int] = []
    for fid, root, rel, kind in conn.execute(
            f"SELECT id, root, rel_path, kind FROM files WHERE present=1 AND root IN ({marks})", sorted(roots)):
        if place is not None and in_unknown_place(settings, root, rel, place):
            continue
        if kind in ("image", "video"):
            media.append(fid)
        elif kind != "sidecar":  # a sidecar goes with its media file
            out["not_media"] += 1
    lumps: dict[int, tuple] = {}
    for fid, lid, dest, proot, pdir, combo in conn.execute(
            "SELECT f.file_id, l.id, l.dest, l.person_root, l.person_dir, l.combo FROM lump_files f"
            f" JOIN lumps l ON l.id=f.lump_id JOIN files x ON x.id=f.file_id WHERE x.root IN ({marks})", sorted(roots)):
        lumps[fid] = (lid, dest, proot, pdir, combo)
    planned, gone = _planned_ids(conn), retreated_ids(conn)
    fixed = _fixed_by_key(conn)
    category = dict(conn.execute("SELECT id, category_id FROM persons"))
    reasons = _reasons(conn, settings, asked=pre)
    asked = set().union(*(reasons[k] for k in REASONS if k not in ("open_dup", "planned")))
    members: dict[int, list[int]] = {}
    for fid, (lid, *_rest) in lumps.items():
        members.setdefault(lid, []).append(fid)

    def undecided(lid: int) -> str:
        files = members[lid]
        if any(f in asked for f in files):
            return "undecided_asked"
        return "undecided_dup" if any(f in reasons["open_dup"] for f in files) else "undecided"

    seen: dict[int, str] = {}
    for fid in media:
        if fid in planned:
            out["planned"] += 1
            continue
        lump = lumps.get(fid)
        if lump is None:
            out["retreating" if fid in gone else "undecided"] += 1
            continue
        lid, dest, proot, pdir, combo = lump
        if dest == "undecided":
            if lid not in seen:
                seen[lid] = undecided(lid)
            out[seen[lid]] += 1
        elif dest == "unknown":
            out["unknown_waiting"] += 1
        else:
            keys = [(proot, pdir)] if dest == "person" else [tuple(k) for k in json.loads(combo or "[]")]
            pids = [fixed.get(k) for k in keys]
            if not keys or any(p is None for p in pids):
                out["person_unnumbered"] += 1
            elif any(category.get(p) is None for p in pids):
                out["person_no_category"] += 1
            else:
                out["person_waiting"] += 1
    out["media"] = len(media)
    return out


def pre_left(conn: sqlite3.Connection, settings: Settings) -> dict:
    """What is still in the Pre roots, by why (spec 1.2 condition 2): `media` is every image and video left
    (non-media files are counted apart and never moved); Pre is done when it is 0."""
    return _left(conn, settings, pre_roots_of(settings))


def person_root_left(conn: sqlite3.Connection, settings: Settings) -> dict:
    """The same for the person roots, the new structure left out (spec 1.2 condition 1). `undecided` there means
    files the owner still has to decide in A: the tool never sends a person-root file to the unknown place."""
    from pmm.move.relocate import _target_root

    target = _target_root(settings)
    return _left(conn, settings, {r.name for r in settings.roots if r.kind == "person" and r.name != target},
                 pre=False)
