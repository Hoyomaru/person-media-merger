"""2026-11-29: the by-person page moves one Explorer window beside it to the folder under the mouse. Only the latest
folder is opened: rows passed over while Explorer is still opening one are skipped."""
from __future__ import annotations

import threading

from pmm.lookup.explorer import Follower


class SlowExplorer:
    def __init__(self):
        self.went: list[str] = []
        self.release = threading.Event()
        self.started = threading.Event()
        self.done = threading.Event()

    def go(self, path: str) -> None:
        self.went.append(path)
        self.started.set()
        self.release.wait(5)
        if len(self.went) >= 2:
            self.done.set()


def test_only_the_latest_folder_is_opened():
    ex = SlowExplorer()
    f = Follower(lambda: ex)
    try:
        f.follow("a")
        assert ex.started.wait(5)
        f.follow("b")
        f.follow("c")
        ex.release.set()
        assert ex.done.wait(5)
    finally:
        f.close()
    assert ex.went == ["a", "c"]


def test_an_error_does_not_stop_it():
    went, done = [], threading.Event()

    class Broken:
        def go(self, path):
            went.append(path)
            if path == "x":
                raise RuntimeError("closed")
            done.set()

    f = Follower(Broken)
    try:
        f.follow("x")
        f.follow("y")
        assert done.wait(5)
    finally:
        f.close()
    assert went[-1] == "y"


def test_a_drive_letter_is_asked_again_after_a_while(monkeypatch):
    """The window runs for hours: a drive remapped meanwhile must not keep giving the old share's paths."""
    import pmm.lookup.explorer as ex

    monkeypatch.setattr(ex, "_UNC", {})
    shares = {"Z:": r"\nas\old"}
    asked: list[str] = []
    monkeypatch.setattr(ex, "_ask_unc", lambda d: asked.append(d) or shares.get(d))
    clock = [100.0]
    monkeypatch.setattr(ex.time, "monotonic", lambda: clock[0])
    assert ex.unc_of(r"Z:\Pre\a.jpg") == r"\nas\old\Pre\a.jpg"
    assert ex.unc_of(r"z:\Pre\b.jpg") == r"\nas\old\Pre\b.jpg"
    assert asked == ["Z:"]  # kept between the paths of one tick
    shares["Z:"] = r"\nas\new"
    clock[0] += ex.UNC_TTL_S + 1
    assert ex.unc_of(r"Z:\Pre\a.jpg") == r"\nas\new\Pre\a.jpg"
    assert asked == ["Z:", "Z:"]


def test_local_drives_and_unc_paths_stay_as_they_are(monkeypatch):
    import pmm.lookup.explorer as ex

    monkeypatch.setattr(ex, "_UNC", {})
    monkeypatch.setattr(ex, "_ask_unc", lambda d: None)
    assert ex.unc_of(r"C:\x\a.jpg") == r"C:\x\a.jpg"
    assert ex.unc_of(r"\nas\media\a.jpg") == r"\nas\media\a.jpg"
