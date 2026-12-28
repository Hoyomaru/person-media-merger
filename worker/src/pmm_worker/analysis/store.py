"""Append-only fp16 feature shards. Rows become valid only when feature_shards.committed_rows says so.

Single writer (exclusive lock file in root_dir); any number of read_only instances. The store never commits the caller's transaction: the caller commits (or rolls back and
calls discard()). Bytes past committed_rows are garbage by definition and are truncated on open/discard.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path
from collections.abc import Iterator

import numpy as np

from pmm_worker.dims import KIND_DIMS

_SUFFIX = ".f16"
KINDS = tuple(KIND_DIMS)  # as in feature_shards' CHECK
_LOCK_TRIES, _LOCK_WAIT_S = 10, 0.05  # a writer waits up to about half a second for a brief lock
_LOCK_NAME = ".writer.lock"
BLOCK_ROWS = 8192  # vectors read, or scaled, at a time

if sys.platform == "win32":
    import msvcrt

    def _try_lock(f) -> bool:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(f) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(f) -> bool:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(f) -> None:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class FeatureStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        root_dir: Path,
        kind: str,
        dim: int,
        shard_rows: int = 262144,
        read_only: bool = False,
    ):
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if not isinstance(dim, int) or dim <= 0:
            raise ValueError("dim must be a positive int")
        if not isinstance(shard_rows, int) or shard_rows <= 0:
            raise ValueError("shard_rows must be a positive int")
        self._root = Path(root_dir)
        if self._root.name != kind:
            raise ValueError(f"root_dir name must equal kind ({kind!r}), got {self._root.name!r}")
        self._conn = conn
        self._read_only = read_only
        self._lock = None
        self._kind = kind
        self._dim = dim
        self._shard_rows = shard_rows
        self._row_bytes = dim * 2
        self._written: dict[int, int] = {}
        self._committed: dict[int, int] = {}
        if read_only:
            self._refresh()
            return
        self._root.mkdir(parents=True, exist_ok=True)
        lock = open(self._root / _LOCK_NAME, "a+b")
        # the search screen (stage 1c-3) takes the lock for an instant to see whether a writer runs: wait that out
        for _ in range(_LOCK_TRIES - 1):
            if _try_lock(lock):
                break
            time.sleep(_LOCK_WAIT_S)
        else:
            if not _try_lock(lock):
                lock.close()
                raise RuntimeError("feature store is in use by another writer")
        self._lock = lock
        try:
            self._resync()
        except BaseException:
            self.close()
            raise

    @property
    def kind(self) -> str:
        return self._kind

    def close(self) -> None:
        """Release the writer lock (no-op for read-only stores)."""
        if self._lock is not None:
            try:
                _unlock(self._lock)
            finally:
                self._lock.close()
                self._lock = None

    def __enter__(self) -> FeatureStore:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _require_writer(self) -> None:
        if self._read_only or self._lock is None:
            raise RuntimeError("feature store is read-only or closed")

    def _db_rows(self) -> dict[int, int]:
        rows = self._conn.execute(
            "SELECT id, dim, committed_rows FROM feature_shards WHERE kind=? ORDER BY id", (self._kind,)
        ).fetchall()
        out: dict[int, int] = {}
        for r in rows:
            if r[1] != self._dim:
                raise ValueError(f"shard {r[0]} has dim {r[1]}, store opened with dim {self._dim}")
            out[int(r[0])] = int(r[2] or 0)
        return out

    def _refresh(self) -> None:
        """Read-only view: committed rows as of now, straight from the DB; never touches files."""
        self._committed = self._db_rows()

    def _file(self, shard_id: int) -> Path:
        return self._root / f"{shard_id:05d}{_SUFFIX}"

    def _resync(self) -> None:
        """Make files match the DB's committed rows; reset the in-memory counters."""
        known = self._db_rows()
        for sid, crows in known.items():
            self._truncate(self._file(sid), crows * self._row_bytes)
        for p in self._root.glob(f"*{_SUFFIX}"):  # orphans: a rolled-back/crashed shard creation
            try:
                sid = int(p.stem)
            except ValueError:
                continue
            if sid not in known:
                self._truncate(p, 0)
        self._written = dict(known)
        self._committed = dict(known)

    @staticmethod
    def _truncate(path: Path, size: int) -> None:
        if not path.exists():
            if size:
                raise RuntimeError(f"feature shard file missing: {path}")
            path.touch()
            return
        if path.stat().st_size < size:
            raise RuntimeError(f"feature shard file shorter than committed rows: {path}")
        with open(path, "r+b") as f:
            f.truncate(size)
            f.flush()
            os.fsync(f.fileno())

    def discard(self) -> None:
        """Drop everything not committed in the DB (call after rolling back the caller's transaction)."""
        self._require_writer()
        self._resync()

    def _new_shard(self) -> int:
        cur = self._conn.execute(
            "INSERT INTO feature_shards(kind, path, dim, committed_rows) VALUES (?, '', ?, 0)",
            (self._kind, self._dim),
        )
        sid = int(cur.lastrowid)
        self._conn.execute("UPDATE feature_shards SET path=? WHERE id=?", (self._file(sid).name, sid))
        with open(self._file(sid), "wb") as f:  # always start empty, never reuse stale bytes
            f.flush()
            os.fsync(f.fileno())
        self._written[sid] = 0
        self._committed[sid] = 0
        return sid

    def append(self, vectors: np.ndarray) -> list[tuple[int, int]]:
        self._require_writer()
        v = np.asarray(vectors)
        if v.ndim != 2 or v.shape[1] != self._dim:
            raise ValueError(f"expected shape [N, {self._dim}], got {v.shape}")
        if v.dtype not in (np.float32, np.float16):
            raise ValueError(f"expected float32/float16, got {v.dtype}")
        v = np.ascontiguousarray(v, dtype=np.float16)
        out: list[tuple[int, int]] = []
        pos = 0
        sid = max(self._written) if self._written else None
        while pos < len(v):
            if sid is None or self._written[sid] >= self._shard_rows:
                sid = self._new_shard()
            start = self._written[sid]
            n = min(len(v) - pos, self._shard_rows - start)
            with open(self._file(sid), "r+b") as f:
                f.seek(start * self._row_bytes)
                f.write(v[pos : pos + n].tobytes())
                f.flush()
                os.fsync(f.fileno())
            out.extend((sid, start + i) for i in range(n))
            self._written[sid] = start + n
            pos += n
        return out

    def commit(self) -> None:
        """Record written row counts in the caller's open transaction (the caller commits it)."""
        self._require_writer()
        for sid, n in self._written.items():
            cur = self._conn.execute("UPDATE feature_shards SET committed_rows=? WHERE id=?", (n, sid))
            if cur.rowcount != 1:
                raise RuntimeError(f"feature_shards row {sid} is missing (forgot discard() after a rollback?)")
        self._committed = dict(self._written)

    def iter_shards(self) -> Iterator[tuple[int, np.ndarray]]:
        if self._read_only:
            self._refresh()
        for sid in sorted(self._committed):
            n = self._committed[sid]
            if n == 0:
                continue
            arr = np.fromfile(self._file(sid), dtype=np.float16, count=n * self._dim)
            yield sid, arr.reshape(n, self._dim).astype(np.float32)

    def rows(self, shard: int, rows) -> tuple[np.ndarray, np.ndarray]:
        """The given rows of one shard as float32 [len(rows), dim] and a mask of those that are committed (the
        others are zero), read through a memory map instead of loading the whole shard."""
        return self.gather((shard, row) for row in rows)

    def gather(self, locs) -> tuple[np.ndarray, np.ndarray]:
        """The rows at these (shard, row) places as float32 [len(locs), dim] and a mask of those found (the others
        are zero): one memory map per shard, only the wanted rows are read. They go straight into the result, a
        block at a time: with every vector of the library asked for, a second copy would be gigabytes."""
        if self._read_only:
            self._refresh()
        where = np.array([(shard, row) for shard, row in locs], np.int64).reshape(-1, 2)
        shards, rows = where[:, 0], where[:, 1]
        out = np.zeros((len(where), self._dim), np.float32)
        found = np.zeros(len(where), bool)
        for shard in np.unique(shards):
            n = self._committed.get(int(shard), 0)
            at = np.flatnonzero((shards == shard) & (rows >= 0) & (rows < n))
            if not len(at):
                continue
            found[at] = True
            mm = np.memmap(self._file(int(shard)), dtype=np.float16, mode="r", shape=(n, self._dim))
            try:
                for i in range(0, len(at), BLOCK_ROWS):
                    block = at[i : i + BLOCK_ROWS]
                    out[block] = mm[rows[block]]
            finally:
                del mm
        return out, found

    def get(self, shard: int, row: int) -> np.ndarray:
        if self._read_only:
            self._refresh()
        if shard not in self._committed or not (0 <= row < self._committed[shard]):
            raise IndexError(f"no committed row ({shard}, {row})")
        with open(self._file(shard), "rb") as f:
            f.seek(row * self._row_bytes)
            buf = f.read(self._row_bytes)
        return np.frombuffer(buf, dtype=np.float16).astype(np.float32)
