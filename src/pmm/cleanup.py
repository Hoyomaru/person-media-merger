"""Cleaning up the folders moves emptied (spec 2026-11-23-empty-folders-design).

Candidates come from the moves that ran: the folder each moved file left and the folder a moved folder left, with
every folder above it up to (not including) its root folder, in the person and Pre roots only (never the new
structure's root, the unknown-person place or a retreat folder). Only those folders are opened on disk. A folder is
offered when nothing is left in it, or nothing but files named in [cleanup] junk_names (asked apart).
"""
from __future__ import annotations

import ntpath
import os
import sqlite3
from dataclasses import dataclass

from pmm.config import Settings
from pmm.fs.naming import name_key


@dataclass(frozen=True)
class Folder:
    root: str
    rel: str  # relative to the root folder, "\\" between parts
    path: str  # absolute, as found on disk
    junk: tuple[str, ...]  # the junk files left (sub\\name for a subfolder's); empty: nothing left at all


def _key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path.replace("/", "\\")))


def _roots(settings: Settings) -> list[tuple[str, str, str]]:
    """(normalized path, path, name) of the roots in scope, longest first."""
    target = _key(settings.people.target_dir) if settings.people.target_dir else None
    out = [(_key(r.path), ntpath.normpath(r.path.replace("/", "\\")), r.name) for r in settings.roots
           if r.kind in ("person", "unsorted") and _key(r.path) != target]
    return sorted(out, key=lambda t: -len(t[0]))


class _Scope:
    def __init__(self, settings: Settings):
        from pmm.lumps.places import in_unknown_place, unknown_place

        self.settings = settings
        self.roots = _roots(settings)
        self.excluded = {name_key(n) for n in settings.scan.exclude_dirnames}
        self.junk = {name_key(n) for n in settings.cleanup.junk_names}
        self._unknown = unknown_place(settings)
        self._in_unknown = in_unknown_place

    def place(self, folder: str) -> tuple[str, str, str] | None:
        """(root name, rel, root path) of a folder inside a root in scope (not the root folder itself), or None
        when it is outside, in the unknown-person place or in a folder the scan leaves out (the retreats)."""
        key = _key(folder)
        for rkey, rpath, name in self.roots:
            if key.startswith(rkey + "\\"):
                rel = ntpath.normpath(folder.replace("/", "\\"))[len(rpath) + 1:]
                if any(name_key(p) in self.excluded for p in rel.split("\\")):
                    return None
                if self._in_unknown(self.settings, name, rel, self._unknown):
                    return None
                return name, rel, rpath
        return None


def _candidates(conn: sqlite3.Connection, scope: _Scope) -> dict[str, tuple[str, str, str]]:
    """Normalized path -> (root name, rel, absolute path) of every candidate folder."""
    left = [ntpath.dirname(ntpath.normpath(r[0].replace("/", "\\"))) for r in conn.execute(
        "SELECT src FROM move_ops WHERE state='done' AND src IS NOT NULL ORDER BY id")]
    left += [ntpath.dirname(ntpath.normpath(r[0].replace("/", "\\"))) for r in conn.execute(
        "SELECT src FROM dir_ops WHERE state='done' ORDER BY id")]
    out: dict[str, tuple[str, str, str]] = {}
    for folder in dict.fromkeys(left):  # each folder once (thousands of files left the same one), first seen first
        hit = scope.place(folder)
        if hit is None:
            continue
        name, rel, rpath = hit
        parts = rel.split("\\")
        for n in range(len(parts), 0, -1):
            sub = "\\".join(parts[:n])
            out.setdefault(_key(ntpath.join(rpath, sub)), (name, sub, ntpath.join(rpath, sub)))
    return out


def _all_folders(scope: _Scope) -> dict[str, tuple[str, str, str]]:
    """「全部を調べる」: every folder inside the roots in scope, also those no move emptied (each opened once; links,
    the retreat folders and the unknown-person place are not gone into). Same shape as _candidates."""
    out: dict[str, tuple[str, str, str]] = {}
    for _, rpath, _name in scope.roots:
        stack = [rpath]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as it:
                    entries = list(it)
            except OSError:
                continue  # not readable: neither offered nor gone into
            for e in entries:
                try:
                    if _linked(e) or not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                hit = scope.place(e.path)
                if hit is None:
                    continue
                out[_key(e.path)] = (hit[0], hit[1], e.path)
                stack.append(e.path)
    return out


