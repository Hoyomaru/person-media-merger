"""What the explorer (screen A) reads: the people of the person roots, a person's files page by page, and the
lumps left without a person. Only the open place is read (spec 2026-11-21-lumps 7.3)."""
from __future__ import annotations

import sqlite3

from pmm.people.source import FolderKey
from pmm.structure.names import memo_default

PAGE = 200


def key_text(key: FolderKey) -> str:
    return f"{key[0]}|{key[1]}"


def key_of(text: str) -> FolderKey:
    root, _, rel = text.partition("|")
    return root, rel


def people_tree(conn: sqlite3.Connection) -> list[dict]:
    """One row per person a lump goes to: numbered people by number, then the others by name."""
    from pmm.people.pre_people import is_new_key
    from pmm.structure.members import _fixed_by_key

    rows: dict[FolderKey, dict] = {}
    folders: dict[FolderKey, list[tuple[str, str, int]]] = {}
    reps: dict[FolderKey, list[int]] = {}  # a new person from Pre: its lumps' representative files
    for proot, pdir, kind, root, rel, mixed, head, n in conn.execute(
            "SELECT l.person_root, l.person_dir, l.kind, l.root, l.rel_dir, l.maybe_mixed, l.file_id,"
            " COUNT(f.file_id) FROM lumps l JOIN lump_files f ON f.lump_id=l.id WHERE l.dest='person' GROUP BY l.id"):
        key = (proot, pdir)
        row = rows.setdefault(key, {"key": key_text(key), "files": 0, "folders": 0, "maybe_mixed": 0})
        row["files"] += n
        if is_new_key(key) and head is not None:
            reps.setdefault(key, []).append(head)
        if kind == "folder":
            row["folders"] += 1
            row["maybe_mixed"] += int(bool(mixed))
            folders.setdefault(key, []).append((root, rel, n))
    fixed = _fixed_by_key(conn)
    people = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, number, memo FROM persons")}
    face_of: dict[FolderKey, int] = {}
    for root, rel, face in conn.execute(
            "SELECT f.root, f.rel_dir, MIN(r.face_id) FROM people_reps r JOIN people_folders f ON f.id=r.folder_id"
            " GROUP BY f.id"):
        face_of[(root, rel)] = face
    out = []
    for key, row in rows.items():
        if is_new_key(key):
            new = int(key[1].split(":", 1)[1])
            face = None
            for fid in [new, *sorted(reps.get(key, []))]:  # the answering file's face, else a lump's head's
                face = conn.execute("SELECT MIN(id) FROM faces WHERE file_id=?", (fid,)).fetchone()[0]
                if face is not None:
                    break
            row.update(number=None, name=f"Pre の新しい人物 #{new}", face=face)
            out.append(row)
            continue
        mine = folders.get(key, [])
        default = memo_default([(rel.rsplit("\\", 1)[-1], n) for _, rel, n in mine]) or key[1].rsplit("\\", 1)[-1]
        pid = fixed.get(key)
        number, memo = people.get(pid, (None, "")) if pid is not None else (None, "")
        row.update(number=number, name=memo or default,
                   face=next((face_of[(r, d)] for r, d, _ in sorted(mine) if (r, d) in face_of), None))
        out.append(row)
    out.sort(key=lambda r: (r["number"] is None, r["number"] or 0, r["name"], r["key"]))
    return out


_ITEMS = ("SELECT f.id, l.root, l.rel_dir, f.rel_path, f.kind, l.id, l.kind, l.why, l.maybe_mixed, l.file_id, l.dest"
          " FROM lumps l JOIN lump_files lf ON lf.lump_id=l.id JOIN files f ON f.id=lf.file_id")


def _page(conn: sqlite3.Connection, where: str, args: tuple, offset: int, limit: int) -> dict:
    total = conn.execute(f"SELECT COUNT(*) FROM lumps l JOIN lump_files lf ON lf.lump_id=l.id WHERE {where}",
                         args).fetchone()[0]
    items = [{"file_id": r[0], "root": r[1], "rel_dir": r[2], "name": r[3].replace("/", "\\").rsplit("\\", 1)[-1],
              "kind": r[4], "lump_id": r[5], "lump_kind": r[6], "why": r[7], "maybe_mixed": bool(r[8]), "head": r[9],
              "dest": r[10]}
             for r in conn.execute(f"{_ITEMS} WHERE {where} ORDER BY l.root, l.rel_dir, f.rel_path, f.id"
                                   " LIMIT ? OFFSET ?", (*args, max(1, min(limit, 1000)), max(0, offset)))]
    return {"total": total, "offset": max(0, offset), "items": items}


