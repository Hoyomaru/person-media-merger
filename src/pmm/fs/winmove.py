"""The only primitive that moves files on the NAS: MoveFileExW with flags=0.

Flags are exactly 0: no MOVEFILE_REPLACE_EXISTING (never overwrite) and no
MOVEFILE_COPY_ALLOWED (never fall back to copy+delete across devices).
"""

from __future__ import annotations

import ctypes
import enum
import os
from ctypes import wintypes

_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_NOT_SAME_DEVICE = 17
_ERROR_FILE_EXISTS = 80
_ERROR_ALREADY_EXISTS = 183

_LONG_PATH_THRESHOLD = 260  # prefix when len(path) >= 260 (i.e. > 259)
_EXT_PREFIX = "\\\\?\\"
_DEV_PREFIX = "\\\\.\\"
_UNC_PREFIX = "\\\\?\\UNC\\"


class MoveResult(enum.Enum):
    OK = "ok"
    EXISTS = "exists"
    CROSS_DEVICE = "cross_device"
    NOT_FOUND = "not_found"
    OTHER = "other"


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_MoveFileExW = _kernel32.MoveFileExW
_MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
_MoveFileExW.restype = wintypes.BOOL


def _extended_path(path: str) -> str:
    """Add the extended-length prefix (UNC form for shares) to long absolute paths."""
    if path.startswith(_EXT_PREFIX) or path.startswith(_DEV_PREFIX):
        return path
    full = os.path.abspath(path).replace("/", "\\")
    if len(full) < _LONG_PATH_THRESHOLD:
        return path
    if full.startswith("\\\\"):
        return _UNC_PREFIX + full[2:]
    if len(full) >= 3 and full[1] == ":" and full[2] == "\\":
        return _EXT_PREFIX + full
    return path


def _classify(code: int) -> MoveResult:
    if code in (_ERROR_FILE_EXISTS, _ERROR_ALREADY_EXISTS):
        return MoveResult.EXISTS
    if code == _ERROR_NOT_SAME_DEVICE:
        return MoveResult.CROSS_DEVICE
    if code in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
        return MoveResult.NOT_FOUND
    return MoveResult.OTHER


def move_no_replace(src: str, dst: str) -> tuple[MoveResult, int]:
    """Move src to dst; fail (never overwrite) if dst exists. Returns (result, win error)."""
    if _MoveFileExW(_extended_path(src), _extended_path(dst), 0):
        return MoveResult.OK, 0
    code = ctypes.get_last_error()
    return _classify(code), code
