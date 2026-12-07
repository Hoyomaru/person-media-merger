"""Scene links (spec 2026-11-23-scene-links-design): a file's scene is the mean of its up to 8 frames' unit DINOv2
features, normalized again; two files' likeness is the dot product of those. `pmm pre` keeps every pair that has
a Pre file on one side and is at least [scene] ask alike (scene_pairs); the lumps read it from there."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

import numpy as np

from pmm.config import Settings
from pmm.db import rows_in
from pmm.dims import DINO_DIM
from pmm.lumps.assemble import _person_root_files, pre_files
from pmm.people.pre_faceless import frame_scenes

BLOCK = 512  # Pre rows against all rows at a time: 512 x n float32 (about 200 MB at 94,000 files, freed per block)
_CHUNK = 900  # ids per SQL read


def _cut3(x: float) -> float:
    """x with 3 decimals, never above x: the stored value is compared with [scene] auto / check later, and 0.9496
    rounded up to 0.950 crossed auto = 0.95 (the file got a destination without being asked). First to 6 decimals:
    a float32 0.9 reads 0.89999997 and must stay 0.9, not drop to 0.899 below the line it reached."""
    x = round(x, 6)
    v = round(x, 3)
    return round(v - 0.001, 3) if v > x else v


def file_scenes(conn: sqlite3.Connection, store, file_ids: list[int]) -> tuple[list[int], np.ndarray]:
    """(ids that have scene features, their unit mean vectors float32 [n, 384]); ids in the given order."""
    if store is None or not file_ids:
        return [], np.zeros((0, DINO_DIM), np.float32)
    ids: list[int] = []
    rows: list[np.ndarray] = []
    for i in range(0, len(file_ids), _CHUNK):
        got = frame_scenes(conn, store, file_ids[i:i + _CHUNK])
        for fid in file_ids[i:i + _CHUNK]:
            fr = got.get(fid)
            if fr is None:
                continue
            m = fr.astype(np.float64).mean(axis=0)
            n = float(np.linalg.norm(m))
            if n > 0:
                ids.append(fid)
                rows.append((m / n).astype(np.float32))
    if not rows:
        return [], np.zeros((0, DINO_DIM), np.float32)
    return ids, np.stack(rows)


def _decided_groups(conn: sqlite3.Connection) -> dict[int, set[int]]:
    out: dict[int, set[int]] = {}
    for fid, gid in conn.execute(
            "SELECT m.file_id, m.group_id FROM dup_members m JOIN dup_groups g ON g.id=m.group_id"
            " WHERE g.status='decided'"):
        out.setdefault(fid, set()).add(gid)
    return out


def build_scene_pairs(conn: sqlite3.Connection, settings: Settings, store, run_id: int) -> int:
    """Replace scene_pairs with this run's pairs; the count. Both files are present images or videos with scene
    features in a person root or a Pre root (not the unknown-person place), at least one in a Pre root, not two
    members of one decided duplicate group, at least [scene] ask alike. Does not commit."""
    conn.execute("DELETE FROM scene_pairs")
    if store is None:
        return 0
    pre = sorted(f for f, _ in pre_files(conn, settings, unknown_too=False))
    person = sorted(f for f, _ in _person_root_files(conn, settings))
    pre_ids, pre_vecs = file_scenes(conn, store, pre)
    if not pre_ids:
        return 0
    per_ids, per_vecs = file_scenes(conn, store, person)
    all_ids = np.array(pre_ids + per_ids, np.int64)
    all_vecs = np.concatenate([pre_vecs, per_vecs]) if per_ids else pre_vecs
    ask = settings.scene.ask
    decided = _decided_groups(conn)
    pairs: dict[tuple[int, int], float] = {}
    for start in range(0, len(pre_ids), BLOCK):
        block = pre_vecs[start:start + BLOCK]
        sims = block @ all_vecs.T
        ri, ci = np.nonzero(sims >= ask)
        for r, c in zip(ri.tolist(), ci.tolist(), strict=True):
            a, b = pre_ids[start + r], int(all_ids[c])
            if a == b:
                continue
            key = (a, b) if a < b else (b, a)
            if key in pairs:
                continue
            ga, gb = decided.get(a), decided.get(b)
            if ga and gb and ga & gb:
                continue
            pairs[key] = _cut3(float(sims[r, c]))
        del sims, ri, ci
    conn.executemany("INSERT INTO scene_pairs(run_id, file_a, file_b, sim) VALUES (?,?,?,?)",
                     [(run_id, a, b, s) for (a, b), s in sorted(pairs.items())])
    return len(pairs)


# --- the lumps: a lone undecided Pre file follows its sources (spec 5.2) ---

Dest = tuple[str, str | None, str | None, str | None]  # a lump row's (dest, person_root, person_dir, combo)


def _pairs_of(conn: sqlite3.Connection, targets: set[int]) -> dict[int, list[tuple[int, float]]]:
    """Target -> its (other file, sim), from both columns (by the primary key and idx_scene_pairs_b)."""
    out: dict[int, list[tuple[int, float]]] = {}
    ids = sorted(targets)
    for i in range(0, len(ids), _CHUNK):
        chunk = ids[i:i + _CHUNK]
        marks = ",".join("?" * len(chunk))
        for a, b, sim in conn.execute(f"SELECT file_a, file_b, sim FROM scene_pairs WHERE file_a IN ({marks})", chunk):
            out.setdefault(a, []).append((b, sim))
        for a, b, sim in conn.execute(f"SELECT file_a, file_b, sim FROM scene_pairs WHERE file_b IN ({marks})", chunk):
            out.setdefault(b, []).append((a, sim))
    return out


def scene_mates(conn: sqlite3.Connection, settings: Settings, file_ids: set[int]) -> set[int]:
    """The files paired with any of `file_ids` (either column) that are lone Pre lumps now: when a source's
    destination changes in a partial refresh, they are worked out in the same one."""
    ids = sorted(int(f) for f in file_ids)
    out: set[int] = set()
    for i in range(0, len(ids), 450):
        chunk = ids[i:i + 450]
        marks = ",".join("?" * len(chunk))
        for col, other in (("file_a", "file_b"), ("file_b", "file_a")):
            out |= {r[0] for r in conn.execute(f"SELECT {other} FROM scene_pairs WHERE {col} IN ({marks})", chunk)}
    out -= set(ids)
    return {r[0] for r in rows_in(conn, "SELECT f.file_id FROM lump_files f JOIN lumps l ON l.id=f.lump_id"
                                     " WHERE l.kind='file' AND f.file_id IN ({marks})", sorted(out))}


def _current(dest: Dest, persons) -> Dest:
    """A destination with its people followed to their current 1b people (a combo of one person is that person),
    so a 1b join never makes two sources look different."""
    kind, root, rel, combo = dest
    if kind == "person":
        key = persons.person_of((root, rel))
        return ("person", key[0], key[1], None)
    keys = sorted({persons.person_of((str(k[0]), str(k[1]))) for k in json.loads(combo)})
    if len(keys) == 1:
        return ("person", keys[0][0], keys[0][1], None)
    return ("combo", None, None, json.dumps([list(k) for k in keys], ensure_ascii=False))


def _of_rows(conn: sqlite3.Connection, sql: str, ids: list[int]) -> list[tuple]:
    return list(rows_in(conn, sql, ids))


def _rejections(conn: sqlite3.Connection, persons, targets: list[int]):
    """The owner's "different" answers about the targets, people followed as stage 3 does: target -> the people
    it is not (stage 3: no destination with that person, a combo with them included), target -> the
    destinations it may not get (main-person answers: those people exactly), and target -> the Pre people (as
    link_heads groups) of the anchors it is not (stage 2), with the function giving a file's group."""
    from pmm.people.pre_decisions import link_heads
    from pmm.people.pre_main import answer_keys
    from pmm.people.pre_people import key_resolver

    no_person: dict[int, set[tuple[str, str]]] = {}
    no_dest: dict[int, set[Dest]] = {}
    current = key_resolver(conn, persons)
    for fid, root, rel, pid in _of_rows(
            conn, "SELECT file_id, person_root, person_dir, person_id FROM pre_person_links"
                  " WHERE verdict='different' AND file_id IN ({marks})", targets):
        key = current((root, rel), pid)
        no_person.setdefault(fid, set()).add(key)
    keys = answer_keys(conn, persons)
    for fid, text in _of_rows(conn, "SELECT file_id, people FROM pre_main_links WHERE verdict='different'"
                                    " AND file_id IN ({marks})", targets):
        people = keys(text)
        if people:
            no_dest.setdefault(fid, set()).add(_current(
                ("combo", None, None, json.dumps([list(k) for k in people], ensure_ascii=False)), persons))
    no_anchor: dict[int, set[int]] = {}
    for fid, anchor in _of_rows(conn, "SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='different'"
                                      " AND file_id IN ({marks})", targets):
        no_anchor.setdefault(fid, set()).add(anchor)
    heads: dict[int, int] = {}
    if no_anchor:  # every Pre person of the answers' graph, anchors too
        linked = sorted({f for row in conn.execute(
            "SELECT file_id, anchor_file_id FROM pre_links WHERE verdict='same'") for f in row})
        present = {r[0] for r in _of_rows(conn, "SELECT id FROM files WHERE present=1 AND id IN ({marks})", linked)}
        heads = link_heads(conn, present, connectors=True)
    group = lambda f: heads.get(f, f)
    return no_person, no_dest, {t: {group(a) for a in anchors} for t, anchors in no_anchor.items()}, group


