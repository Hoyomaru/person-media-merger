"""Reading the front Explorer window (spec 2026-11-23-pre-lookup 5.2): its folder and selection, as UNC paths.

Windows only (pywin32). Only what Explorer already shows is read: no folder of the NAS is listed here."""
from __future__ import annotations

import ctypes
import logging
import threading
import time
from typing import Protocol

log = logging.getLogger(__name__)

EXPLORER_CLASS = "CabinetWClass"
MAX_SELECTED = 500  # a bigger selection (Ctrl+A in a big folder) is judged as the folder: reading it every tick is slow
UNC_TTL_S = 30.0  # a drive letter's share is asked again after this: the window runs for hours, drives get remapped
_UNC: dict[str, tuple[str | None, float]] = {}  # drive letter -> (its UNC share or None for a local drive, when asked)


class Explorer(Protocol):
    def current(self) -> tuple[str | None, list[str]] | None:
        """(the open folder's UNC path or None for a place without one, the selected items' UNC paths), or None
        when the front window is not an Explorer window."""

    def navigate(self, path: str) -> None:
        """Open `path` in the Explorer window last read."""


def _ask_unc(drive: str) -> str | None:
    """The UNC share a drive letter (Z:) is mapped to, or None for a local drive."""
    buf = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_ulong(len(buf))
    ok = ctypes.windll.mpr.WNetGetConnectionW(drive, buf, ctypes.byref(size)) == 0
    return buf.value.rstrip("\\") if ok else None


def unc_of(path: str) -> str:
    """A path on a mapped drive letter (Z:\\...) as its UNC path; any other path as it is. The answer for a drive
    is kept for UNC_TTL_S (a tick reads up to MAX_SELECTED paths), then asked again."""
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        drive = path[:2].upper()
        now = time.monotonic()
        got = _UNC.get(drive)
        if got is None or now - got[1] > UNC_TTL_S:
            got = _UNC[drive] = (_ask_unc(drive), now)
        if got[0]:
            return got[0] + path[2:]
    return path


class ShellExplorer:
    """The front Explorer window through Shell.Application. With several tabs in one window, the tab whose folder
    name is the window title is taken (Explorer titles a window after its active tab)."""

    def __init__(self) -> None:
        import win32com.client

        self._shell = win32com.client.Dispatch("Shell.Application")
        self._last = None

    def _front(self):
        import win32gui

        fg = win32gui.GetForegroundWindow()
        if not fg or win32gui.GetClassName(fg) != EXPLORER_CLASS:
            return None
        title = win32gui.GetWindowText(fg)
        tabs = [w for w in self._shell.Windows() if _hwnd(w) == fg]
        if not tabs:
            return None
        named = [w for w in tabs if title.startswith(str(w.LocationName))]
        return (named or tabs)[0]

    def current(self) -> tuple[str | None, list[str]] | None:
        try:
            w = self._front()
            if w is None:
                return None
            self._last = w
            folder = str(w.Document.Folder.Self.Path)
            items = w.Document.SelectedItems()
            selected = [] if items.Count > MAX_SELECTED else [unc_of(str(i.Path)) for i in items]
        except Exception:  # noqa: BLE001 - a window closing or changing while it is read (pywintypes.com_error)
            return None
        if not folder or folder.startswith("::"):
            return None, []
        return unc_of(folder), [s for s in selected if s and not s.startswith("::")]

    def navigate(self, path: str) -> None:
        if self._last is not None:
            try:
                self._last.Navigate2(path)
            except Exception:  # noqa: BLE001, S110 - the window was closed meanwhile
                pass


def _hwnd(w) -> int:
    try:
        return int(w.HWND)
    except Exception:  # noqa: BLE001 - an Internet Explorer leftover or a closing window
        return 0


class Follower:
    """Moves one Explorer window to the folder last asked for (the by-person page's 「横のエクスプローラーで追う」,
    2026-11-29). One thread owns the window (COM wants that); asks that come while it is still opening a folder
    replace each other, so passing the mouse over many rows opens only the last one. `make` builds, on that thread,
    the thing that goes there (`go(path)`): ShellFollow, or a fake in tests."""

    def __init__(self, make) -> None:
        self._make = make
        self._want: str | None = None
        self._cond = threading.Condition()
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="explorer-follow", daemon=True)

    @property
    def started(self) -> bool:
        return self._thread.is_alive() or self._thread.ident is not None

    def follow(self, path: str) -> None:
        with self._cond:
            self._want = path
            if not self.started:  # made with the review app; the thread waits for the first ask
                self._thread.start()
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify()
        if self.started:
            self._thread.join(5)

    def _run(self) -> None:
        explorer = None
        while True:
            with self._cond:
                while self._want is None and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                path, self._want = self._want, None
            try:
                if explorer is None:
                    explorer = self._make()
                explorer.go(path)
            except Exception:
                log.debug("explorer follow %s failed", path, exc_info=True)


class ShellFollow:
    """The Explorer window the follower drives: the one it opened itself, never another of the owner's. Opened on
    the first ask (explorer.exe <folder>) and again when the owner closed it. Built and used on one thread."""

    def __init__(self) -> None:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        self._shell = win32com.client.Dispatch("Shell.Application")
        self._win = None

    def go(self, path: str) -> None:
        import os

        if not os.path.isdir(path):  # moved away since the page was made: explorer.exe would open Documents
            return
        if self._win is not None and _alive(self._win):
            try:
                self._win.Navigate2(path)
                return
            except Exception:  # noqa: BLE001 - closed between the check and the move
                self._win = None
        self._win = self._open(path)

    def _open(self, path: str):
        import subprocess
        import time

        before = {id_of(w) for w in self._windows()}
        subprocess.Popen(["explorer.exe", path])
        want = _norm(path)
        for _ in range(50):  # up to 5 s for the window to appear
            time.sleep(0.1)
            for w in self._windows():
                if id_of(w) not in before and _norm(_folder(w)) == want:
                    return w
        return None

    def _windows(self) -> list:
        try:
            return [w for w in self._shell.Windows() if _hwnd(w)]
        except Exception:  # noqa: BLE001
            return []


def id_of(w) -> tuple[int, str]:
    try:
        return _hwnd(w), str(w.LocationURL)
    except Exception:  # noqa: BLE001
        return 0, ""


def _folder(w) -> str:
    try:
        return str(w.Document.Folder.Self.Path)
    except Exception:  # noqa: BLE001
        return ""


def _norm(path: str) -> str:
    return unc_of(path).replace("/", "\\").rstrip("\\").lower()


def _alive(w) -> bool:
    return _hwnd(w) != 0 and bool(_folder(w))
