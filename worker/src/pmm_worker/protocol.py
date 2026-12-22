"""The JSON Lines writer for stdout (design doc 4.4; the format is schema/worker_protocol.json).

stdout carries nothing but these lines. `take_stdout` moves the real stdout to a private handle at start-up and points
file descriptor 1 (and sys.stdout) at stderr, so a stray print, or a native library writing to fd 1, ends up in the
log instead of breaking a line the Rust side reads.
"""

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, BinaryIO

VERSION = 1
PROGRESS_INTERVAL_S = 0.2


def take_stdout() -> BinaryIO:
    """Return a binary handle on the real stdout and send everything else written to stdout to stderr."""
    sys.stdout.flush()
    sys.stderr.flush()
    fd = os.dup(1)
    os.dup2(2, 1)
    # the log is UTF-8 whatever the console code page (the Rust side saves it as a file)
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")  # type: ignore[union-attr]
    sys.stdout = sys.stderr
    return os.fdopen(fd, "wb", buffering=0)


def now_ts() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


class Emitter:
    """Writes one JSON object per line; `progress` lines are thinned to one per PROGRESS_INTERVAL_S.

    `check`, when given, sees every line before it is written (the tests validate against the JSON Schema with it).
    """

    def __init__(
        self,
        out: BinaryIO,
        *,
        clock: Callable[[], float] = time.monotonic,
        check: Callable[[dict[str, Any]], None] | None = None,
    ):
        self._out = out
        self._clock = clock
        self._check = check
        self._lock = threading.Lock()
        self._last_progress: float | None = None

    def emit(self, t: str, **fields: Any) -> None:
        line = {"v": VERSION, "t": t, "ts": now_ts(), **fields}
        if self._check is not None:
            self._check(line)
        data = json.dumps(line, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        with self._lock:
            self._out.write(data.encode("utf-8"))
            self._out.flush()

    def hello(
        self, *, cmd: str, run_id: int | None, worker_version: str, schema_version: str, ready: bool | None = None
    ) -> None:
        """`ready` (serve only): it takes requests from now on."""
        extra = {} if ready is None else {"ready": ready}
        self.emit(
            "hello",
            cmd=cmd,
            run_id=run_id,
            worker_version=worker_version,
            schema_version=schema_version,
            pid=os.getpid(),
            **extra,
        )

    def phase(self, id: str, label: str, total: int | None) -> None:
        self._last_progress = None  # the first progress of a phase always goes out
        self.emit("phase", id=id, label=label, total=total)

    def progress(
        self,
        phase: str,
        done: int,
        total: int | None,
        *,
        rate: float | None = None,
        eta_s: float | None = None,
        counts: dict[str, int] | None = None,
        force: bool = False,
    ) -> bool:
        """Write a progress line unless one went out less than PROGRESS_INTERVAL_S ago (`force`: write anyway,
        e.g. the last one of a phase). Returns whether it was written."""
        now = self._clock()
        if not force and self._last_progress is not None and now - self._last_progress < PROGRESS_INTERVAL_S:
            return False
        self._last_progress = now
        extra: dict[str, Any] = {}
        if rate is not None:
            extra["rate"] = rate
        if eta_s is not None:
            extra["eta_s"] = eta_s
        if counts is not None:
            extra["counts"] = counts
        self.emit("progress", phase=phase, done=done, total=total, **extra)
        return True

    def item(
        self, level: str, message: str, *, file_id: int | None = None, path: str | None = None, retry: bool = False
    ) -> None:
        self.emit("item", level=level, file_id=file_id, path=path, message=message, retry=retry)

    def result(self, summary: dict[str, Any]) -> None:
        self.emit("result", **summary)

    def error(self, *, code: int, kind: str, message: str, detail: str) -> None:
        self.emit("error", code=code, kind=kind, message=message, detail=detail)

    def bye(self, status: str, elapsed_s: float) -> None:
        self.emit("bye", status=status, elapsed_s=round(elapsed_s, 3))
