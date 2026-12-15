"""Exit codes (design doc 4.2) and the exceptions that end a run with one of them."""

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    FAILED = 1  # an unexpected exception (an `error` line comes last)
    GPU_ABORTED = 2  # stopped on a GPU failure (the old AnalysisAborted)
    CANCELLED = 3  # stopped on {"t":"cancel"}
    BAD_ARGS = 4  # wrong arguments or settings
    SCHEMA_MISMATCH = 5  # meta.schema_version is not the one this worker knows
    BUSY = 6  # another worker holds the lock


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
