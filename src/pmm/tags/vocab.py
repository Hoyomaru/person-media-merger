"""The tag vocabulary: the built-in words, with the owner's file laid over them.

A bad vocabulary is a settings error (ValueError, like pmm.config), reported in words for the owner.
"""
from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass
from importlib import resources
from typing import Any, Literal

from pmm.structure.names import name_problem

_ID_RE = re.compile(r"^[a-z0-9_]+$")
_TAG_KEYS = {"id", "name", "kind", "group", "prompts", "threshold", "in_name", "enabled"}
_GROUP_KEYS = {"name", "exclusive"}


@dataclass(frozen=True)
class Tag:
    id: str
    name: str
    kind: Literal["look", "scene"]
    group: str
    prompts: tuple[str, ...]
    threshold: float | None  # None = the [tags] threshold
    in_name: bool


@dataclass(frozen=True)
class Vocab:
    tags: tuple[Tag, ...]
    exclusive: frozenset[str]  # names of the exclusive groups

    def fingerprint(self) -> str:
        """Changes when what the model is asked changes (ids, prompts, thresholds, in_name, exclusive groups),
        not when only a display name or group label changes."""
        h = hashlib.blake2b(digest_size=16)
        for t in self.tags:
            h.update(repr((t.id, t.prompts, t.threshold, t.in_name)).encode("utf-8"))
        h.update(repr(sorted(self.exclusive)).encode("utf-8"))
        return h.hexdigest()


def _read(text: str, where: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"語彙ファイル {where} を読めません: {e}") from e


def _entries(data: dict[str, Any], key: str, allowed: set[str], where: str) -> list[dict[str, Any]]:
    items = data.get(key, [])
    unknown_top = set(data) - {"tag", "group"}
    if unknown_top:
        raise ValueError(f"語彙ファイル {where}: 知らない項目 {sorted(unknown_top)}")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError(f"語彙ファイル {where}: [[{key}]] の形が違います")
    for i in items:
        bad = set(i) - allowed
        if bad:
            raise ValueError(f"語彙ファイル {where}: [[{key}]] に知らない項目 {sorted(bad)}")
    return items


def load_vocab(vocab_file: str) -> Vocab:
    """The built-in vocabulary, with the owner's file (if any) laid over it: the same id overrides only the keys
    written, enabled = false takes a tag out (an unknown id is ignored), a new id adds a tag."""
    default = resources.files("pmm.tags").joinpath("vocab_default.toml").read_text(encoding="utf-8")
    sources = [("(built-in)", _read(default, "(built-in)"))]
    if vocab_file:
        try:
            with open(vocab_file, encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            raise ValueError(f"語彙ファイル {vocab_file} を開けません: {e}") from e
        sources.append((vocab_file, _read(text, vocab_file)))

    merged: dict[str, dict[str, Any]] = {}  # insertion order = display order
    exclusive: dict[str, bool] = {}
    for where, data in sources:
        for g in _entries(data, "group", _GROUP_KEYS, where):
            if not isinstance(g.get("name"), str) or not g["name"]:
                raise ValueError(f"語彙ファイル {where}: [[group]] に name が要ります")
            if not isinstance(g.get("exclusive", False), bool):
                raise ValueError(f"語彙ファイル {where}: group {g['name']!r} の exclusive は true か false です")
            exclusive[g["name"]] = g.get("exclusive", False)
        for t in _entries(data, "tag", _TAG_KEYS, where):
            tid = t.get("id")
            if not isinstance(tid, str) or not _ID_RE.match(tid):
                raise ValueError(f"語彙ファイル {where}: id は英小文字・数字・_ だけです: {tid!r}")
            if not isinstance(t.get("enabled", True), bool):
                raise ValueError(f"語彙ファイル {where}: {tid} の enabled は true か false です")
            if t.get("enabled", True) is False:
                merged.pop(tid, None)
                continue
            merged.setdefault(tid, {}).update({k: v for k, v in t.items() if k != "enabled"})

    tags = tuple(_make_tag(tid, raw) for tid, raw in merged.items())
    seen: dict[str, str] = {}
    for t in tags:
        if t.name in seen:
            raise ValueError(f"語彙: 表示名 {t.name!r} が {seen[t.name]} と {t.id} で重なっています")
        seen[t.name] = t.id
    return Vocab(tags=tags, exclusive=frozenset(n for n, on in exclusive.items() if on))


def _make_tag(tid: str, raw: dict[str, Any]) -> Tag:
    missing = [k for k in ("name", "kind", "group", "prompts") if k not in raw]
    if missing:
        raise ValueError(f"語彙: {tid} に {missing} が要ります")
    name, kind, group, prompts = raw["name"], raw["kind"], raw["group"], raw["prompts"]
    if not isinstance(name, str) or (problem := name_problem(name)) is not None or "_" in name:
        why = "名前に _ は使えません" if isinstance(name, str) and "_" in name else problem
        raise ValueError(f"語彙: {tid} の表示名 {name!r} は使えません（{why}）")
    if kind not in ("look", "scene"):
        raise ValueError(f"語彙: {tid} の kind は look か scene です: {kind!r}")
    if not isinstance(group, str) or not group:
        raise ValueError(f"語彙: {tid} の group が空です")
    if not isinstance(prompts, list) or not prompts or not all(isinstance(p, str) and p.strip() for p in prompts):
        raise ValueError(f"語彙: {tid} の prompts は空でない文の並びにしてください")
    threshold = raw.get("threshold")
    if threshold is not None and (
        isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold < 1
    ):
        raise ValueError(f"語彙: {tid} の threshold は 0 より大きく 1 より小さくしてください: {threshold!r}")
    in_name = raw.get("in_name", kind == "look")
    if not isinstance(in_name, bool):
        raise ValueError(f"語彙: {tid} の in_name は true か false です")
    if kind == "scene" and in_name:
        raise ValueError(f"語彙: 場面のタグ {tid} は名前に入れられません（in_name = true は使えません）")
    return Tag(tid, name, kind, group, tuple(prompts), None if threshold is None else float(threshold), in_name)
