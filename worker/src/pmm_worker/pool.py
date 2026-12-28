"""Run jobs in worker processes and survive a worker that dies.

A decoder crash or an out-of-memory kill takes down one worker, and with it the whole ProcessPoolExecutor: every
job in flight fails with BrokenProcessPool and so does every later submit. run_jobs then starts a fresh pool for
the jobs not yet started, and runs the jobs that were in flight one at a time, each in a one-worker pool of its
own, so the one that kills the worker is found and handed back as crashed; the others come back as usual.
The one place for this (2026-12-03): framegrab, the video duplicate checks and the detail measure each had a copy
of the loop, and only the last one survived a dead worker. pmm analyze has its own (analysis/pipeline.py)."""

from __future__ import annotations

import os
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from itertools import chain
from collections.abc import Callable, Iterable, Iterator


def new_pool(workers: int) -> ProcessPoolExecutor:
    """A pool of processes that decode and compare pictures. They do no linear algebra of a size that needs threads,
    but numpy's OpenBLAS would set memory aside in each of them for as many threads as the CPU has (about 0.7 GB per
    process with 20). It reads the variable as numpy is imported: this process keeps the threads it has, and the
    processes started from now on get one, unless the owner has set another number."""
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    return ProcessPoolExecutor(max_workers=workers)


def run_jobs[J, R](
    fn: Callable[[J], R],
    jobs: Iterable[J],
    workers: int,
    handle: Callable[[J, R], None],
    failed: Callable[[J, Exception], R],
    crashed: Callable[[J], R],
) -> None:
    """fn(job) for every job; handle(job, result) on this thread as each one ends (not in job order).
    `fn` and the jobs go to other processes: a module-level function and plain data.
    workers <= 0: on this process, in order (nothing guards against a crash there).
    fn raising: handle(job, failed(job, exc)). A job that kills a worker even alone: handle(job, crashed(job)).
    At most 2 x workers jobs are in flight, never the whole backlog. An exception from `handle` (or Ctrl+C)
    cancels the jobs not started and goes up."""
    if workers <= 0:
        for job in jobs:
            try:
                res = fn(job)
            except Exception as e:  # noqa: BLE001 - handed to the caller's `failed`
                res = failed(job, e)
            handle(job, res)
        return
    rest: Iterator[J] = iter(jobs)
    while True:
        suspects, rest = _round(fn, rest, workers, handle, failed)
        if suspects is None:
            return
        for job in suspects:
            handle(job, _alone(fn, job, failed, crashed))


def _round(fn, rest: Iterator, workers: int, handle, failed) -> tuple[list | None, Iterator]:
    """One pool, until the jobs run out (None) or a worker dies (the jobs that were in flight, and the jobs not
    started yet)."""
    pool = new_pool(workers)
    pending: dict[Future, object] = {}
    close = "wait"  # "drop": the pool is dead; "cancel": something went up, stop what is queued
    try:
        while True:
            while len(pending) < 2 * workers:
                job = next(rest, _END)
                if job is _END:
                    break
                try:
                    pending[pool.submit(fn, job)] = job
                except BrokenProcessPool:  # died meanwhile: this job never started, it goes to the next pool
                    close = "drop"
                    return list(pending.values()), chain([job], rest)
            if not pending:
                return None, rest
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                try:
                    res = fut.result()
                except BrokenProcessPool:
                    close = "drop"  # this job and the others in flight: each tried alone
                    continue
                except Exception as e:  # noqa: BLE001 - handed to the caller's `failed`
                    res = failed(pending[fut], e)
                handle(pending.pop(fut), res)
            if close == "drop":
                return list(pending.values()), rest
    except BaseException:
        close = "cancel"
        raise
    finally:
        if close == "drop":
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True, cancel_futures=close == "cancel")


def _alone(fn, job, failed, crashed):
    """One job in a one-worker pool of its own: a job that kills the worker is only that job's problem."""
    pool = new_pool(1)
    try:
        return pool.submit(fn, job).result()
    except BrokenProcessPool:
        return crashed(job)
    except Exception as e:  # noqa: BLE001 - handed to the caller's `failed`
        return failed(job, e)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


_END = object()