def person_files(conn: sqlite3.Connection, key: FolderKey, offset: int = 0, limit: int = PAGE) -> dict:
    """The files that go to this person, by their original folder, then name."""
    return _page(conn, "l.dest='person' AND l.person_root=? AND l.person_dir=?", key, offset, limit)


def lump_files_page(conn: sqlite3.Connection, lump_id: int, offset: int = 0, limit: int = PAGE) -> dict:
    return _page(conn, "l.id=?", (lump_id,), offset, limit)


def _lumps(conn: sqlite3.Connection, dest: str) -> list[dict]:
    # Pre lumps (why 'pre...') are not listed here: the Pre branch of the tree is stage 3 (spec 7.1)
    return [{"lump_id": r[0], "root": r[1], "rel_dir": r[2], "why": r[3], "files": r[4],
             "place": f"{dest}|{r[1]}|{r[2]}"} for r in conn.execute(
        "SELECT l.id, l.root, l.rel_dir, l.why, COUNT(f.file_id) FROM lumps l JOIN lump_files f ON f.lump_id=l.id"
        " WHERE l.dest=? AND l.why NOT LIKE 'pre%' GROUP BY l.id ORDER BY l.root, l.rel_dir, l.id", (dest,))]


def undecided(conn: sqlite3.Connection) -> list[dict]:
    """Person-root lumps without a destination yet (taken out of their folder, main person not settled)."""
    return _lumps(conn, "undecided")


def unknown(conn: sqlite3.Connection) -> list[dict]:
    """Lumps the owner sent to the unknown-person place."""
    return _lumps(conn, "unknown")


# --- the Pre branch of the tree (stage 3, spec 7.1): counts, then only the open place ---

PRE_OPEN = ("pre_open", "pre_faceless", "pre_combo", "pre_pending")  # a lone Pre file without a destination
PRE_WHYS = ("pre", "pre_person", "pre_main", "dup", "scene", *PRE_OPEN)  # every lump of a Pre file
_PRE_IN = ",".join(f"'{w}'" for w in PRE_WHYS)
SEP = "\\"

# the latest run's stage 2 questions with files still open, one row each (routes_pre._QUEUE with the count of open
# files): (question id, its anchor, open files)
_CANDIDATES = (
    "SELECT q.id, q.anchor_file_id, COUNT(f.file_id) FROM pre_questions q JOIN pre_candidates c ON c.question_id=q.id"
    " JOIN pre_candidate_files f ON f.candidate_id=c.id"
    " WHERE q.run_id=? AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.verdict='same')"
    " AND NOT EXISTS (SELECT 1 FROM pre_links l WHERE l.file_id=f.file_id AND l.anchor_file_id=q.anchor_file_id"
    " AND l.verdict='different') GROUP BY q.id ORDER BY q.n_files DESC, q.id")


def _open_candidates(conn: sqlite3.Connection) -> list[tuple[int, int, int]]:
    run = conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]
    return conn.execute(_CANDIDATES, (run,)).fetchall() if run is not None else []


def pre_tree(conn: sqlite3.Connection) -> dict:
    """The counts of the Pre branch: Pre people waiting for a person (lumps and files), the open stage 2
    candidates, the lone Pre files without a destination by why, and the Pre files sent to the unknown place."""
    # one pass over the lumps; a lone Pre file's lump ('file') holds that file only, so only the Pre people's
    # lumps are counted through their files
    opened = dict.fromkeys(PRE_OPEN, 0)
    waiting, waiting_files, unknown_files = 0, 0, 0
    for kind, dest, why, n, files in conn.execute(
            "SELECT kind, dest, why, COUNT(*), SUM(CASE WHEN kind='pre' THEN (SELECT COUNT(*) FROM lump_files f"
            f" WHERE f.lump_id=lumps.id) ELSE 1 END) FROM lumps WHERE why IN ({_PRE_IN})"
            " AND dest IN ('undecided', 'unknown') GROUP BY kind, dest, why"):
        if dest == "unknown":
            unknown_files += files
        elif kind == "pre":
            waiting, waiting_files = waiting + n, waiting_files + files
        elif why in opened:
            opened[why] += n
    return {"waiting": {"lumps": waiting, "files": waiting_files}, "candidates": len(_open_candidates(conn)),
            "open": opened, "unknown": unknown_files}


