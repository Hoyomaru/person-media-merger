"""The lookup index for the by-person page (spec 2026-11-27-pre-by-person 4.4), remembered per database file until
what it is read from changes: pmm lookup's runs, the files (added, gone, relocated by pmm scan or a move, analysed),
the moves and undos (meta.nav_version, bumped by triggers on batches and move_ops), the people's folders. Reads the
database only."""
from __future__ import annotations

import sqlite3
import threading

from pmm.lookup.index import LookupIndex
from pmm.web.navcache import _key

_lock = threading.Lock()
_remembered: dict[str, tuple[tuple, object]] = {}  # database file -> (signature, index)


def lookup_signature(conn: sqlite3.Connection) -> tuple:
    files = conn.execute("SELECT COUNT(*), MAX(id), SUM(LENGTH(root) + LENGTH(rel_path)), MAX(analyzed_at),"
                         " SUM(analysis_state='done') FROM files WHERE present=1").fetchone()
    return (conn.execute("SELECT MAX(id) FROM lookup_runs").fetchone()[0],
            conn.execute("SELECT value FROM meta WHERE key='nav_version'").fetchone(),
            conn.execute("SELECT COUNT(*), MAX(id), SUM(state='done') FROM batches").fetchone()[:]) + tuple(files)


def get_index(conn: sqlite3.Connection, settings, loader=LookupIndex.load):
    key, sig = _key(conn), lookup_signature(conn)
    with _lock:
        hit = _remembered.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    index = loader(settings)
    with _lock:
        _remembered[key] = (sig, index)
    return index


def forget() -> None:
    with _lock:
        _remembered.clear()
