"""The one next step, shared by the menu's 「おすすめ」 and the home page (spec 2026-11-23-next-step 5.1, reordered
for the owner's flow of 2026-11-27: spec 2026-11-27-current-flow). Pure: the callers count, this decides. Counts and
words only, never a name.

The rows are looked at in order and the first that applies is the next step (no 「あとで」: the owner's choice):
every Pre file goes to the person root first (the lookup window), then the people are joined, and only then are the
duplicates decided and set aside (a retreated file stops counting as a face of its person). The new structure's
steps come only when [people] target_dir is set (`structure`). 「残りの未定を人物不明へ」 comes only when nothing is
asked in B any more; a Pre count of None means "not counted" (the menu's light read).
"""
from __future__ import annotations

from dataclasses import dataclass

STAGES = ("準備", "Pre を人物別へ", "統合", "重複を決める", "重複を退避", "新しい構成")
PROGRESS = ("Pre を人物別へ", "統合", "重複を決める", "重複を退避")
STRUCTURE = "新しい構成"
REST_URL = "/moves/preview?kind=person_move&unknown=1"
RETREAT_URL = "/moves/preview?kind=dup_retreat"


@dataclass(frozen=True)
class Counts:
    moves_unfinished: int = 0
    db_missing: bool = False
    files: int = 0
    pending: int = 0
    dups_search_due: bool = False  # analysed since the last duplicate search
    people_due: bool = False  # analysed since the last people run
    pre_due: str | None = None  # None, "none" (never run), "old" (a v15 run), "stale" (older than analysis / people)
    lookup_due: str | None = None  # None, "none" (never run), "stale" (older than analysis / people)
    pre_files: int = 0  # photos and videos still in the Pre roots
    structure: bool = False  # [people] target_dir is set: the new structure's steps apply
    people_open: int = 0
    people_lane: str | None = None  # first people lane with items
    pre_groups: int | None = None  # open questions of /pre
    pre_faceless: int | None = None  # folders /pre/faceless asks
    pre_main: int | None = None  # /pre/main candidates
    pre_scene: int | None = None  # /pre/scene questions
    pre_match: int | None = None  # Pre people /pre/match asks
    pre_undecided: int = 0  # undecided Pre lumps (the menu's light sign of Pre work)
    dups_open: int = 0
    dups_lane: str | None = None  # lane of /dups with the most groups
    tags_due: str | None = None  # None or the tags state word, only when the model is present
    uncategorized: int = 0  # persons without a number or a category, new Pre people included
    main_pending: int = 0  # files of the person roots whose main people are still to be checked (/structure/main)
    dups_unmoved: int = 0
    person_to_move: int = 0  # files whose lump goes to a person or combination, not moved yet
    rest_ready: int | None = None  # lumps 「残りの未定を人物不明へ」 would send now
    unknown_to_move: int = 0  # files answered "unknown", not moved yet


@dataclass(frozen=True)
class Step:
    stage: str  # one of STAGES, or "" (nothing to do)
    kind: str  # "menu" | "screen" | "none"
    target: str  # a menu command or a URL
    why: str  # one sentence, counts only


@dataclass(frozen=True)
class StageRow:
    stage: str
    state: str  # "済み" | "いまここ" | "まだ"
    detail: str
    url: str


PRE_SCREENS = (("pre_groups", "/pre", "Pre のまとまり", "問"), ("pre_faceless", "/pre/faceless", "Pre の顔なし", "フォルダ"),
               ("pre_main", "/pre/main", "Pre の主な人物", "件"), ("pre_scene", "/pre/scene", "Pre のシーン", "件"))
LOOKUP_DUE = {"none": "人物さがしをまだ作っていません",
              "stale": "解析や人物の候補の作り直しのあとに、人物さがしを作り直していません"}


TAGS_WHY = {"未計算": "特徴タグをまだ付けていません", "古い": "特徴タグが人物を作り直す前のものです",
            "語彙が変わった": "タグの一覧が変わりました"}
# the screens a step can point at, by their name in the app's left list
SCREENS = {"/moves": "履歴", "/structure": "割り当て", "/structure/main": "主な人物", RETREAT_URL: "移動",
           "/moves/preview?kind=person_move": "人物の移動", REST_URL: "人物不明へ移す・残りの未定", "/": "ホーム",
           "/moves/retreated": "退避したもの", "/lumps": "見る・直す"}
DONE_WHY = "今やることはありません。ファイルを足したらメニューで『追加分をまとめて取り込む』を選んでください"


def screen_name(target: str) -> str:
    """The name of the screen a "screen" step points at ("人物" and "確認" for the people and duplicate lanes)."""
    if target.startswith("/people"):
        return "人物"
    if target.startswith("/dups"):
        return "確認"
    return SCREENS.get(target, "")


def _n(x: int) -> str:
    return f"{x:,}"


def _pre_known(c: Counts) -> bool:
    return all(getattr(c, k) is not None for k, *_ in PRE_SCREENS) and c.pre_match is not None


