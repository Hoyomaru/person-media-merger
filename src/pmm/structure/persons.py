"""Fixed people of the new structure: a number that never changes, a memo, a category, and the folders they own.

A 1b person (folders joined by "same") becomes a fixed person the first time it is put in a category. From then
on person_folders holds its folders; 1b treats them as one (pmm.people.decisions.Persons reads this table).
"""
from __future__ import annotations

import sqlite3

from pmm.people.decisions import Persons
from pmm.people.source import FolderKey
from pmm.structure.names import memo_default, name_problem, person_folder_name
from pmm.structure.tree import TreeError

CANDIDATE_KINDS = ("single", "few")


def resolve(conn: sqlite3.Connection, person_id: int) -> int:
    """Follow merged_into to the person that is still there."""
    seen = set()
    while person_id not in seen:
        seen.add(person_id)
        row = conn.execute("SELECT merged_into FROM persons WHERE id=?", (person_id,)).fetchone()
        if row is None or row[0] is None:
            return person_id
        person_id = row[0]
    return person_id


def person_of_folder(conn: sqlite3.Connection, key: FolderKey) -> int | None:
    row = conn.execute("SELECT person_id FROM person_folders WHERE root=? AND rel_dir=?", key).fetchone()
    return resolve(conn, row[0]) if row else None


def _folder_rows(conn: sqlite3.Connection) -> dict[FolderKey, dict]:
    return {(r["root"], r["rel_dir"]): dict(r) for r in conn.execute("SELECT * FROM people_folders")}


def candidates(conn: sqlite3.Connection) -> list[dict]:
    """People not fixed yet: each 1b person and each lone one-person / few-face folder, from the latest build."""
    folders = _folder_rows(conn)
    persons = Persons.load(conn)
    with_reps = {(r[0], r[1]) for r in conn.execute(
        "SELECT DISTINCT f.root, f.rel_dir FROM people_reps r JOIN people_folders f ON f.id=r.folder_id")}
    # every person-root folder lump is a person of its own until joined, faceless ones too (spec lumps 5.2)
    with_reps |= {(r[0], r[1]) for r in conn.execute("SELECT DISTINCT root, rel_dir FROM lumps WHERE kind='folder' AND dest='person'")}
    groups: dict[FolderKey, list[FolderKey]] = {}
    for key, row in folders.items():
        if row["est_kind"] in CANDIDATE_KINDS or key in with_reps:  # person-root folders that look mixed too
            groups.setdefault(persons.person_of(key), []).append(key)
    out = []
    for pkey, keys in sorted(groups.items()):
        if any(person_of_folder(conn, k) is not None for k in persons.folders_of(pkey)):
            continue
        keys.sort()
        ids = [folders[k]["id"] for k in keys]
        marks = ",".join("?" * len(ids))
        faces = [r[0] for r in conn.execute(
            f"SELECT face_id FROM people_reps WHERE folder_id IN ({marks}) ORDER BY face_id LIMIT 3", ids)]
        out.append({
            "key": pkey, "folders": keys, "files": sum(folders[k]["n_files"] or 0 for k in keys), "faces": faces,
            "memo": memo_default([(k[1].rsplit("\\", 1)[-1], folders[k]["n_files"] or 0) for k in keys]),
        })
    return out + _new_pre_people(conn)


def new_person_files(conn: sqlite3.Connection, key: FolderKey) -> int:
    """How many files the lumps send to a new person from Pre (its key, pmm.people.pre_people.new_key)."""
    return conn.execute("SELECT COUNT(*) FROM lumps l JOIN lump_files f ON f.lump_id=l.id"
                        " WHERE l.dest='person' AND l.person_root=? AND l.person_dir=?", key).fetchone()[0]


def new_person_label(key: FolderKey) -> str:
    return f"Pre の新しい人物 #{key[1][len('pre:'):]}"


def _new_pre_people(conn: sqlite3.Connection) -> list[dict]:
    """A candidate for each new person from Pre that the lumps send files to (stage 3's "new" answers) and that
    has no number yet. Its one folder is its key; `where` is the Pre folder of the file it was made from."""
    from pmm.people.pre_people import is_new_key

    out = []
    for pdir, n in conn.execute(
            "SELECT l.person_dir, COUNT(f.file_id) FROM lumps l JOIN lump_files f ON f.lump_id=l.id"
            " WHERE l.dest='person' AND l.person_root='' GROUP BY l.person_dir ORDER BY l.person_dir"):
        key = ("", pdir)
        if not is_new_key(key) or person_of_folder(conn, key) is not None:
            continue
        head = int(pdir[len("pre:"):])
        faces = [r[0] for r in conn.execute(
            "SELECT id FROM faces WHERE file_id=? ORDER BY det_score DESC, id LIMIT 3", (head,))]
        row = conn.execute("SELECT root, rel_path FROM files WHERE id=?", (head,)).fetchone()
        out.append({"key": key, "folders": [key], "files": n, "faces": faces, "memo": new_person_label(key),
                    "where": [_where_of(row)] if row else []})
    return out


def _where_of(row) -> str:
    rel = row[1].replace("/", "\\")
    folder = rel.rsplit("\\", 1)[0] if "\\" in rel else ""
    return f"{row[0]} / {folder.replace(chr(92), ' / ') if folder else '（最上位）'}"