def _folder(rel_path: str) -> str:
    rel = rel_path.replace("/", SEP)
    i = rel.rfind(SEP)
    return rel[:i] if i >= 0 else ""


def _tile(r, **more) -> dict:
    """A grid tile from (file id, root, folder, rel_path, kind), with what the caller adds."""
    return {"file_id": r[0], "root": r[1], "rel_dir": r[2], "name": r[3].replace("/", SEP).rsplit(SEP, 1)[-1],
            "kind": r[4], **more}


def _limits(offset: int, limit: int) -> tuple[int, int]:
    return max(1, min(limit, 1000)), max(0, offset)


def pre_waiting(conn: sqlite3.Connection, offset: int = 0, limit: int = PAGE) -> dict:
    """The Pre people waiting for a person, the largest first: each as its head file, with its number of files."""
    total = conn.execute("SELECT COUNT(*) FROM lumps WHERE kind='pre' AND dest='undecided'").fetchone()[0]
    items = [_tile(r, lump_id=r[5], lump_kind="pre", why="pre", maybe_mixed=False, head=r[0], dest="undecided",
                   files=r[6])
             for r in conn.execute(
        "SELECT l.file_id, l.root, l.rel_dir, x.rel_path, x.kind, l.id, COUNT(f.file_id) FROM lumps l"
        " JOIN lump_files f ON f.lump_id=l.id JOIN files x ON x.id=l.file_id"
        " WHERE l.kind='pre' AND l.dest='undecided' GROUP BY l.id ORDER BY COUNT(f.file_id) DESC, l.file_id"
        " LIMIT ? OFFSET ?", _limits(offset, limit))]
    return {"total": total, "offset": max(0, offset), "items": items}


def pre_candidates(conn: sqlite3.Connection, offset: int = 0, limit: int = PAGE) -> dict:
    """The open stage 2 questions in the order /pre asks them: each as its anchor file, with its open files
    (`candidate` is the question id, the item /pre opens)."""
    rows = _open_candidates(conn)
    n, start = _limits(offset, limit)
    page = rows[start:start + n]
    files = {r[0]: r for r in conn.execute(
        f"SELECT id, root, rel_path, kind FROM files WHERE id IN ({','.join('?' * len(page))})",
        [p[1] for p in page])} if page else {}
    items = [_tile((anchor, files[anchor][1], _folder(files[anchor][2]), files[anchor][2], files[anchor][3]),
                   candidate=cid, files=k, lump_kind="candidate", why="candidate", maybe_mixed=False)
             for cid, anchor, k in page if anchor in files]
    return {"total": len(rows), "offset": start, "items": items}


def pre_open_files(conn: sqlite3.Connection, why: str, offset: int = 0, limit: int = PAGE) -> dict:
    """The lone Pre files without a destination of this why (PRE_OPEN); "unknown": the Pre files the owner sent
    to the unknown place."""
    if why == "unknown":
        return _page(conn, f"l.dest='unknown' AND l.why IN ({_PRE_IN})", (), offset, limit)
    if why not in PRE_OPEN:
        raise ValueError(f"not an open Pre why: {why!r}")
    return _page(conn, "l.dest='undecided' AND l.why=?", (why,), offset, limit)