def _left_in(path: str, scope: _Scope, cache: dict[str, tuple[str, ...] | None]) -> tuple[str, ...] | None:
    """The junk files left under a folder (sub\\name below it), or None when anything else is left or it cannot
    be read. Subfolders are looked into too: empty ones and junk-only ones do not keep it."""
    key = _key(path)
    if key in cache:
        return cache[key]
    junk: list[str] = []
    result: tuple[str, ...] | None
    try:
        with os.scandir(path) as it:
            entries = list(it)
        for e in entries:
            if _linked(e):
                raise _Kept
            if e.is_dir(follow_symlinks=False):
                if name_key(e.name) in scope.excluded:
                    raise _Kept
                below = _left_in(e.path, scope, cache)
                if below is None:
                    raise _Kept
                junk += [f"{e.name}\\{j}" for j in below]
            elif name_key(e.name) in scope.junk and e.is_file(follow_symlinks=False):
                junk.append(e.name)
            else:
                raise _Kept
        result = tuple(sorted(junk))
    except (_Kept, OSError):
        result = None
    cache[key] = result
    return result


def _linked(e: os.DirEntry) -> bool:
    """A link or a junction: never looked into nor removed (its target may be anywhere), so it keeps its folder."""
    return e.is_symlink() or e.is_junction()


class _Kept(Exception):
    """Something in the folder keeps it."""


def _within(key: str, under: list[str] | None) -> bool:
    if under is None:
        return True
    return any(key == u or key.startswith(u + "\\") for u in (_key(x) for x in under))


def emptied_folders(conn: sqlite3.Connection, settings: Settings,
                    under: list[str] | None = None, everything: bool = False) -> dict[str, list[Folder]]:
    """{"empty": folders with nothing left, "junk": folders with only junk files left}, each by (root, rel).
    `under`: only these folders and the folders inside them are candidates (the lookup window's move).
    `everything` (「全部を調べる」): every folder of the roots in scope, not only those moves left; then only the
    highest folder of an empty branch is offered (removing it removes the ones inside, and there may be thousands)."""
    scope = _Scope(settings)
    cache: dict[str, tuple[str, ...] | None] = {}
    out: dict[str, list[Folder]] = {"empty": [], "junk": []}
    found = {k: v for k, v in (_all_folders(scope) if everything else _candidates(conn, scope)).items()
             if _within(k, under)}
    offered: set[str] = set()
    for key, (name, rel, path) in sorted(found.items(), key=lambda kv: -kv[0].count("\\")):
        left = _left_in(path, scope, cache)
        if left is None:
            continue
        offered.add(key)
        out["junk" if left else "empty"].append(Folder(name, rel, path, left))
    if everything:
        for group in out:
            out[group] = [f for f in out[group] if ntpath.dirname(_key(f.path)) not in offered]
    for group in out.values():
        group.sort(key=lambda f: (f.root, _key(f.rel)))
    return out


class CleanupBusy(RuntimeError):
    """A move is running: nothing is removed."""


def _remove(path: str, scope: _Scope, junk_ok: bool, done: list[tuple[str, list[str]]], files: list[str]) -> None:
    """Remove a folder bottom-up: junk files by name (when junk_ok), then each folder with os.rmdir. Anything
    else found stops it (_Kept) and what is left stays. `done` gets (folder, junk names removed in it)."""
    with os.scandir(path) as it:
        entries = list(it)
    removed: list[str] = []
    for e in entries:
        if _linked(e):
            raise _Kept
        if e.is_dir(follow_symlinks=False):
            if name_key(e.name) in scope.excluded:
                raise _Kept
            _remove(e.path, scope, junk_ok, done, files)
        elif junk_ok and name_key(e.name) in scope.junk and e.is_file(follow_symlinks=False):
            os.remove(e.path)
            files.append(e.path)
            removed.append(e.name)
        else:
            raise _Kept
    os.rmdir(path)  # fails unless empty
    done.append((path, removed))


