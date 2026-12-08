"""The run log: a long command's output also kept in data_dir/logs/pmm-YYYYMMDD.log."""
from __future__ import annotations

import io
import logging
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from pmm import cli, runlog


def _read_log(data_dir: Path) -> str:
    files = sorted(runlog.log_dir(data_dir).glob("pmm-*.log"))
    assert len(files) == 1
    return files[0].read_text(encoding="utf-8")


def test_output_goes_to_console_and_log(tmp_path: Path, capsys):
    def body():
        print("新しい 12件")
        print("読めなかった場所が 1 件", file=sys.stderr)
        return 0

    assert runlog.run_logged(tmp_path, "pmm scan", body) == 0
    cap = capsys.readouterr()
    assert "新しい 12件" in cap.out and "読めなかった場所が 1 件" in cap.err  # the console is as before
    text = _read_log(tmp_path)
    assert "pmm scan 開始" in text
    assert "新しい 12件" in text
    assert "[stderr] 読めなかった場所が 1 件" in text
    assert "pmm scan 終了（終了コード 0。" in text


def test_exit_code_is_returned_and_logged(tmp_path: Path):
    assert runlog.run_logged(tmp_path, "pmm update", lambda: 1) == 1
    assert "終了コード 1" in _read_log(tmp_path)


def test_bar_redraws_keep_only_the_last_state(tmp_path: Path):
    def body():
        # what BarProgress writes: redraws with \r, a clear, then the finished line
        sys.stdout.write("\r[analyze] 10%")
        sys.stdout.write("\r[analyze] 50%")
        sys.stdout.write("\r" + " " * 20 + "\r")
        sys.stdout.write("[analyze] 1,000件 3分\n")
        return 0

    runlog.run_logged(tmp_path, "pmm analyze", body)
    text = _read_log(tmp_path)
    assert "[analyze] 1,000件 3分" in text
    assert "10%" not in text and "50%" not in text


def test_a_bar_without_newlines_keeps_only_its_last_state_in_memory():
    got: list[str] = []
    sink = runlog._LineSink(got.append)
    for i in range(10_000):
        sink.feed(f"\r[analyze] {i}")
    assert len(sink._buf) < 40  # not every redraw of hours of progress
    sink.feed("\n")
    assert got == ["[analyze] 9999"]


class _FailingLog(io.StringIO):
    """A log file that stops taking writes (the disk filled, the share went away) after the first line."""

    def __init__(self):
        super().__init__()
        self.lines = 0

    def write(self, text):
        self.lines += 1
        if self.lines > 1:
            raise OSError(28, "No space left on device")
        return super().write(text)

    def close(self):
        if not self.closed:
            super().close()
            raise OSError(28, "No space left on device")


