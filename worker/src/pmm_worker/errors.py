"""Exit codes (design doc 4.2) and the exceptions that end a run with one of them."""

import errno
import sqlite3
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    FAILED = 1  # an unexpected exception (an `error` line comes last)
    GPU_ABORTED = 2  # stopped on a GPU failure (the old AnalysisAborted)
    CANCELLED = 3  # stopped on {"t":"cancel"}
    BAD_ARGS = 4  # wrong arguments or settings
    SCHEMA_MISMATCH = 5  # meta.schema_version is not the one this worker knows
    BUSY = 6  # another worker holds the lock
    CANNOT_WRITE = 7  # the disk is full, or nothing can be written for another reason


class WorkerError(Exception):
    """Ends the run with `code`: an `error` line (kind, Japanese message, English detail), then `bye`."""

    def __init__(self, code: ExitCode, kind: str, message: str, detail: str = ""):
        super().__init__(detail or message)
        self.code = code
        self.kind = kind
        self.message = message
        self.detail = detail


class Cancelled(Exception):
    """Raised at a file boundary after {"t":"cancel"}; what was written before stays."""


class CannotWrite(Exception):
    """Nothing can be written any more, so going on would only throw the work away."""


_DISK_FULL_WINERRORS = (39, 112)  # ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL


def disk_full(exc: BaseException | None) -> bool:
    """Whether `exc`, or what it came from, says that there is no room on a disk."""
    while exc is not None:
        if isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            return True
        if isinstance(exc, OSError) and (
            exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in _DISK_FULL_WINERRORS
        ):
            return True
        exc = exc.__cause__
    return False
