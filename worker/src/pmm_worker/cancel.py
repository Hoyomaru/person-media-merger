"""Cancelling (design doc 4.2): the Rust side writes {"t":"cancel"} as one line on stdin. A command calls `check()` at
each file boundary and stops there; what it wrote before stays. (If the worker does not stop within 10 s, the Rust side
ends the process tree.)"""

import json
import sys
import threading
from typing import BinaryIO

from pmm_worker.errors import Cancelled


class CancelWatch:
    def __init__(self, stream: BinaryIO | None = None):
        self._stream = stream
        self._event = threading.Event()

    def start(self) -> None:
        stream = self._stream if self._stream is not None else sys.stdin.buffer
        threading.Thread(target=self._read, args=(stream,), name="cancel-watch", daemon=True).start()

    def _read(self, stream: BinaryIO) -> None:
        for raw in stream:
            try:
                msg = json.loads(raw)
            except ValueError:
                print(f"stdin: not JSON, ignored: {raw[:200]!r}", file=sys.stderr)
                continue
            if isinstance(msg, dict) and msg.get("t") == "cancel":
                print("stdin: cancel requested", file=sys.stderr)
                self._event.set()
                return
            print(f"stdin: unknown message, ignored: {raw[:200]!r}", file=sys.stderr)

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise Cancelled
