"""A stand-in for ProcessPoolExecutor whose "worker" dies on chosen jobs, as a decoder crash or an out-of-memory
kill does in a real pool: that job's future fails with BrokenProcessPool, and so does every later submit to the
same pool. Jobs run inline, so monkeypatched module functions are seen (a real pool would not see them)."""
from __future__ import annotations

from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from collections.abc import Callable


class _Pool:
    def __init__(self, crash: Callable[[object], bool], max_workers: int | None) -> None:
        self.crash = crash
        self.max_workers = max_workers
        self.broken = False
        self.jobs: list = []

    def submit(self, fn, *args):
        if self.broken:
            raise BrokenProcessPool("A child process terminated abruptly, the process pool is not usable anymore")
        self.jobs.append(args[0] if args else None)
        f: Future = Future()
        if args and self.crash(args[0]):
            self.broken = True
            f.set_exception(BrokenProcessPool("A process in the process pool was terminated abruptly"))
            return f
        try:
            f.set_result(fn(*args))
        except Exception as e:  # noqa: BLE001 - handed back through the future, as a real pool does
            f.set_exception(e)
        return f

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        pass


class BreakingPools:
    """Use as the ProcessPoolExecutor class: every pool made is kept in `pools`, in order."""

    def __init__(self, crash: Callable[[object], bool]) -> None:
        self.crash = crash
        self.pools: list[_Pool] = []

    def __call__(self, max_workers: int | None = None) -> _Pool:
        p = _Pool(self.crash, max_workers)
        self.pools.append(p)
        return p
