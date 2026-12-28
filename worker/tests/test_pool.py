"""pool.py: what a process of the pools starts with (the runs through a pool are in test_framegrab_run.py)."""

import os

import pytest
from pmm_worker.pool import run_jobs

VAR = "OPENBLAS_NUM_THREADS"


def blas_threads(_job: int) -> str | None:
    return os.environ.get(VAR)


@pytest.mark.parametrize(("given", "want"), [(None, "1"), ("3", "3")])
def test_a_helper_process_sets_no_memory_aside_for_blas_threads(monkeypatch, given, want):
    if given is None:
        monkeypatch.delenv(VAR, raising=False)
    else:  # the owner's own number stays
        monkeypatch.setenv(VAR, given)
    got = []

    def never(job, *_):
        raise AssertionError(job)

    run_jobs(blas_threads, [1, 2], 1, lambda _job, res: got.append(res), never, never)
    assert got == [want, want]