def _people(d: Dest) -> set[tuple[str, str]]:
    if d[0] == "person":
        return {(d[1], d[2])}
    return {(str(k[0]), str(k[1])) for k in json.loads(d[3])}


def scene_sources(conn: sqlite3.Connection, settings: Settings, persons, targets: set[int],
                  dest_of: Callable[[int], Dest | None]) -> dict[int, list[tuple[int, float, Dest]]]:
    """For each target, its scene pairs (other file, sim, other's destination with its people followed) that may
    give it a destination: the other has a person or combo destination that no scene gave it (`dest_of` gives
    None for no destination and for a scene's), and the owner did not say the target is not a person of it (stage
    3, a combo with that person too), not those people (main person), nor of the other's Pre person (stage 2),
    nor a person that Pre person goes to (stage 2 too: wherever it goes, the target does not)."""
    pairs = _pairs_of(conn, targets)
    if not pairs:
        return {}
    no_person, no_dest, no_group, group = _rejections(conn, persons, sorted(pairs))
    # a stage 2 "different" also rules out wherever that Pre person goes (spec 5.2), its people followed
    for t, heads in no_group.items():
        for h in heads:
            d = dest_of(h)
            if d is not None and d[0] in ("person", "combo"):
                no_person.setdefault(t, set()).update(_people(_current(d, persons)))
    ask = settings.scene.ask
    out: dict[int, list[tuple[int, float, Dest]]] = {}
    for t in sorted(pairs):
        got = []
        for other, sim in sorted(pairs[t]):
            if sim < ask:
                continue
            d = dest_of(other)
            if d is None or d[0] not in ("person", "combo"):
                continue
            d = _current(d, persons)
            if (d in no_dest.get(t, ()) or _people(d) & no_person.get(t, set())
                    or group(other) in no_group.get(t, ())):
                continue
            got.append((other, float(sim), d))
        out[t] = got
    return out


