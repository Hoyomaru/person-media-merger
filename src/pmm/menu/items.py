"""The menu's items: number, label and command. Without rich, so the review app can name a menu number too
(spec 2026-11-23-next-step 5.3)."""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Item:
    key: str
    label: str
    cmd: tuple[str, ...] | None  # None: the "その他" screen
    ask_limit: bool = False
    own_window: bool = False
    group: str = ""


FLOW, BATCH = "ふだんの流れ", "まとめて・確認"
MAIN = [
    Item("1", "新しいファイルを探す", ("scan",), group=FLOW),
    Item("2", "解析する", ("analyze",), group=FLOW),
    Item("3", "重複を探す", ("dups",), group=FLOW),
    Item("4", "切り抜きを探す", ("framegrab",), group=FLOW),
    Item("5", "人物の候補を作り直す", ("people",), group=FLOW),
    Item("6", "人物さがしの窓を開く（別の窓）", ("watch",), own_window=True, group=FLOW),
    Item("7", "人物さがしを作り直す", ("lookup",), group=FLOW),
    Item("8", "追加分をまとめて取り込む（探す→解析→人物→人物さがし）", ("update",), group=BATCH),
    Item("9", "確認画面を開く（別の窓）", ("serve",), own_window=True, group=BATCH),
    Item("0", "その他", None),
]
OTHER = [
    Item("1", "タグの当たり具合", ("tags", "--stats")),
    Item("2", "顔の統計", ("people", "--stats")),
    Item("3", "判断の集計", ("people", "--calibrate")),
    Item("4", "環境を確かめる", ("check-env",)),
    Item("5", "事前計測", ("measure",)),
    Item("6", "事前計測（速さも測る）", ("measure", "--bench"), ask_limit=True),
    Item("7", "解析（件数を決めて）", ("analyze",), ask_limit=True),
    Item("8", "Pre の問いを作り直す（前の段階2）", ("pre",)),
    Item("9", "特徴タグを付ける（新しい構成のフォルダ名）", ("tags",)),
]


def item_for(cmd: str) -> Item:
    """The menu item whose command starts with `cmd` (what `recommend()` names). An item of 「その他」 comes back with
    the keys to press, 「0→9」 (the tags moved there: spec 2026-11-27-current-flow)."""
    hit = next((i for i in MAIN if i.cmd and i.cmd[0] == cmd), None)
    if hit is not None:
        return hit
    other = next(i for i in OTHER if i.cmd and i.cmd == (cmd,))
    return replace(other, key=f"0→{other.key}")
