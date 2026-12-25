"""The videos analysed before their frames were turned upright (media.frames.upright): faces lying on their side are
often missed, and their vectors say little. Each such video is analysed again, once.

Which they are is not in the database, so the first frame of every video analysed before is looked at, once: the first
whole `analyze` does it. `meta.turned_videos` keeps how far it came (JSON: `before`, when it began: what is analysed
later is right; `at`, the last file id looked at), and then 'done'.
"""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from pmm_worker.cancel import CancelWatch
from pmm_worker.config import Settings
from pmm_worker.protocol import Emitter

KEY = "turned_videos"
DONE = "done"
BATCH = 64  # looked at between two writes


def _state(conn: sqlite3.Connection) -> dict | None:
    """None: every video was looked at."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (KEY,)).fetchone()
    if row is None:
        return {"before": datetime.now().isoformat(timespec="microseconds"), "at": 0}
    return None if row[0] == DONE else json.loads(row[0])


def _rest(conn: sqlite3.Connection, state: dict) -> list[tuple[int, str, str]]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT id, root, rel_path FROM files WHERE kind = 'video' AND present = 1 AND analysis_state = 'done'"
            " AND id > ? AND (analyzed_at IS NULL OR analyzed_at < ?) ORDER BY id",
            (state["at"], state["before"]),
        )
    ]


def to_look_at(conn: sqlite3.Connection) -> bool:
    """Whether some video analysed before was not looked at. When there is none (a new database), that is written down."""
    state = _state(conn)
    if state is None:
        return False
    if _rest(conn, state):
        return True
    _write(conn, DONE, [])
    return False


def _write(conn: sqlite3.Connection, value: str, turned: list[int]) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(
            "UPDATE files SET analysis_state = 'pending' WHERE id = ? AND analysis_state = 'done'", [(i,) for i in turned]
        )
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (KEY, value))
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def put_back(conn: sqlite3.Connection, settings: Settings, emit: Emitter, cancel: CancelWatch) -> int:
    """The turned videos analysed before wait for the analysis again. Returns how many. A video that cannot be read now
    is left as it is."""
    from pmm_worker.media.frames import is_turned  # PyAV

    state = _state(conn)
    if state is None:
        return 0
    roots = {r.name: r.path for r in settings.roots}
    rest = _rest(conn, state)
    emit.phase("turned", "縦向きに撮った動画を探す（最初の 1 回だけ）", len(rest))

    def look(video: tuple[int, str, str]) -> bool:
        base = roots.get(video[1])
        try:
            return base is not None and is_turned(os.path.join(base, video[2]))
        except Exception:  # noqa: BLE001 - PyAV raises many kinds; the video was analysed, so its result stays
            return False

    found = 0
    with ThreadPoolExecutor(max(1, settings.analysis.io_threads)) as pool:
        for a in range(0, len(rest), BATCH):
            cancel.check()  # what was written so far stays
            batch = rest[a : a + BATCH]
            turned = [v[0] for v, t in zip(batch, pool.map(look, batch), strict=True) if t]
            state["at"] = batch[-1][0]
            _write(conn, json.dumps(state), turned)
            found += len(turned)
            done = a + len(batch)
            emit.progress("turned", done, len(rest), counts={"found": found}, force=done == len(rest))
    _write(conn, DONE, [])
    return found