def scene_destinations(sources: dict[int, list[tuple[int, float, Dest]]], settings: Settings) -> dict[int, Dest]:
    """The auto rule: a target gets a destination when a source is at least [scene] auto alike and every source
    at least [scene] ask alike has that one destination."""
    auto, ask = settings.scene.auto, settings.scene.ask
    out: dict[int, Dest] = {}
    for t, got in sources.items():
        kept = [(sim, d) for _, sim, d in got if sim >= ask]
        dests = {d for _, d in kept}
        if len(dests) == 1 and any(sim >= auto for sim, _ in kept):
            out[t] = dests.pop()
    return out


# --- B: the files asked per destination (spec 5.3) ---

def scene_targets(conn: sqlite3.Connection, settings: Settings) -> set[int]:
    """The lone undecided Pre lumps a scene may give a destination, as last assembled: present files of the Pre
    roots, not marked combo or pending, with a scene pair; none the owner gave a destination since (a stage 3
    answer other than "different", a main-person "same": the lumps catch up after a busy refresh)."""
    from pmm.lumps.assemble import pre_roots_of

    roots = sorted(pre_roots_of(settings))
    if not roots:
        return set()
    return {r[0] for r in conn.execute(
        "SELECT l.file_id FROM lumps l JOIN files x ON x.id=l.file_id"
        f" WHERE l.kind='file' AND l.dest='undecided' AND x.present=1 AND l.root IN ({','.join('?' * len(roots))})"
        " AND NOT EXISTS (SELECT 1 FROM pre_file_marks m WHERE m.file_id=l.file_id AND m.mark IN ('combo','pending'))"
        " AND NOT EXISTS (SELECT 1 FROM pre_person_links a WHERE a.file_id=l.file_id AND a.verdict != 'different')"
        " AND NOT EXISTS (SELECT 1 FROM pre_main_links a WHERE a.file_id=l.file_id AND a.verdict='same')"
        " AND (EXISTS (SELECT 1 FROM scene_pairs p WHERE p.file_a=l.file_id)"
        " OR EXISTS (SELECT 1 FROM scene_pairs p WHERE p.file_b=l.file_id))", roots)}


