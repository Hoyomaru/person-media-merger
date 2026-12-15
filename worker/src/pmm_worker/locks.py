"""The worker's own locks in data_dir (design doc 4.2): worker-gpu.lock for the GPU commands, worker-fs.lock for scan.
The Rust side already queues the commands (design doc 5.4); these catch a second worker started some other way.
The OS releases the lock when the process ends, however it ends; the lock file itself stays."""

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path

from pmm_worker.errors import ExitCode, WorkerError

LOCK_FILES = {"gpu": "worker-gpu.lock", "fs": "worker-fs.lock"}


def _try_lock(f) -> bool:
    if sys.platform == "win32":
        import msvcrt

        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(f) -> None:
    if sys.platform == "win32":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def hold(data_dir: Path, which: str) -> Iterator[None]:
    """Hold data_dir/<LOCK_FILES[which]> for the block, or raise WorkerError(BUSY) at once if another process has it."""
    path = data_dir / LOCK_FILES[which]
    f = path.open("a+b")
    try:
        if not _try_lock(f):
            raise WorkerError(
                ExitCode.BUSY, "busy", "別のワーカーが動いています", f"{path.name} is held by another process"
            )
        try:
            yield
        finally:
            _unlock(f)
    finally:
        f.close()
