"""pmm.pool.run_jobs: worker processes that survive a worker that dies (2026-12-03)."""
from __future__ import annotations

import pytest

import pmm.pool
from pmm.pool import run_jobs
from tests.pool_fixtures import BreakingPools


def double(n: int) -> int:
    if n == 13:
        raise ValueError("unlucky")
    return 2 * n


def run(jobs, workers=2, crash=lambda n: False, monkeypatch=None):
    pools = BreakingPools(crash)
    if monkeypatch is not None:
        monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", pools)
    got: list[tuple[int, object]] = []
    run_jobs(double, jobs, workers, handle=lambda job, res: got.append((job, res)),
             failed=lambda job, e: f"failed {e}", crashed=lambda job: "crashed")
    return got, pools


def test_every_job_comes_back_once_with_its_result(monkeypatch):
    got, pools = run(range(1, 11), monkeypatch=monkeypatch)
    assert sorted(got) == [(n, 2 * n) for n in range(1, 11)]
    assert len(pools.pools) == 1


def test_a_failing_job_comes_back_through_failed(monkeypatch):
    got, _ = run([12, 13, 14], monkeypatch=monkeypatch)
    assert sorted(got) == [(12, 24), (13, "failed unlucky"), (14, 28)]


def test_a_job_that_kills_the_worker_is_found_alone_and_the_rest_go_on(monkeypatch):
    got, pools = run(range(1, 11), crash=lambda n: n == 3, monkeypatch=monkeypatch)
    assert sorted(got, key=lambda x: x[0]) == [(n, "crashed" if n == 3 else 2 * n) for n in range(1, 11)]
    alone = [p.jobs for p in pools.pools if p.max_workers == 1]
    assert [3] in alone  # the crasher, in a one-worker pool of its own
    assert sum(p.max_workers == 2 for p in pools.pools) == 2  # a fresh pool for the jobs not started


def test_at_most_twice_the_workers_are_in_flight(monkeypatch):
    seen: list[int] = []

    class Counting(BreakingPools):
        def __call__(self, max_workers=None):
            p = super().__call__(max_workers)
            real = p.submit

            def submit(fn, *args):
                seen.append(args[0])
                return real(fn, *args)

            p.submit = submit
            return p

    pools = Counting(lambda n: False)
    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", pools)
    order: list[int] = []
    run_jobs(double, iter(range(20)), 2, handle=lambda job, res: order.append(len(seen)),
             failed=lambda job, e: None, crashed=lambda job: None)
    assert max(n - i for i, n in enumerate(order)) <= 4  # submitted minus handled, never more than 2 x 2


def test_an_error_in_handle_goes_up(monkeypatch):
    def handle(job, res):
        if job == 2:
            raise RuntimeError("database is locked")

    monkeypatch.setattr(pmm.pool, "ProcessPoolExecutor", BreakingPools(lambda n: False))
    with pytest.raises(RuntimeError, match="locked"):
        run_jobs(double, range(5), 2, handle=handle, failed=lambda job, e: None, crashed=lambda job: None)


def test_no_workers_runs_here_in_order():
    got, pools = run([1, 13, 2], workers=0)
    assert got == [(1, 2), (13, "failed unlucky"), (2, 4)] and pools.pools == []


def test_a_real_pool():  # spawned processes: the function and the jobs travel as plain data
    got, _ = run(range(1, 6))
    assert sorted(got) == [(n, 2 * n) for n in range(1, 6)]