def _b_clear(c: Counts) -> bool:
    """Nothing is asked in B any more, as far as the counts are known."""
    return (c.people_open == 0 and c.dups_open == 0 and _pre_known(c)
            and not any(getattr(c, k) for k, *_ in PRE_SCREENS) and not c.pre_match)


def _structure_step(c: Counts) -> Step | None:
    """The new structure's steps (stage 1c and the lumps' move), in their old order."""
    if c.tags_due:
        return Step(STRUCTURE, "menu", "tags", TAGS_WHY.get(c.tags_due, "特徴タグを付け直すとよい状態です"))
    if c.uncategorized:
        return Step(STRUCTURE, "screen", "/structure", f"分類のない人物が {_n(c.uncategorized)} 人います（割り当て）")
    if c.main_pending:  # the person move refuses a category while its people have these left
        return Step(STRUCTURE, "screen", "/structure/main", f"主な人物の確認が {_n(c.main_pending)} 件残っています")
    if c.person_to_move:
        return Step(STRUCTURE, "screen", "/moves/preview?kind=person_move",
                    f"人物フォルダへまだ移していないファイルが {_n(c.person_to_move)} 件あります")
    if c.rest_ready and _b_clear(c):
        return Step(STRUCTURE, "screen", REST_URL, f"もう聞かれていない未定の塊が {_n(c.rest_ready)} あります（残りの未定を人物不明へ）")
    if c.unknown_to_move:
        return Step(STRUCTURE, "screen", REST_URL, f"人物不明へまだ移していないファイルが {_n(c.unknown_to_move)} 件あります")
    return None


def next_step(c: Counts) -> Step:
    if c.moves_unfinished:
        return Step("重複を退避", "screen", "/moves", f"途中で止まった移動が {_n(c.moves_unfinished)} 件あります（移動の履歴で続きを見られます）")
    if c.db_missing:  # no database, or no file read and none ever analysed
        return Step("準備", "menu", "scan", "まだファイルを読み込んでいません")
    if c.pending:
        return Step("準備", "menu", "analyze", f"未解析が {_n(c.pending)} 件あります")
    if c.people_due:
        return Step("準備", "menu", "people", "解析のあとに人物の候補を作り直していません")
    if c.lookup_due:
        return Step("準備", "menu", "lookup", LOOKUP_DUE[c.lookup_due])
    if c.pre_files:  # spec 2026-11-27-current-flow: every Pre file goes to the person root before anything else
        return Step("Pre を人物別へ", "menu", "watch",
                    f"Pre に写真・動画が {_n(c.pre_files)} 件残っています。人物さがしの窓で人物別へ移してください")
    if c.people_open:
        lane = c.people_lane or "pairs"
        return Step("統合", "screen", f"/people?lane={lane}", f"人物の提案の確認待ちが {_n(c.people_open)} 件あります")
    if c.dups_search_due:
        return Step("重複を決める", "menu", "dups", "解析のあとに重複探しをしていません")
    if c.dups_open:
        lane = c.dups_lane or "normal"
        return Step("重複を決める", "screen", f"/dups?lane={lane}", f"決まっていない重複が {_n(c.dups_open)} 組あります")
    if c.dups_unmoved:
        return Step("重複を退避", "screen", RETREAT_URL, f"よける移動がまだの重複が {_n(c.dups_unmoved)} 組あります")
    if c.structure:
        step = _structure_step(c)
        if step is not None:
            return step
    return Step("", "none", "", DONE_WHY)


def _rows(c: Counts) -> dict[str, tuple[list[str], bool, str]]:
    """Per stage: (detail parts, everything known and 0, first screen)."""
    move = [f"{label} {_n(n)}" for label, n in (("割り当て待ちの人物", c.uncategorized), ("主な人物の確認", c.main_pending),
                                                ("人物へ移すファイル", c.person_to_move), ("残りの未定", c.rest_ready or 0),
                                                ("人物不明へ移すファイル", c.unknown_to_move))
            if n]
    dups = ([f"{_n(c.dups_open)} 組"] if c.dups_open else []) + (["重複探しがまだ"] if c.dups_search_due else [])
    retreat = ([f"{_n(c.dups_unmoved)} 組"] if c.dups_unmoved else []) + (
        [f"止まった移動 {_n(c.moves_unfinished)}"] if c.moves_unfinished else [])
    return {
        "Pre を人物別へ": ([f"Pre に {_n(c.pre_files)} 件"] if c.pre_files else [], c.pre_files == 0, "/pre/by-person"),
        "統合": ([f"提案 {_n(c.people_open)} 件"] if c.people_open else [], c.people_open == 0, "/people?lane=pairs"),
        "重複を決める": (dups, not dups, "/dups?lane=normal"),
        "重複を退避": (retreat, not retreat, RETREAT_URL),
        STRUCTURE: (move, not move and c.rest_ready == 0, "/structure"),
    }


def progress(c: Counts, step: Step) -> list[StageRow]:
    rows = _rows(c)
    out = []
    for stage in PROGRESS + ((STRUCTURE,) if c.structure else ()):
        parts, done, url = rows[stage]
        state = "いまここ" if step.stage == stage else ("済み" if done else "まだ")
        out.append(StageRow(stage, state, "・".join(parts), url))
    return out
