"""The home page's counts for the next step (spec 2026-11-23-next-step 5.3, 5.4): the menu's light read plus the
Pre counts the menu leaves out, counted with the same functions the Pre pages use. The Pre counts are slow (they
gather every Pre file), so they are remembered per database file under a signature of every table they depend on
(the sidebar's scene signature: nav_version, lumps_version, the pmm pre runs and the owner's Pre answers); a write
to any of them counts again. Reads the database only, never the NAS."""
from __future__ import annotations

import sqlite3
import threading
from dataclasses import replace

from pmm.db import db_key
from pmm.next_step import Counts

_lock = threading.Lock()
_remembered: dict[str, tuple[tuple, dict]] = {}  # database file -> (signature, Pre counts)


def _pre_counts(conn: sqlite3.Connection, settings, base: Counts) -> dict:
    from pmm.lumps.browse import _open_candidates
    from pmm.lumps.rest import unknown_rest
    from pmm.people.pre_faceless import folders_to_check
    from pmm.web import navcache
    from pmm.web.pre_queues import main_queue as _main_queue, match_queue as _queue

    run = conn.execute("SELECT MAX(id) FROM pre_runs").fetchone()[0]
    scene = navcache.scene_cached(conn)
    if scene is None:
        scene = len(navcache.scene_questions_counted(conn, settings))
    got = {"pre_groups": len(_open_candidates(conn)), "pre_faceless": len(folders_to_check(conn, settings)),
           "pre_main": len(_main_queue(conn, run)[0]) if run is not None else 0,
           "pre_scene": scene,
           "pre_match": len(_queue(conn, settings, run)[0]) if run is not None else 0}
    b_clear = base.people_open == 0 and base.dups_open == 0 and not any(got.values())
    got["rest_ready"] = len(unknown_rest(conn, settings)["heads"]) if b_clear else None
    return got


def full_counts(conn: sqlite3.Connection, settings, nav: dict | None = None) -> Counts:
    """Every count pmm.next_step decides from. `nav`: the sidebar's counts of this page (nav_counts_now), reused."""
    from pmm.menu.state import counts_of, read_conn, tag_model_present
    from pmm.web import navcache

    known = {} if nav is None else {"people": nav["people"], "lanes": nav["lanes"],
                                    "unmoved": nav["unmoved_detail"]["groups"]}
    base = counts_of(read_conn(conn, settings, **known), tag_model_present(settings))
    if not base.structure:  # the slow Pre counts only decide the new structure's 「残りの未定」 (spec 2026-11-27-current-flow)
        return base
    key = db_key(conn)
    # the faceless check's answers: a folder answered with nothing ticked (or its undo) writes only this table
    checks = tuple(conn.execute("SELECT COUNT(*), MAX(rowid), MAX(decided_at) FROM pre_folder_checks").fetchone())
    sig = navcache.scene_signature(conn) + checks + (base.people_open, base.dups_open)
    with _lock:
        hit = _remembered.get(key)
    if hit is not None and hit[0] == sig:
        return replace(base, **hit[1])
    got = _pre_counts(conn, settings, base)
    with _lock:
        _remembered[key] = (sig, got)
    return replace(base, **got)
