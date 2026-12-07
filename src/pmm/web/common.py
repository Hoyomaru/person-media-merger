"""Small pieces every route module uses: the JSON error, the time stamp of a decision, the busy database."""
from __future__ import annotations

import time

from datetime import datetime

from fastapi.responses import JSONResponse

from pmm.lumps.pre_fresh import is_busy  # noqa: F401  (the routes read it from here)

BUSY = "データベースが使用中です。少し待ってからもう一度試してください"


def err(status: int, message: str, **extra) -> JSONResponse:
    """An error the page shows as it is: {"message": ...} plus anything the page needs to recover."""
    return JSONResponse({"message": message, **extra}, status_code=status)


def now() -> str:
    """The time stamp of a decision, to the second (local time)."""
    return datetime.now().isoformat(timespec="seconds")


class Timings:
    """How long the parts of one request took, for the browser's developer tools (a Server-Timing header):
    `with t("refresh"): ...`, then `t.header()`. Names are ASCII; nothing is logged or stored."""

    def __init__(self) -> None:
        self.parts: dict[str, float] = {}

    def __call__(self, name: str) -> _Part:
        return _Part(self, name)

    def add(self, name: str, seconds: float) -> None:
        self.parts[name] = self.parts.get(name, 0.0) + seconds

    def header(self) -> str:
        return ", ".join(f"{n};dur={s * 1000:.1f}" for n, s in self.parts.items())


class _Part:
    def __init__(self, timings: Timings, name: str) -> None:
        self.timings, self.name = timings, name

    def __enter__(self) -> None:
        self.start = time.perf_counter()

    def __exit__(self, *exc) -> None:
        self.timings.add(self.name, time.perf_counter() - self.start)
