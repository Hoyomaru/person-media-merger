"""Bringing person_files and the lumps up to where the files are now: after decisions, a new pmm people, or a
person_move batch that ran or was undone (stage 4)."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from collections.abc import Callable

from pmm.lumps.pre_fresh import is_busy
from pmm.people.source import FACE_DIM
from pmm.structure.members import refresh

log = logging.getLogger(__name__)


def refresh_now(conn: sqlite3.Connection, settings, timings=None) -> dict:
    """Work out each person's files again from the saved faces (read-only on the features)."""
    from pmm.analysis.store import FeatureStore

    feats = Path(settings.data_dir) / "features" / "face"
    if feats.exists():
        with FeatureStore(conn, feats, "face", FACE_DIM, read_only=True) as store:
            return refresh(conn, store, settings, timings)
    return refresh(conn, None, settings, timings)


def after_person_batch(conn: sqlite3.Connection, settings, batch_id: int) -> bool:
    """After a person_move batch ran or was undone, the lumps and person_files follow where the files are now
    (stage 4). False when the database was in use: the next refresh (any plan or preview makes one) mends it."""
    row = conn.execute("SELECT kind FROM batches WHERE id=?", (batch_id,)).fetchone()
    if row is None or row[0] != "person_move":
        return True
    try:
        refresh_now(conn, settings)
    except sqlite3.OperationalError as e:
        if not is_busy(e):
            raise
        return False
    except Exception:  # the move itself is done and recorded: say the lumps wait, never fail the move
        log.exception("lumps after batch %s", batch_id)
        return False
    return True


BUSY_WORDS = "ほかの移動が動いています。終わってからもう一度押してください"


def start_person_moves(st, job, move: Callable, precheck: Callable[[], object] = lambda: None):
    """Start a by-person move on `job`'s own thread; the page follows it by its progress poll. Refused while the job
    runs, without a usable snapshot, or with the error response precheck() returns. move(conn, index, snapshot,
    progress=, after=) runs inside the job on a connection of its own: a locked database is shown, never left
    running."""
    from dataclasses import asdict

    from pmm.move.claim import BatchBusy
    from pmm.move.snapshot import SnapshotRequired
    from pmm.web.common import err
    from pmm.web.lookup_cache import get_index

    if not job.claim():
        return err(409, "もう移しています")  # a second click gets this, not a second thread
    started = False
    try:
        status = st.snapshot_factory().check()
        if not status.ok:
            return err(409, status.message)
        refused = precheck()
        if refused is not None:
            return refused

        def work(state: dict) -> None:
            conn = st.conn_factory()
            try:
                move(conn, get_index(conn, st.settings), st.snapshot_factory(),
                     progress=lambda r: state.update(run=asdict(r)),
                     after=lambda bid: after_person_batch(conn, st.settings, bid))
            finally:
                conn.close()

        job.start(work, expected={SnapshotRequired: str, BatchBusy: lambda _e: BUSY_WORDS},
                  # the batches so far are in the history
                  unexpected=lambda e: f"止まりました: {e}。移動の履歴で確かめてください")
        started = True
        return {"started": True}
    finally:
        if not started:
            job.release()
