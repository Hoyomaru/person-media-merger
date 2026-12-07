"""The one loop that names a file in its folder and moves it there (a batch run and an undo both use it):
list the folder once (FolderNames) -> pick a free name (a sidecar keeps its exact name or stays out) -> record
the target BEFORE the mover runs -> move_no_replace -> on EXISTS pick again. What is recorded, and what each
outcome writes, the caller passes in; this module never writes the journal itself."""
from __future__ import annotations

import os
from collections.abc import Callable

from pmm.fs.naming import MAX_NAME_BYTES, name_key, pick_free_name_keys, utf8_len
from pmm.fs.winmove import MoveResult
from pmm.move.names import FolderNames

Mover = Callable[[str, str], tuple[MoveResult, int]]
NAME_RETRIES = 100


def place(
    src: str,
    folder: str,
    wanted: str,
    *,
    sidecar: bool,
    names: FolderNames,
    mover: Mover,
    skip: Callable[[str], str],
    record: Callable[[str], None],
    ok: Callable[[], str],
    not_moved: Callable[[str], None],
    failed: Callable[[str, object], str],
    list_failed: Callable[[OSError], str],
) -> str:
    """Move src into folder under `wanted` (or the next free name; a sidecar: exactly `wanted`, or skipped).
    skip(reason) records a skip and returns the reason. record(target) writes the target before the move.
    ok() records the success and returns its word. not_moved(why) is told that nothing moved ("exists" or
    "cross_device"). failed(target, code) lets the disk decide after a failed or raising mover. list_failed(e):
    the folder could not be listed (return a skip reason, or raise to stop)."""
    for _ in range(NAME_RETRIES):
        try:
            taken = names.taken(folder)
        except OSError as e:
            return list_failed(e)
        if sidecar:
            if utf8_len(wanted) > MAX_NAME_BYTES:
                return skip("name_too_long")
            if name_key(wanted) in taken:
                return skip("sidecar_name_taken")
            name = wanted
        else:
            name = pick_free_name_keys(wanted, taken)
            if name is None:
                return skip("name_too_long")
        target = os.path.join(folder, name)
        record(target)  # BEFORE the mover runs
        try:
            result, code = mover(src, target)
        except OSError as e:
            names.forget(folder); names.forget(os.path.dirname(src))
            return failed(target, e.errno)
        if result is MoveResult.OK:
            word = ok()
            names.moved(src, target)
            return word
        names.forget(folder); names.forget(os.path.dirname(src))  # not the plain outcome: both are read again
        if result is MoveResult.EXISTS:
            not_moved("exists")
            if sidecar:
                return skip("sidecar_name_taken")
            continue
        if result is MoveResult.CROSS_DEVICE:
            not_moved("cross_device")
            return skip("cross_device")
        return failed(target, code)
    return skip("name_exists_retry")