def lump_dests(conn: sqlite3.Connection, file_ids: set[int]) -> dict[int, Dest]:
    """The destinations of these present files' lumps as last assembled, as a scene source sees them: none for a
    lump a scene gave its destination (one step only)."""
    out: dict[int, Dest] = {}
    for row in _of_rows(conn, "SELECT f.file_id, l.dest, l.person_root, l.person_dir, l.combo, l.why FROM lump_files f"
                              " JOIN lumps l ON l.id=f.lump_id JOIN files x ON x.id=f.file_id"
                              " WHERE x.present=1 AND f.file_id IN ({marks})", sorted(file_ids)):
        if row[5] != "scene":
            out[row[0]] = tuple(row[1:5])
    return out


def scene_questions(conn: sqlite3.Connection, settings: Settings) -> list[dict]:
    """What B asks (spec 5.3): one question per destination, {"dest": Dest, "files": [{"file_id", "sim",
    "best_file_id", "checked"}]}. The files are the targets with a source at least [scene] ask alike that the auto
    rule leaves alone, under each destination they have such a source of; `sim`/`best_file_id` are the most alike
    source of that destination; checked from [scene] check. Files the most alike first, destinations with the
    most files first. Read from the lumps as last assembled."""
    from pmm.people.decisions import Persons

    targets = scene_targets(conn, settings)
    if not targets:
        return []
    others = {o for got in _pairs_of(conn, targets).values() for o, _ in got}
    known = lump_dests(conn, others)

    def dest_of(fid: int) -> Dest | None:  # the paired files read up front, any other (a rejected Pre person's) here
        if fid not in known and fid not in others:
            known.update(lump_dests(conn, {fid}))
            others.add(fid)
        return known.get(fid)
    sources = scene_sources(conn, settings, Persons.load(conn), targets, dest_of)
    auto = scene_destinations(sources, settings)
    ask, check = settings.scene.ask, settings.scene.check
    by_dest: dict[Dest, dict[int, tuple[float, int]]] = {}
    for t, got in sources.items():
        if t in auto:
            continue
        for other, sim, d in got:
            if sim < ask:
                continue
            best = by_dest.setdefault(d, {}).get(t)
            if best is None or (sim, -other) > (best[0], -best[1]):
                by_dest[d][t] = (sim, other)
    out = []
    for d, files in by_dest.items():
        rows = sorted(files.items(), key=lambda kv: (-kv[1][0], kv[0]))
        out.append({"dest": d, "files": [{"file_id": t, "sim": sim, "best_file_id": other, "checked": sim >= check}
                                         for t, (sim, other) in rows]})
    out.sort(key=lambda q: (-len(q["files"]), json.dumps(q["dest"], ensure_ascii=False)))
    return out
