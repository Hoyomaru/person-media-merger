"""The cards the review pages show: a folder (or its person), a file, a bulk row's side, and the person on the
right of a Pre match. Shared by the people, Pre and scene pages (no routes here)."""
from __future__ import annotations

import sqlite3

from pmm.people.decisions import Persons
from pmm.people.pre_people import is_new_key

FACES_SHOWN = 8
SAMPLES_SHOWN = 6


def show_dir(rel_dir: str) -> str:
    return rel_dir.replace("\\", " / ") if rel_dir else "（最上位）"


def folder_row(conn: sqlite3.Connection, key) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM people_folders WHERE root=? AND rel_dir=?", key).fetchone()


def folder_card(conn: sqlite3.Connection, key, persons: Persons, spread: bool = False) -> dict:
    """The folder (or the person it belongs to): where, how many photos / videos / faceless, faces, samples."""
    folders = persons.folders_of(persons.person_of(key))
    card = {"key": key, "root": key[0], "dir": show_dir(key[1]), "folders": [], "photos": 0, "videos": 0,
            "faceless": 0, "faces": [], "samples": []}
    for f in folders:
        row = folder_row(conn, f)
        card["folders"].append({"root": f[0], "dir": show_dir(f[1]), "missing": row is None, "this": f == key})
        if row is None:
            continue
        for kind, n in conn.execute(
                "SELECT f.kind, COUNT(*) FROM people_members m JOIN files f ON f.id=m.file_id WHERE m.folder_id=?"
                " GROUP BY f.kind", (row["id"],)):
            card["photos" if kind == "image" else "videos"] += n
        card["faceless"] += row["n_faceless"] or 0
        card["faces"] += [r[0] for r in conn.execute(
            "SELECT face_id FROM people_reps WHERE folder_id=? ORDER BY face_id", (row["id"],))]
        if spread:  # the kind lane: half from the largest group, half from everyone else
            half = SAMPLES_SHOWN // 2
            card["samples"] += [r[0] for r in conn.execute(
                "SELECT file_id FROM people_members WHERE folder_id=? AND has_face=1 AND in_majority=1 ORDER BY file_id"
                " LIMIT ?", (row["id"], half))]
            card["samples"] += [r[0] for r in conn.execute(
                "SELECT file_id FROM people_members WHERE folder_id=? AND has_face=1 AND in_majority=0 ORDER BY file_id"
                " LIMIT ?", (row["id"], SAMPLES_SHOWN - half))]
        else:
            card["samples"] += [r[0] for r in conn.execute(
                "SELECT file_id FROM people_members WHERE folder_id=? ORDER BY in_majority DESC, has_face DESC, file_id"
                " LIMIT ?", (row["id"], SAMPLES_SHOWN))]
        card.setdefault("kind", row["est_kind"])
        if row["est_kind"] == "none":  # a one-file person's folder, left empty by the move: show its file
            single = [r[0] for r in conn.execute(
                "SELECT pf.file_id FROM person_files pf JOIN person_folders f ON f.person_id=pf.person_id"
                " WHERE f.root=? AND f.rel_dir=? AND pf.reason='single' ORDER BY pf.file_id", f)]
            for (kind,) in conn.execute(
                    f"SELECT kind FROM files WHERE id IN ({','.join('?' * len(single))})", single).fetchall():
                card["photos" if kind == "image" else "videos"] += 1
            card["samples"] += single
    card["faces"] = card["faces"][:FACES_SHOWN]
    card["samples"] = card["samples"][:SAMPLES_SHOWN]
    card["person"] = len(folders) > 1
    return card


def file_card(conn: sqlite3.Connection, file_id: int) -> dict:
    f = conn.execute("SELECT id, root, rel_path, kind FROM files WHERE id=?", (file_id,)).fetchone()
    rel = f["rel_path"].replace("/", "\\")
    folder, _, name = rel.rpartition("\\")
    faces = [r[0] for r in conn.execute("SELECT id FROM faces WHERE file_id=? ORDER BY det_score DESC LIMIT 4",
                                         (file_id,))]
    return {"id": f["id"], "root": f["root"], "dir": show_dir(folder), "name": name, "video": f["kind"] == "video",
            "faces": faces}


def bulk_side(conn: sqlite3.Connection, key, persons: Persons) -> dict:
    """A bulk row's folder: where it is, how many folders its person has, and up to 4 representative faces."""
    folders = persons.folders_of(persons.person_of(key))
    faces: list[int] = []
    for f in folders:
        row = folder_row(conn, f)
        if row is not None and len(faces) < 4:
            faces += [r[0] for r in conn.execute(
                "SELECT face_id FROM people_reps WHERE folder_id=? ORDER BY face_id LIMIT ?", (row["id"], 4 - len(faces)))]
    return {"root": key[0], "dir": show_dir(key[1]), "folders": len(folders), "faces": faces}


def person_card(conn: sqlite3.Connection, key: tuple[str, str], persons: Persons, heads: dict[int, int]) -> dict:
    """The person on the right: where (or a new person made from a Pre person), faces and sample files."""
    if is_new_key(key):
        made = int(key[1][4:])
        head = heads.get(made, made)
        files = sorted(f for f, h in heads.items() if h == head) or [made]
        faces = [r[0] for r in conn.execute(
            f"SELECT id FROM faces WHERE file_id IN ({','.join('?' * len(files[:200]))})"
            " ORDER BY det_score DESC LIMIT ?", (*files[:200], FACES_SHOWN))]
        return {"new": True, "root": "Pre", "dir": "Pre から作った新しい人物", "faces": faces,
                "samples": files[:SAMPLES_SHOWN], "files": len(files), "folders": []}
    card = folder_card(conn, persons.person_of(key), persons)
    card["new"] = False
    card["files"] = card["photos"] + card["videos"]
    return card


def card_name(card: dict) -> str:
    """A person's name in the question: its folder's last part."""
    if card.get("new"):
        return "Pre から作った新しい人物"
    return str(card["dir"]).replace("/", "\\").rstrip("\\").rsplit("\\", 1)[-1] or str(card["root"])
