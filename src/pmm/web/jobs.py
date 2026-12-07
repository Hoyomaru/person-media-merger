"""A long piece of work the review app runs on its own thread while the page follows it (today: moving the by-person
plan). One at a time: claim() and the mark that it runs are one step, so a second click is refused, never a second
thread. An unexpected failure is shown on the page and its traceback goes to the log (pmm serve's window and
the logs folder under data_dir)."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)


class BackgroundJob:
    def __init__(self, name: str) -> None:
        self.name = name
        self.state: dict = {"running": False, "run": None, "error": ""}  # what the page's progress poll reads
        self.thread: threading.Thread | None = None  # the last one started (tests join it)
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self.state["running"]

    def claim(self) -> bool:
        """Mark the job running unless it already is. The caller then start()s it or release()s it."""
        with self._lock:
            if self.state["running"]:
                return False
            self.state["running"] = True
            return True

    def release(self) -> None:
        self.state["running"] = False

    def start(self, work: Callable[[dict], None], expected: dict[type[BaseException], Callable[[BaseException], str]],
              unexpected: Callable[[BaseException], str]) -> None:
        """Run work(state) on its own thread (the job must be claimed). An exception of an `expected` type is shown
        with its words; any other is shown with unexpected(e) and logged with its traceback."""
        self.state.update(run=None, error="")

        def run() -> None:
            try:
                work(self.state)
            except Exception as e:
                words = next((say for kind, say in expected.items() if isinstance(e, kind)), None)
                if words is None:
                    log.exception("%s stopped", self.name)
                    self.state["error"] = unexpected(e)
                else:
                    self.state["error"] = words(e)
            finally:
                self.release()

        self.thread = threading.Thread(target=run, name=self.name, daemon=True)
        self.thread.start()
