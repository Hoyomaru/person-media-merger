"""The run log: what a long command printed, kept in a file (data_dir/logs/pmm-YYYYMMDD.log).

A command such as `pmm update` runs for hours, often unattended; when it stops at night the window is gone and
so is the reason. Here, every logged command gets a start line, everything it prints (stdout and stderr, the
console stays as it was), warnings from `logging`, the traceback of a crash, and an end line with the exit code
and how long it took.

- The console is untouched: the tee writes through to the real stream, and `isatty()` answers for it, so the
  progress bar still draws in a window. For the file, a line rewritten in place with `\r` keeps only its last
  state, so the bar's redraws do not fill the log.
- The log lives next to the DB, on this PC only; it says what the console says (counts, times, the places
  that could not be read), nothing more.
- Logs older than KEEP_DAYS are removed at the start of a logged run, so they do not pile up.
- A log that cannot be written never fails the command: it runs as before, with one line on stderr.
- pmm serve is not a run, but its warnings and errors (a route that failed, with the traceback) go to the same
  day's log, marked [serve] (DailyFileHandler, serve_log_config).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TextIO
from collections.abc import Callable

# commands worth a record: long, unattended, or changing something. Not serve / watch / menu (interactive and
# open for hours: their output is not a run's story)
LOGGED_COMMANDS = frozenset({
    "scan", "analyze", "update", "dups", "framegrab", "people", "pre", "lookup", "tags", "measure",
    "check-env", "resolve-op",
})
KEEP_DAYS = 90
_PREFIX, _SUFFIX = "pmm-", ".log"


def log_dir(data_dir: Path) -> Path:
    return Path(data_dir) / "logs"


def log_path(data_dir: Path, today: date) -> Path:
    return log_dir(data_dir) / f"{_PREFIX}{today:%Y%m%d}{_SUFFIX}"


def prune(folder: Path, today: date, keep_days: int = KEEP_DAYS) -> int:
    """Remove our own logs (pmm-YYYYMMDD.log) older than keep_days; anything else is left alone."""
    n = 0
    try:
        entries = list(folder.glob(f"{_PREFIX}*{_SUFFIX}"))
    except OSError:
        return 0
    for p in entries:
        try:
            day = datetime.strptime(p.stem[len(_PREFIX):], "%Y%m%d").date()
        except ValueError:
            continue
        if today - day > timedelta(days=keep_days):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    return n


class _LineSink:
    """Collects what is written and hands complete lines to the file; `\r` rewrites keep only the last state."""

    def __init__(self, write_line: Callable[[str], None]):
        self._write_line = write_line
        self._buf = ""

    def feed(self, text: str) -> None:
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._emit(line)
        if "\r" in self._buf:  # a bar redrawn for hours without a newline: keep only its last state, not every redraw
            self._buf = self._buf.rsplit("\r", 1)[-1]

    def flush_rest(self) -> None:
        if self._buf:
            rest, self._buf = self._buf, ""
            self._emit(rest)

    def _emit(self, line: str) -> None:
        line = line.rsplit("\r", 1)[-1].rstrip()
        if line:
            self._write_line(line)


class _Tee:
    """Stands in for sys.stdout / sys.stderr: the console gets everything as before, the file gets clean lines."""

    def __init__(self, console: TextIO, sink: _LineSink, lock: threading.RLock):
        self._console, self._sink, self._lock = console, sink, lock

    def write(self, text: str) -> int:
        with self._lock:
            n = self._console.write(text)
            try:
                self._sink.feed(text)
            except Exception:  # noqa: BLE001, S110 - the record is a help, never a reason to fail the command
                pass
            return n if n is not None else len(text)

    def flush(self) -> None:
        self._console.flush()

    def isatty(self) -> bool:
        try:
            return self._console.isatty()
        except (AttributeError, ValueError):
            return False

    def __getattr__(self, name):  # encoding, errors, fileno, buffer…: whatever the console has
        return getattr(self._console, name)


class _FileHandler(logging.Handler):
    def __init__(self, write_line: Callable[[str], None]):
        super().__init__(level=logging.WARNING)
        self._write_line = write_line
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            for line in self.format(record).splitlines():
                self._write_line(line)
        except Exception:  # noqa: BLE001 - logging's own handleError reports it
            self.handleError(record)


class DailyFileHandler(logging.Handler):
    """pmm serve's warnings and errors (with the traceback) in the day's log, beside the long commands' records.
    The file is opened for each record (they are rare): a server open over midnight writes to the new day, and
    another pmm writing the same day's log meanwhile is not shut out. Built by logging.config (serve_log_config)."""

    def __init__(self, data_dir: str, today: Callable[[], date] = date.today) -> None:
        super().__init__(level=logging.WARNING)
        self._dir, self._today = Path(data_dir), today
        self.setFormatter(logging.Formatter("%(asctime)s [serve] %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
            path = log_path(self._dir, self._today())
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(text + "\n")
        except Exception:  # noqa: BLE001 - a log that cannot be written never stops the server
            self.handleError(record)


def serve_log_config(data_dir: Path) -> dict:
    """uvicorn's own logging, plus the day's log for WARNING and above: uvicorn's errors (an exception in a
    route) and every other logger's (pmm's background job, the search). The console shows what it showed."""
    import copy

    from uvicorn.config import LOGGING_CONFIG

    cfg = copy.deepcopy(LOGGING_CONFIG)
    cfg["handlers"]["file"] = {"()": "pmm.runlog.DailyFileHandler", "data_dir": str(data_dir), "level": "WARNING"}
    cfg["handlers"]["console"] = {"class": "logging.StreamHandler", "stream": "ext://sys.stderr", "level": "WARNING"}
    cfg["loggers"]["uvicorn"]["handlers"] = [*cfg["loggers"]["uvicorn"]["handlers"], "file"]
    cfg["root"] = {"handlers": ["console", "file"], "level": "WARNING"}
    return cfg


def _fmt_took(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}秒"
    if s < 3600:
        return f"{s // 60}分{s % 60}秒"
    return f"{s // 3600}時間{s % 3600 // 60}分"


def run_logged(data_dir: Path | None, label: str, body: Callable[[], int],
               now: Callable[[], datetime] = datetime.now, clock: Callable[[], float] = time.monotonic) -> int:
    """Run body() with its output also kept in today's log; returns body's exit code (exceptions go on up).

    data_dir None (the settings could not be read) runs body() without a log: the command reports that itself.
    """
    if data_dir is None:
        return body()
    started = now()
    try:
        folder = log_dir(data_dir)
        folder.mkdir(parents=True, exist_ok=True)
        prune(folder, started.date())
        f = open(log_path(data_dir, started.date()), "a", encoding="utf-8", newline="\n")
    except OSError as e:
        print(f"記録（ログ）を書けないため、記録なしで続けます: {e}", file=sys.stderr)
        return body()

    lock = threading.RLock()

    def put(text: str) -> None:
        with lock:
            try:
                f.write(text)
                f.flush()
            except (OSError, ValueError):  # the disk filled, the share went away: the record is a help, never a
                pass  # reason to fail the command or to hide what the command itself raised

    def write_line(line: str) -> None:
        put(f"{now():%H:%M:%S} {line}\n")

    def mark(text: str) -> None:
        put(f"==== {now():%Y-%m-%d %H:%M:%S} {text}\n")

    mark(f"{label} 開始（pid {os.getpid()}）")
    out_sink, err_sink = _LineSink(write_line), _LineSink(lambda line: write_line(f"[stderr] {line}"))
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = _Tee(old_out, out_sink, lock), _Tee(old_err, err_sink, lock)
    root = logging.getLogger()
    handlers: list[logging.Handler] = [_FileHandler(write_line)]
    if not root.handlers:
        # with no handler, Python shows warnings on stderr by itself (lastResort); adding ours would stop that,
        # so the console keeps them through a handler of its own (straight to the console, not through the tee)
        console = logging.StreamHandler(old_err)
        console.setLevel(logging.WARNING)
        handlers.append(console)
    for h in handlers:
        root.addHandler(h)
    t0 = clock()
    try:
        rc = body()
    except KeyboardInterrupt:
        mark(f"{label} 中断（Ctrl+C。所要 {_fmt_took(clock() - t0)}）")
        raise
    except BaseException as e:
        out_sink.flush_rest()
        err_sink.flush_rest()
        for line in traceback.format_exception(e):
            for part in line.rstrip("\n").splitlines():
                write_line(f"[traceback] {part}")
        mark(f"{label} 異常終了（{type(e).__name__}。所要 {_fmt_took(clock() - t0)}）")
        raise
    else:
        out_sink.flush_rest()
        err_sink.flush_rest()
        mark(f"{label} 終了（終了コード {rc}。所要 {_fmt_took(clock() - t0)}）")
        return rc
    finally:
        for h in handlers:
            root.removeHandler(h)
        sys.stdout, sys.stderr = old_out, old_err
        with lock:
            try:
                f.close()
            except OSError:
                pass
