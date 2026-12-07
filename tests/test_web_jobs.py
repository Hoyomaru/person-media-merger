"""pmm.web.jobs.BackgroundJob: one at a time, the page's words for a failure, and the traceback of an unexpected one."""
import logging

from pmm.web.jobs import BackgroundJob


def test_a_second_claim_is_refused_until_released():
    job = BackgroundJob("t")
    assert job.claim() and job.running
    assert not job.claim()
    job.release()
    assert not job.running and job.claim()


def test_work_runs_and_the_job_is_free_again():
    job = BackgroundJob("t")
    assert job.claim()
    job.start(lambda state: state.update(run={"done": 3}), expected={}, unexpected=str)
    job.thread.join(10)
    assert job.state == {"running": False, "run": {"done": 3}, "error": ""}


def test_an_expected_failure_is_shown_with_its_words_and_not_logged(caplog):
    job = BackgroundJob("t")
    assert job.claim()

    def work(state):
        raise KeyError("x")

    with caplog.at_level(logging.ERROR, logger="pmm.web.jobs"):
        job.start(work, expected={KeyError: lambda e: "決まった言葉"}, unexpected=lambda e: "ほか")
        job.thread.join(10)
    assert job.state["error"] == "決まった言葉" and not job.running
    assert not caplog.records


def test_an_unexpected_failure_is_shown_and_its_traceback_logged(caplog):
    job = BackgroundJob("t")
    assert job.claim()

    def work(state):
        raise RuntimeError("壊れた")

    with caplog.at_level(logging.ERROR, logger="pmm.web.jobs"):
        job.start(work, expected={KeyError: str}, unexpected=lambda e: f"止まりました: {e}")
        job.thread.join(10)
    assert job.state["error"] == "止まりました: 壊れた" and not job.running
    assert caplog.records and caplog.records[0].exc_info is not None


def test_a_new_start_clears_the_last_error():
    job = BackgroundJob("t")
    job.state.update(error="前の失敗", run={"done": 1})
    assert job.claim()
    job.start(lambda state: None, expected={}, unexpected=str)
    job.thread.join(10)
    assert job.state["error"] == "" and job.state["run"] is None
