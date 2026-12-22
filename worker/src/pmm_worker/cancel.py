"""Cancelling (design doc 4.2): the Rust side writes {"t":"cancel"} as one line on stdin. A command calls `check()` at
each file boundary and stops there; what it wrote before stays. (If the worker does not stop within 10 s, the Rust side
ends the process tree.)"""

import json
import os
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from typing import BinaryIO

from pmm_worker.errors import Cancelled

POLL_S = 0.1
_FILE_TYPE_PIPE = 3


def _stdin_pipe_lines(fd: int) -> Iterator[bytes] | None:
    """The lines of stdin when it is a pipe on Windows (as the app starts the worker), read without a blocking read;
    None otherwise. A read waiting on the stdin pipe blocks every other call on that handle, and a DLL that looks at
    stdin while it loads (scipy's Fortran runtime does) would then wait for the app's next line forever. So wait with
    PeekNamedPipe and read only what is already there."""
    if sys.platform != "win32":
        return None
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    kernel32.GetFileType.restype = wintypes.DWORD
    peek = kernel32.PeekNamedPipe
    peek.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    peek.restype = wintypes.BOOL
    try:
        handle = msvcrt.get_osfhandle(fd)
    except OSError:
        return None
    if kernel32.GetFileType(handle) != _FILE_TYPE_PIPE:
        return None

    def lines() -> Iterator[bytes]:
        buf = b""
        avail = wintypes.DWORD()
        while peek(handle, None, 0, None, ctypes.byref(avail), None):  # False: the app closed its end
            if avail.value == 0:
                time.sleep(POLL_S)
                continue
            chunk = os.read(fd, avail.value)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield line + b"\n"
        if buf:
            yield buf

    return lines()


def stdin_lines() -> Iterable[bytes]:
    """The lines the app writes on stdin, read as _stdin_pipe_lines says when stdin is a pipe."""
    return _stdin_pipe_lines(sys.stdin.fileno()) or sys.stdin.buffer


class CancelWatch:
    def __init__(self, stream: BinaryIO | None = None):
        self._stream = stream
        self._event = threading.Event()

    def start(self) -> None:
        stream: Iterable[bytes] | None = self._stream
        if stream is None:
            stream = stdin_lines()
        threading.Thread(target=self._read, args=(stream,), name="cancel-watch", daemon=True).start()

    def _read(self, stream: Iterable[bytes]) -> None:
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