def clean(conn: sqlite3.Connection, settings: Settings, picks: list[tuple[str, bool]], now: str,
          under: list[str] | None = None, everything: bool = False) -> dict:
    """Remove the picked folders (path, junk_ok) that are offered now, each checked again on disk right before,
    deepest first. Returns {"removed": folders removed (those inside a picked one too), "files": junk files
    removed, "skipped": [{"path", "reason"}]}; reasons: not_candidate (not offered now), junk_not_allowed,
    changed (something else is in it now), error:<errno>. Every removed folder is recorded in cleaned_dirs.
    `under`, `everything`: as for emptied_folders (the picks must be offered the same way)."""
    import json

    from pmm.move.claim import batch_is_busy

    # a move being run right now (a batch stopped midway is not: its files are still where they were)
    if any(batch_is_busy(conn, settings, r[0]) for r in conn.execute("SELECT id FROM batches WHERE runner IS NOT NULL")):
        raise CleanupBusy("a move is running")
    scope = _Scope(settings)
    offered = {_key(f.path): f for group in emptied_folders(conn, settings, under, everything).values() for f in group}
    out: dict = {"removed": [], "files": [], "skipped": []}
    todo: list[tuple[Folder, bool]] = []
    for path, junk_ok in picks:
        f = offered.get(_key(path))
        if f is None:
            out["skipped"].append({"path": path, "reason": "not_candidate"})
        elif f.junk and not junk_ok:
            out["skipped"].append({"path": path, "reason": "junk_not_allowed"})
        else:
            todo.append((f, bool(junk_ok)))
    for f, junk_ok in sorted(todo, key=lambda t: -_key(t[0].path).count("\\")):  # deepest first
        done: list[tuple[str, list[str]]] = []
        try:
            _remove(f.path, scope, junk_ok, done, out["files"])
        except _Kept:
            out["skipped"].append({"path": f.path, "reason": "changed"})
        except OSError as e:
            out["skipped"].append({"path": f.path, "reason": "changed" if e.errno in (39, 41, 145) else
                                   f"error:{e.errno}"})
        finally:  # each picked folder's removals are recorded before the next is touched: a run cut short (the
            if done:  # power, the process) still knows every folder it removed, so an undo can make it again
                conn.executemany("INSERT INTO cleaned_dirs(run, root, path, removed_files) VALUES (?,?,?,?)",
                                 [(now, f.root, folder, json.dumps(names, ensure_ascii=False)) for folder, names in done])
                conn.commit()
                out["removed"] += [folder for folder, _ in done]
    return out


def recreate_cleaned(conn: sqlite3.Connection, folder: str, now: str | None = None) -> bool:
    """An undo puts a file back into a folder the cleanup removed: make the missing levels of `folder` again (top
    down) when every one of them is recorded as removed by the cleanup and not restored yet, and mark them restored.
    False, making nothing, when a missing level is not recorded (the owner removed it: the undo skips the file)."""
    from datetime import datetime

    missing: list[str] = []
    p = ntpath.normpath(folder.replace("/", "\\"))
    while not os.path.isdir(p):
        missing.append(p)
        parent = ntpath.dirname(p)
        if parent == p:
            return False
        p = parent
    if not missing:
        return True
    recorded: dict[str, int] = {}
    for rid, path in conn.execute("SELECT id, path FROM cleaned_dirs WHERE restored_at IS NULL ORDER BY id"):
        recorded[_key(path)] = rid
    if any(_key(m) not in recorded for m in missing):
        return False
    for m in reversed(missing):
        os.mkdir(m)
    stamp = now or datetime.now().isoformat(timespec="seconds")
    conn.executemany("UPDATE cleaned_dirs SET restored_at=? WHERE id=?",
                     [(stamp, recorded[_key(m)]) for m in missing])
    conn.commit()
    return True
