"""Folders the pages may hand to Explorer: only inside an unsorted or person root, and only folders."""
from __future__ import annotations

import ntpath
import os
import subprocess


def open_in_explorer(path: str) -> None:
    """The default of app.state.open_folder (tests put a recorder there)."""
    subprocess.Popen(["explorer.exe", path])


def inside(settings, path: str) -> bool:
    p = ntpath.normcase(ntpath.normpath(path))
    for r in settings.roots:
        if r.kind not in ("unsorted", "person"):
            continue
        base = ntpath.normcase(ntpath.normpath(r.path))
        if p == base or p.startswith(base.rstrip("\\") + "\\"):
            return True
    return False


def folder_to_open(settings, path: str) -> str | None:
    """The folder to hand to Explorer: inside an unsorted or person root AND a folder, normalized; else None.
    A file there (a .lnk, a .bat) would be launched by explorer.exe (2026-12-03)."""
    if not path or not inside(settings, path):
        return None
    p = ntpath.normpath(path)
    return p if os.path.isdir(p) else None
