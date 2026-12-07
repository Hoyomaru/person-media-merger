"""Names in the new structure: person folders P00153_memo, combination folders P00153+P00287 / G00012, category
names typed by the owner. Bad names are refused when typed, never silently rewritten."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

from pmm.fs.naming import MAX_NAME_BYTES, utf8_len

_BAD_CHARS = set('\\/:*?"<>|')
_ONLY_NUMBERS_OR_SIGNS = re.compile(r"[\d\W_]+")
_SUFFIXES = (re.compile(r"_\d+$"), re.compile(r"\s*[(（]\d+[)）]$"), re.compile(r"\s+-\s+(コピー|Copy)$", re.I))


def name_problem(name: str) -> str | None:
    """Why `name` cannot be a folder name, in words for the owner; None when it can."""
    if not name:
        return "名前が空です"
    bad = sorted({c for c in name if c in _BAD_CHARS})
    if bad:
        return "使えない文字があります: " + " ".join(bad)
    if any(ord(c) < 32 for c in name):
        return "改行などの見えない文字があります"
    if name[-1] in " .":
        return "名前の最後に空白やピリオドは使えません"
    if utf8_len(name) > MAX_NAME_BYTES:
        return f"名前が長すぎます（{utf8_len(name)} バイト。{MAX_NAME_BYTES} バイトまで、日本語で約85文字）"
    return None


def _fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def person_folder_name(number: int, memo: str, tags: Sequence[str] = ()) -> str:
    """P00153_memo_tag1_tag2 (P00153_tag1_tag2 without a memo, P00153 with neither). A tag already in the memo
    (substring, ignoring case and NFC/NFD) is left out; tags are dropped from the end until the name fits in 255
    bytes. The memo is never cut: a name too long without tags is a ValueError."""
    name = f"P{number:05d}_{memo}" if memo else f"P{number:05d}"
    if utf8_len(name) > MAX_NAME_BYTES:
        raise ValueError("person folder name longer than 255 bytes")
    folded = _fold(memo)
    kept = [t for t in tags if t and _fold(t) not in folded]
    while kept and utf8_len("_".join([name, *kept])) > MAX_NAME_BYTES:
        kept.pop()
    return "_".join([name, *kept])


def combo_folder_name(numbers: list[int], g_number: int | None) -> str:
    """Two people: P{small}+P{large}. Three or more: G{g_number}."""
    nums = sorted(numbers)
    if len(nums) == 2:
        return f"P{nums[0]:05d}+P{nums[1]:05d}"
    if g_number is None:
        raise ValueError("a group of three or more needs its G number")
    return f"G{g_number:05d}"


def memo_default(folder_names: list[tuple[str, int]]) -> str:
    """The name of the folder holding most of the person's files, skipping names of only digits or signs."""
    usable = [(n, c) for n, c in folder_names if n and not _ONLY_NUMBERS_OR_SIGNS.fullmatch(n)]
    if not usable:
        return ""
    return max(usable, key=lambda nc: nc[1])[0]


def suffix_candidates(memo: str) -> list[str]:
    """The memo without a copy-like ending (_2, (1), （1）, - コピー, - Copy); empty when none is there."""
    out = []
    for rx in _SUFFIXES:
        cut = rx.sub("", memo).rstrip()
        if cut and cut != memo and cut not in out:
            out.append(cut)
    return out
