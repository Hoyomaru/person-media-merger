"""Keep suggestion for a duplicate group (a suggestion only; the user can change roles).

Order:
1. The most real detail (dup.detail.effective_pixels: an enlarged copy counts at the size it was enlarged
   from). Members within EFFECTIVE_TIE of the best count as equal.
2. Among those, a video whose bit rate is a clear outlier of the collection (dup.bitrate) is left out, as
   long as a normal one remains.
3. Then the most data per pixel (size / its own pixel count; per second for videos): the least compressed.
   For files of the same size in pixels this is simply the larger file, as before; an enlarged copy has few
   bytes per pixel and loses to its original. A bit rate that is high but not an outlier cannot be told from
   better quality and wins; the review page lets the user change it.
4. Then root kind (person > genre > unsorted), then the older mtime, then the lower id.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from pmm.dup.detail import effective_pixels

_KIND_RANK = {"person": 0, "genre": 1, "unsorted": 2}
EFFECTIVE_TIE = 0.85  # effective pixels within this share of the best count as the same resolution


def _get(m: Any, key: str) -> Any:
    if isinstance(m, Mapping) or hasattr(m, "keys"):
        try:
            return m[key]
        except (KeyError, IndexError):
            return None
    return getattr(m, key, None)


def suggest_keep(members: Sequence[Any], roots: Mapping[str, Any], outliers: Collection[int] = ()) -> int:
    """Id of the member to keep (see the module docstring). `members` are rows/dicts/objects with id, width,
    height, size, root, mtime_ns and optionally duration, detail_q, fp, detail_fp; `roots` maps root name ->
    Root; `outliers` are ids with an abnormally high bit rate."""
    if not members:
        raise ValueError("suggest_keep needs at least one member")
    eff = effective_pixels(members)
    best = max(eff.values())
    cands = [m for m in members if eff[_get(m, "id")] >= EFFECTIVE_TIE * best]
    cands = [m for m in cands if _get(m, "id") not in outliers] or cands
    def key(m: Any):
        px = (_get(m, "width") or 0) * (_get(m, "height") or 0)
        size = _get(m, "size") or 0
        seconds = _get(m, "duration") or 0
        if seconds and seconds > 0:
            size /= seconds  # videos: per second, so a slightly longer copy does not win on length
        density = size / px if px else float(size)
        root = roots.get(_get(m, "root"))
        rank = _KIND_RANK.get(getattr(root, "kind", None), len(_KIND_RANK))
        return (-density, rank, _get(m, "mtime_ns") or 0, _get(m, "id"))

    return _get(min(cands, key=key), "id")


def explain_keep(members: Sequence[Any], roots: Mapping[str, Any], outliers: Collection[int] = ()) -> str:
    """One short Japanese sentence on why suggest_keep picks its member, following the same steps."""
    if len(members) < 2:
        return ""
    keep = suggest_keep(members, roots, outliers)
    eff = effective_pixels(members)
    best = max(eff.values())
    nominal = {_get(m, "id"): (_get(m, "width") or 0) * (_get(m, "height") or 0) for m in members}
    enlarged = any(eff[i] < nominal[i] for i in eff)
    tied = [m for m in members if eff[_get(m, "id")] >= EFFECTIVE_TIE * best]
    if len(tied) == 1:
        return "実質の解像度が最も高い" + ("（引き伸ばしたコピーは元の解像度で比べています）" if enlarged else "")
    notes = []
    if any(_get(m, "id") in outliers for m in tied) and any(_get(m, "id") not in outliers for m in tied):
        notes.append("ビットレートが異常に高いものを除き")
    sizes = {(_get(m, "width"), _get(m, "height"), _get(m, "size")) for m in tied}
    if len(sizes) == 1:
        return _explain_same_content(tied, keep, roots)
    notes.append("同じ解像度の中で、1画素あたりのデータ量が最も多い（圧縮が弱い）")
    return "、".join(notes) + ("。引き伸ばしたコピーは元の解像度で比べています" if enlarged else "")


_KIND_LABEL = {"person": "人物", "genre": "ジャンル別", "unsorted": "未整理"}


def _explain_same_content(tied: Sequence[Any], keep: int, roots: Mapping[str, Any]) -> str:
    """Copies with the same size and resolution: name the one step that decided (place, then age)."""
    def rank(m: Any) -> int:
        return _KIND_RANK.get(getattr(roots.get(_get(m, "root")), "kind", None), len(_KIND_RANK))

    k = next(m for m in tied if _get(m, "id") == keep)
    others = [m for m in tied if _get(m, "id") != keep]
    if all(rank(k) < rank(m) for m in others):
        kind = _KIND_LABEL.get(getattr(roots.get(_get(k, "root")), "kind", None), "")
        return f"中身が同じです。置き場所が「{kind}」のものを残します（人物 → ジャンル別 → 未整理 の順に優先）"
    same_place = [m for m in others if rank(m) == rank(k)]
    if all((_get(k, "mtime_ns") or 0) < (_get(m, "mtime_ns") or 0) for m in same_place):
        return "中身も置き場所の種類も同じです。更新日時がいちばん古いものを残します"
    return "中身も置き場所の種類も更新日時も同じです。どれを残しても変わりません"