def _new_person_memo(conn: sqlite3.Connection, key: FolderKey) -> str:
    """A new person from Pre starts with the name of the Pre folder of the file it was made from (memo_default's
    rules: not only digits or signs), else no memo."""
    row = conn.execute("SELECT rel_path FROM files WHERE id=?", (int(key[1][len("pre:"):]),)).fetchone()
    if row is None:
        return ""
    rel = row[0].replace("/", "\\")
    return memo_default([(rel.rsplit("\\", 1)[0].rsplit("\\", 1)[-1], 1)]) if "\\" in rel else ""


def _next(conn: sqlite3.Connection, name: str) -> int:
    conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES (?, 0)", (name,))
    conn.execute("UPDATE counters SET value=value+1 WHERE name=?", (name,))
    return conn.execute("SELECT value FROM counters WHERE name=?", (name,)).fetchone()[0]


def _add_folders(conn: sqlite3.Connection, person_id: int, keys) -> None:
    conn.executemany("INSERT OR IGNORE INTO person_folders(person_id, root, rel_dir) VALUES (?,?,?)",
                     [(person_id, k[0], k[1]) for k in keys])


def fix(conn: sqlite3.Connection, key: FolderKey, now: str, single: bool = False, commit: bool = True) -> int:
    """Make the 1b person of `key` a fixed person (next P number, all its folders, the default memo). An already
    fixed person is returned as it is, with any folders 1b has joined to it since."""
    persons = Persons.load(conn)
    keys = persons.folders_of(persons.person_of(key))
    for k in keys:
        pid = person_of_folder(conn, k)
        if pid is not None:
            _add_folders(conn, pid, keys)
            if commit:
                conn.commit()
            return pid
    folders = _folder_rows(conn)
    from pmm.people.pre_people import is_new_key

    if is_new_key(key):  # a new person from Pre (stage 3): its one key, its Pre folder's name
        keys, memo = [key], _new_person_memo(conn, key)
    else:
        memo = memo_default([(k[1].rsplit("\\", 1)[-1], (folders.get(k) or {}).get("n_files") or 0) for k in keys])
    try:
        person_folder_name(1, memo)
    except ValueError:
        memo = ""
    pid = conn.execute("INSERT INTO persons(number, memo, single, created_at) VALUES (?,?,?,?)",
                       (_next(conn, "P"), memo, int(single), now)).lastrowid
    _add_folders(conn, pid, keys)
    if commit:
        conn.commit()
    return pid


def assign(conn: sqlite3.Connection, person_ids: list[int], category_id: int | None, now: str) -> None:
    conn.executemany("UPDATE persons SET category_id=? WHERE id=?", [(category_id, resolve(conn, p)) for p in person_ids])
    conn.commit()


def assign_keys(conn: sqlite3.Connection, keys: list[FolderKey], category_id: int, now: str) -> list[int]:
    """Fix (in the given order, so numbers follow it) and put in the category."""
    ids = [fix(conn, k, now, commit=False) for k in keys]
    conn.executemany("UPDATE persons SET category_id=? WHERE id=?", [(category_id, p) for p in ids])
    conn.commit()
    return ids


def set_memo(conn: sqlite3.Connection, person_id: int, memo: str) -> None:
    number = conn.execute("SELECT number FROM persons WHERE id=?", (person_id,)).fetchone()[0]
    if memo:
        why = name_problem(memo)
        if why:
            raise TreeError(why)
    try:
        person_folder_name(number, memo)
    except ValueError:
        raise TreeError("メモが長すぎます（番号と合わせて 255 バイトまで、日本語で約80文字）") from None
    conn.execute("UPDATE persons SET memo=? WHERE id=?", (memo, person_id))
    conn.commit()


def merge(conn: sqlite3.Connection, a: int, b: int, commit: bool = True) -> int:
    """Join two fixed people; the smaller number stays. Returns the id that stays."""
    a, b = resolve(conn, a), resolve(conn, b)
    if a == b:
        return a
    na = conn.execute("SELECT number, category_id FROM persons WHERE id=?", (a,)).fetchone()
    nb = conn.execute("SELECT number, category_id FROM persons WHERE id=?", (b,)).fetchone()
    keep, gone = (a, b) if na[0] < nb[0] else (b, a)
    kept_cat = (na if keep == a else nb)[1]
    gone_cat = (nb if keep == a else na)[1]
    conn.execute("UPDATE person_folders SET person_id=? WHERE person_id=?", (keep, gone))
    conn.execute("UPDATE persons SET merged_into=? WHERE id=?", (keep, gone))
    if kept_cat is None and gone_cat is not None:
        conn.execute("UPDATE persons SET category_id=? WHERE id=?", (gone_cat, keep))
    if commit:
        conn.commit()
    return keep


def on_same(conn: sqlite3.Connection, a: FolderKey, b: FolderKey) -> None:
    """Called inside a 1b "same" decision (before it commits): two fixed people merge; a fixed person takes in
    the other side's folders."""
    pa, pb = person_of_folder(conn, a), person_of_folder(conn, b)
    if pa is not None and pb is not None:
        merge(conn, pa, pb, commit=False)
    elif pa is not None or pb is not None:
        pid = pa if pa is not None else pb
        other = b if pa is not None else a
        persons = Persons.load(conn)
        _add_folders(conn, pid, persons.folders_of(persons.person_of(other)))


def splits_fixed(conn: sqlite3.Connection, a: FolderKey, b: FolderKey) -> bool:
    pa, pb = person_of_folder(conn, a), person_of_folder(conn, b)
    return pa is not None and pa == pb
