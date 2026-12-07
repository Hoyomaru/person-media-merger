"""pmm serve keeps its warnings and errors (with the traceback) in data_dir/logs/pmm-YYYYMMDD.log, beside the
long commands' records: a 500 in the review app is still readable after its window was closed."""
from __future__ import annotations

import logging
import logging.config
from datetime import date

from pmm.runlog import DailyFileHandler, log_path, serve_log_config


def _lines(data_dir, day):
    return log_path(data_dir, day).read_text(encoding="utf-8").splitlines()


def test_a_warning_with_its_traceback_goes_to_the_days_file(tmp_path):
    days = iter([date(2026, 12, 4), date(2026, 12, 5)])
    h = DailyFileHandler(str(tmp_path), today=lambda: next(days))
    log = logging.getLogger("t.serve.a")
    log.addHandler(h)
    try:
        try:
            raise ValueError("壊れた")
        except ValueError:
            log.exception("検索で止まりました")
        log.warning("次の日")
    finally:
        log.removeHandler(h)
    first = _lines(tmp_path, date(2026, 12, 4))
    assert "[serve]" in first[0] and "ERROR" in first[0] and "検索で止まりました" in first[0]
    assert any("ValueError: 壊れた" in x for x in first)
    assert "次の日" in _lines(tmp_path, date(2026, 12, 5))[0]  # a server open over midnight writes the new day


def test_info_is_not_kept(tmp_path):
    h = DailyFileHandler(str(tmp_path))
    log = logging.getLogger("t.serve.b")
    log.setLevel(logging.INFO)
    log.addHandler(h)
    try:
        log.info("Started server process")
    finally:
        log.removeHandler(h)
    assert not log_path(tmp_path, date.today()).exists()


def test_the_config_sends_uvicorn_errors_and_pmm_warnings_to_the_file(tmp_path):
    root = logging.getLogger()
    saved = (root.handlers[:], root.level, logging.getLogger("uvicorn").handlers[:])
    try:
        logging.config.dictConfig(serve_log_config(tmp_path))
        logging.getLogger("uvicorn.error").error("Exception in ASGI application")
        logging.getLogger("pmm.web.jobs").warning("ジョブが止まりました")
        logging.getLogger("uvicorn.error").info("Uvicorn running")
    finally:
        for h in root.handlers + logging.getLogger("uvicorn").handlers:
            h.close()
        root.handlers[:], _, logging.getLogger("uvicorn").handlers[:] = saved[0], None, saved[2]
        root.setLevel(saved[1])
    text = log_path(tmp_path, date.today()).read_text(encoding="utf-8")
    assert "Exception in ASGI application" in text and "ジョブが止まりました" in text
    assert "Uvicorn running" not in text
