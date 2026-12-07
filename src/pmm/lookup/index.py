"""What the lookup window keeps in memory (spec 2026-11-23-pre-lookup 5.2): the Pre files, the people each file may be
(lookup_files) and the people's folders. Read once from the database, read-only; the window never reads the NAS."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from pmm.config import LookupSettings, Settings
from pmm.db import db_path
from pmm.people.decisions import Persons

FolderKey = tuple[str, str]
KIND_WORDS = {"multi": "複数人", "mixed": "寄せ集め"}  # the words of the people screens (routes_people.KIND_LABELS)


@dataclass(frozen=True)
class Person:
    name: str  # the last part of the person's folder
    folders: tuple[str, ...]  # absolute paths of the person's folders
    kind_word: str  # "" | "複数人" | "寄せ集め"
    dest: str = ""  # where the window's move puts files: the absolute path of the person's key folder (spec 5.5)


@dataclass
class LookupIndex:
    roots: dict[str, str]  # Pre root name -> its configured path
    files: dict[tuple[str, str], tuple[int, bool]]  # (Pre root, rel path lower-cased) -> (file id, analysed)
    rows: dict[int, list[tuple[FolderKey, float, int | None, int | None]]]  # file id -> (person, likeness,
    # Pre face, person-folder face), best first
    people: dict[FolderKey, Person]
    lookup: LookupSettings
    run_at: str | None = None
    due: str | None = None  # None, "none", "stale" (pmm.menu.state), "faces" (rows from before version 18)
    same: dict[int, tuple[FolderKey, ...]] = field(default_factory=dict)  # Pre file id -> the people with a file of
    # the same content in their folders (spec 2026-11-27-lookup-same-files)
    folders: list[tuple[str, str]] = field(default_factory=list)  # Pre folders holding files, in path order
    candidate_folders: set[tuple[str, str]] = field(default_factory=set)
    under: dict[tuple[str, str], list[int]] = field(default_factory=dict)  # folder -> files under it (subfolders too)
    analysed: dict[int, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        from pmm.lookup.view import judge  # the folder rule lives with the view

        direct: dict[tuple[str, str], list[int]] = {}
        for (root, rel), (fid, done) in self.files.items():
            self.analysed[fid] = done
            i = rel.rfind("\\")
            direct.setdefault((root, rel[:i] if i >= 0 else ""), []).append(fid)
            while i >= 0:
                self.under.setdefault((root, rel[:i]), []).append(fid)
                i = rel.rfind("\\", 0, i)
            self.under.setdefault((root, ""), []).append(fid)
        self.folders = sorted(direct)
        self.candidate_folders = {k for k, fids in direct.items() if judge(self, fids)[1]}

    @classmethod
    def load(cls, settings: Settings) -> LookupIndex:
        from pmm.menu.state import _lookup_due

        path = Path(db_path(settings)).resolve()
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            conn.execute("PRAGMA busy_timeout=2000")
            roots = {r.name: r.path for r in settings.roots if r.kind == "unsorted"}
            marks = ",".join("?" * len(roots))
            files = {(root, rel.replace("/", "\\").lower()): (fid, state == "done") for fid, root, rel, state in conn.execute(
                f"SELECT id, root, rel_path, analysis_state FROM files WHERE present=1 AND kind IN ('image','video')"
                f" AND root IN ({marks})", list(roots))} if roots else {}
            rows: dict[int, list[tuple[FolderKey, float, int | None, int | None]]] = {}
            for fid, proot, pdir, score, qf, rf in conn.execute(
                    "SELECT file_id, person_root, person_dir, score, q_face_id, ref_face_id FROM lookup_files"
                    " ORDER BY file_id, rank"):
                rows.setdefault(fid, []).append(((proot, pdir), float(score), qf, rf))
            persons = Persons.load(conn)
            same = same_files(conn, settings, persons) if roots else {}
            kinds = {(r, d): k for r, d, k in conn.execute("SELECT root, rel_dir, est_kind FROM people_folders")}
            root_path = {r.name: r.path.rstrip("\\/") for r in settings.roots}
            people: dict[FolderKey, Person] = {}
            for key in {r[0] for got in rows.values() for r in got} | {p for ps in same.values() for p in ps}:
                folders = persons.folders_of(key)
                word = next((KIND_WORDS[kinds[f]] for f in folders if kinds.get(f) in KIND_WORDS), "")
                people[key] = Person(key[1].replace("/", "\\").rsplit("\\", 1)[-1] or key[0],
                                     tuple(root_path.get(r, r) + ("\\" + d if d else "") for r, d in folders), word,
                                     root_path.get(key[0], key[0]) + ("\\" + key[1] if key[1] else ""))
            run = conn.execute("SELECT created_at FROM lookup_runs ORDER BY id DESC LIMIT 1").fetchone()
            last_analyzed = conn.execute("SELECT MAX(analyzed_at) FROM files").fetchone()[0]
            last_people = conn.execute("SELECT MAX(created_at) FROM people_runs").fetchone()[0]
            due = _lookup_due(conn, last_analyzed, last_people)
            if due is None and rows and not any(r[2] is not None for got in rows.values() for r in got):
                due = "faces"  # every row is from before version 18: no face pair to show yet
        finally:
            conn.close()
        return cls(roots=roots, files=files, rows=rows, people=people, lookup=settings.lookup,
                   run_at=run[0] if run else None, due=due, same=same)


def same_files(conn: sqlite3.Connection, settings: Settings, persons: Persons) -> dict[int, tuple[FolderKey, ...]]:
    """Pre file id -> the people (Persons.person_of keys) holding a present file of the same content in a 1b person
    folder of a person root: the same full hash, or the same fingerprint (a video's carries its size; an image's is
    its full hash). Read from the database only (spec 2026-11-27-lookup-same-files)."""
    from pmm.lookup.build import person_folder_of

    pre = [r.name for r in settings.roots if r.kind == "unsorted"]
    person = [r.name for r in settings.roots if r.kind == "person"]
    if not pre or not person:
        return {}
    pm, rm = ",".join("?" * len(pre)), ",".join("?" * len(person))
    of = person_folder_of(conn, settings)
    out: dict[int, set[FolderKey]] = {}
    for col in ("full_hash", "fp"):
        for fid, root, rel in conn.execute(
                f"SELECT p.id, g.root, g.rel_path FROM files p JOIN files g ON g.{col}=p.{col}"
                f" WHERE p.{col} IS NOT NULL AND p.present=1 AND p.kind IN ('image','video') AND p.root IN ({pm})"
                f" AND g.present=1 AND g.kind=p.kind AND g.root IN ({rm})", [*pre, *person]):
            key = of(root, rel)
            if key is not None:
                out.setdefault(fid, set()).add(persons.person_of(key))
    return {f: tuple(sorted(ps)) for f, ps in out.items()}
