"""The names in the folders one batch run moves files into, read once per folder and run.

Listing a destination folder before every file made a run read O(N^2) names over SMB (a person folder takes
thousands of files). The run keeps each folder's names (as name_key()s) instead and updates them as its own
moves succeed. Nothing is less safe for it: the mover never replaces a file, so a name another program took
meanwhile comes back as EXISTS, and the caller forgets the folder and reads it again before picking anew.
"""
from __future__ import annotations

import ntpath
import os

from pmm.fs.naming import name_key


def _key(folder: str) -> str:
    return ntpath.normcase(ntpath.normpath(folder))


class FolderNames:
    def __init__(self) -> None:
        self._taken: dict[str, set[str]] = {}

    def taken(self, folder: str) -> set[str]:
        """The folder's names as name_key()s; os.listdir's OSError is the caller's to handle, as before."""
        k = _key(folder)
        if k not in self._taken:
            self._taken[k] = {name_key(n) for n in os.listdir(folder)}
        return self._taken[k]

    def forget(self, folder: str) -> None:
        """After a move whose outcome on the disk is not the plain one: read the folder again next time."""
        self._taken.pop(_key(folder), None)

    def moved(self, src: str, dst: str) -> None:
        """A move of this run succeeded: its name left src's folder and is taken in dst's."""
        names = self._taken.get(_key(os.path.dirname(src)))
        if names is not None:
            names.discard(name_key(os.path.basename(src)))
        names = self._taken.get(_key(os.path.dirname(dst)))
        if names is not None:
            names.add(name_key(os.path.basename(dst)))