def test_a_log_that_stops_taking_writes_never_fails_the_command(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setattr(runlog, "open", lambda *a, **k: _FailingLog(), raising=False)

    def body():
        print("途中まで")
        return 0

    assert runlog.run_logged(tmp_path, "pmm scan", body) == 0
    assert "途中まで" in capsys.readouterr().out


def test_a_log_that_stops_taking_writes_does_not_hide_the_crash(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runlog, "open", lambda *a, **k: _FailingLog(), raising=False)

    def body():
        raise PermissionError(13, "the NAS said no")

    with pytest.raises(PermissionError):  # the command's own error, not the log's
        runlog.run_logged(tmp_path, "pmm scan", body)


def test_isatty_answers_for_the_console(tmp_path: Path, monkeypatch):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdout", Tty())
    seen = []
    runlog.run_logged(tmp_path, "pmm scan", lambda: seen.append(sys.stdout.isatty()) or 0)
    assert seen == [True]  # so the progress bar still draws in a window


def test_crash_is_logged_with_traceback_and_raised(tmp_path: Path):
    def body():
        print("途中まで")
        raise PermissionError(13, "the NAS said no")

    with pytest.raises(PermissionError):
        runlog.run_logged(tmp_path, "pmm scan", body)
    text = _read_log(tmp_path)
    assert "途中まで" in text
    assert "[traceback] PermissionError" in text
    assert "異常終了（PermissionError" in text


def test_ctrl_c_is_logged_and_raised(tmp_path: Path):
    def body():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        runlog.run_logged(tmp_path, "pmm analyze", body)
    assert "中断（Ctrl+C" in _read_log(tmp_path)


def test_warnings_go_to_log_and_still_to_console(tmp_path: Path, capsys, monkeypatch):
    # a real pmm run has no logging handler (pytest adds its own); with none, Python itself shows warnings on stderr
    monkeypatch.setattr(logging.getLogger(), "handlers", [])

    def body():
        logging.getLogger("pmm.test").warning("snapshot check failed: x")
        return 0

    runlog.run_logged(tmp_path, "pmm check-env", body)
    assert "WARNING pmm.test: snapshot check failed: x" in _read_log(tmp_path)
    assert "snapshot check failed: x" in capsys.readouterr().err
    assert not [h for h in logging.getLogger().handlers if isinstance(h, runlog._FileHandler)]  # taken off again


def test_streams_are_restored(tmp_path: Path):
    out, err = sys.stdout, sys.stderr
    runlog.run_logged(tmp_path, "pmm scan", lambda: 0)
    assert sys.stdout is out and sys.stderr is err


def test_runs_append_to_todays_log(tmp_path: Path):
    runlog.run_logged(tmp_path, "pmm scan", lambda: 0)
    runlog.run_logged(tmp_path, "pmm analyze", lambda: 0)
    text = _read_log(tmp_path)
    assert text.index("pmm scan 開始") < text.index("pmm analyze 開始")


def test_no_data_dir_runs_without_log(tmp_path: Path):
    assert runlog.run_logged(None, "pmm scan", lambda: 3) == 3


def test_unwritable_log_never_fails_the_command(tmp_path: Path, capsys):
    blocker = tmp_path / "data"
    blocker.write_text("a file where the folder should be", encoding="utf-8")
    assert runlog.run_logged(blocker, "pmm scan", lambda: 0) == 0
    assert "記録なしで続けます" in capsys.readouterr().err


def test_prune_removes_only_our_old_logs(tmp_path: Path):
    for name in ("pmm-20260801.log", "pmm-20260904.log", "pmm-20261202.log", "pmm-memo.log", "other.log"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert runlog.prune(tmp_path, date(2026, 12, 2), keep_days=90) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "other.log", "pmm-20260904.log", "pmm-20261202.log", "pmm-memo.log"]


def test_old_logs_are_pruned_when_a_run_starts(tmp_path: Path):
    folder = runlog.log_dir(tmp_path)
    folder.mkdir(parents=True)
    (folder / "pmm-20200101.log").write_text("old", encoding="utf-8")
    runlog.run_logged(tmp_path, "pmm scan", lambda: 0, now=lambda: datetime(2026, 12, 2, 21, 30))
    assert not (folder / "pmm-20200101.log").exists()
    assert (folder / "pmm-20261202.log").exists()


# ---- through the CLI ----

def _config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f"data_dir = '{tmp_path / 'data'}'\n[[roots]]\nname = 'a'\npath = '{tmp_path / 'a'}'\n"
                    "kind = 'person'\n", encoding="utf-8")
    return path


def test_cli_logs_a_long_command(tmp_path: Path, monkeypatch):
    def scan(_config_path):
        print("読み込みが終わりました: 新しい 3件")
        return 0

    monkeypatch.setattr(cli, "_cmd_scan", scan)
    path = _config(tmp_path)
    assert cli.main(["scan", "--config", str(path)]) == 0
    text = _read_log(tmp_path / "data")
    assert f"pmm scan --config {path} 開始" in text
    assert "新しい 3件" in text and "終了コード 0" in text


def test_cli_logs_a_crash_and_still_raises(tmp_path: Path, monkeypatch):
    def scan(_config_path):
        raise PermissionError(13, "the NAS said no")

    monkeypatch.setattr(cli, "_cmd_scan", scan)
    with pytest.raises(PermissionError):
        cli.main(["scan", "--config", str(_config(tmp_path))])
    assert "異常終了（PermissionError" in _read_log(tmp_path / "data")


def test_cli_config_error_is_still_one_line_and_no_log(tmp_path: Path, capsys):
    path = tmp_path / "config.toml"
    path.write_text("data_dir = 'x'\nfoo = 1\n", encoding="utf-8")
    assert cli.main(["scan", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert "設定の値に誤りがあります" in err and len(err.strip().splitlines()) == 1


def test_cli_does_not_log_serve(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(cli, "_cmd_serve", lambda _c, **_kw: 0)
    assert cli.main(["serve", "--config", str(_config(tmp_path))]) == 0
    assert not runlog.log_dir(tmp_path / "data").exists()