def _pre_dirs(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    """(root, folder with a trailing separator or "", files) of the folders that hold Pre files (the files' own
    folders, not their lumps')."""
    return conn.execute(
        "SELECT x.root, rtrim(replace(x.rel_path, '/', '\\'), replace(replace(x.rel_path, '/', ''), '\\', '')) d,"
        f" COUNT(*) FROM lumps l JOIN lump_files f ON f.lump_id=l.id JOIN files x ON x.id=f.file_id"
        f" WHERE l.why IN ({_PRE_IN}) GROUP BY x.root, d").fetchall()


def pre_folders(conn: sqlite3.Connection, prefix: str, root: str | None = None,
                dirs: list[tuple[str, str, int]] | None = None) -> list[dict]:
    """The Pre folders right under `prefix` ("" for the top; one level only), with the number of Pre files in
    each (its subfolders too) and whether it has subfolders. `root`: of this Pre root only. Files right in the
    top of a root are one more row at the top, rel_dir "". `dirs`: _pre_dirs, when the caller has it already."""
    prefix = prefix.replace("/", SEP).strip(SEP)
    out: dict[tuple[str, str], dict] = {}
    for r, raw, n in (dirs if dirs is not None else _pre_dirs(conn)):
        if root is not None and r != root:
            continue
        d = raw.rstrip(SEP)
        if prefix:
            if not d.startswith(prefix + SEP):
                continue
            rest = d[len(prefix) + 1:]
        elif not d:
            row = out.setdefault((r, ""), {"root": r, "rel_dir": "", "name": "", "files": 0, "children": False})
            row["files"] += n
            continue
        else:
            rest = d
        head, _, deeper = rest.partition(SEP)
        rel = f"{prefix}{SEP}{head}" if prefix else head
        row = out.setdefault((r, rel), {"root": r, "rel_dir": rel, "name": head, "files": 0, "children": False})
        row["files"] += n
        row["children"] |= bool(deeper)
    return sorted(out.values(), key=lambda f: (f["rel_dir"] != "", f["rel_dir"], f["root"]))


def dest_names(conn: sqlite3.Connection, keys: set[FolderKey]) -> dict[FolderKey, str]:
    """How the tree names these people (1b person keys, or a new person's key from Pre)."""
    from pmm.people.pre_people import is_new_key
    from pmm.structure.members import _fixed_by_key

    out: dict[FolderKey, str] = {}
    fixed = None
    for key in keys:
        if is_new_key(key):
            out[key] = f"Pre の新しい人物 #{key[1].split(':', 1)[1]}"
            continue
        if fixed is None:
            fixed = _fixed_by_key(conn)
        pid = fixed.get(key)
        row = conn.execute("SELECT number, memo FROM persons WHERE id=?", (pid,)).fetchone() if pid else None
        name = (row[1] if row and row[1] else "") or key[1].rsplit(SEP, 1)[-1]
        out[key] = f"P{row[0]:05d} {name}" if row and row[0] else name
    return out


def pre_folder_files(conn: sqlite3.Connection, root: str, rel_dir: str, offset: int = 0, limit: int = PAGE) -> dict:
    """The Pre files right in this folder (the _page shape, with the file's own folder), each with where its lump
    goes: dest, and dest_name (the person's name, 未定, 人物不明 or 複数の人物)."""
    rel_dir = rel_dir.replace("/", SEP).strip(SEP)
    # the files right in it, by the (root, rel_path) index; a path may be written with either separator
    if rel_dir:
        alt = rel_dir.replace(SEP, "/")
        span = "((x.rel_path >= ? AND x.rel_path < ?) OR (x.rel_path >= ? AND x.rel_path < ?))"
        bounds = (rel_dir + SEP, rel_dir + chr(ord(SEP) + 1), alt + "/", alt + chr(ord("/") + 1))
    else:
        span, bounds = "1", ()
    where = (f"x.root=? AND {span} AND instr(substr(x.rel_path, ?), '{SEP}')=0"
             f" AND instr(substr(x.rel_path, ?), '/')=0 AND l.why IN ({_PRE_IN})")
    start = len(rel_dir) + 2 if rel_dir else 1
    args = (root, *bounds, start, start)
    base = "FROM files x JOIN lump_files f ON f.file_id=x.id JOIN lumps l ON l.id=f.lump_id"
    total = conn.execute(f"SELECT COUNT(*) {base} WHERE {where}", args).fetchone()[0]
    rows = conn.execute(
        f"SELECT x.id, x.root, x.rel_path, x.kind, l.id, l.kind, l.why, l.file_id, l.dest, l.person_root,"
        f" l.person_dir {base} WHERE {where} ORDER BY replace(x.rel_path, '/', '{SEP}'), x.id LIMIT ? OFFSET ?",
        (*args, *_limits(offset, limit))).fetchall()
    names = dest_names(conn, {(r[9], r[10]) for r in rows if r[8] == "person"})
    label = {"undecided": "未定", "unknown": "人物不明", "combo": "複数の人物"}
    items = [_tile((r[0], r[1], rel_dir, r[2], r[3]), lump_id=r[4], lump_kind=r[5], why=r[6], maybe_mixed=False,
                   head=r[7], dest=r[8],
                   dest_name=names.get((r[9], r[10]), "") if r[8] == "person" else label.get(r[8], r[8]))
             for r in rows]
    return {"total": total, "offset": max(0, offset), "items": items}
