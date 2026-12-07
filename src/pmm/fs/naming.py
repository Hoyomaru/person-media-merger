"""Name normalization and collision-free naming (UTF-8 byte limits, NFC/case-insensitive)."""

import itertools
import unicodedata
from collections.abc import Iterable, Iterator

MAX_NAME_BYTES = 255


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def utf8_len(name: str) -> int:
    return len(name.encode("utf-8", "surrogatepass"))


def _split_ext(name: str) -> tuple[str, str]:
    i = name.rfind(".")
    if i <= 0:
        return name, ""
    return name[:i], name[i:]


def candidate_names(name: str) -> Iterator[str]:
    yield name
    stem, ext = _split_ext(name)
    for n in itertools.count(2):
        yield f"{stem} ({n}){ext}"


def pick_free_name(name: str, existing: Iterable[str], limit: int = 100) -> str | None:
    return pick_free_name_keys(name, {name_key(e) for e in existing}, limit)


def pick_free_name_keys(name: str, taken: set[str], limit: int = 100) -> str | None:
    """pick_free_name with the folder's names already as name_key()s (FolderNames keeps them so)."""
    for cand in itertools.islice(candidate_names(name), limit):
        if utf8_len(cand) <= MAX_NAME_BYTES and name_key(cand) not in taken:
            return cand
    return None


def fit_memo(prefix: str, memo: str, max_bytes: int = MAX_NAME_BYTES) -> str | None:
    if utf8_len(prefix) > max_bytes:
        return None
    while memo:
        full = f"{prefix}_{memo}"
        if utf8_len(full) <= max_bytes:
            return full
        memo = memo[:-1]
    return prefix
