"""The tag vocabulary: built-in words, the owner's file laid over them, and the checks."""
from __future__ import annotations

import pytest

from pmm.tags.vocab import load_vocab

LOOK_NAMES = {
    "黒髪", "茶髪", "金髪", "赤髪", "白髪", "染め髪", "坊主", "ショート", "ミディアム", "ロング",
    "ポニーテール", "ツインテール", "お団子", "前髪あり", "巻き髪", "眼鏡", "サングラス", "ひげ", "マスク", "帽子",
    "子ども", "若者", "中年", "年配",
}
SCENE_NAMES = {
    "屋外", "室内", "海・浜辺", "プール", "街中", "山・森", "ステージ", "スタジオ", "車内",
    "水着", "制服", "スーツ", "和服", "ドレス", "普段着", "スポーツウェア", "コスプレ",
    "自撮り", "集合写真", "全身", "顔のアップ",
}


def owner(tmp_path, text):
    p = tmp_path / "vocab.toml"
    p.write_text(text, encoding="utf-8")
    return str(p)


def by_id(v):
    return {t.id: t for t in v.tags}


def test_default_vocab_loads():
    v = load_vocab("")
    kinds = {t.name: t.kind for t in v.tags}
    assert {n for n, k in kinds.items() if k == "look"} == LOOK_NAMES
    assert {n for n, k in kinds.items() if k == "scene"} == SCENE_NAMES
    assert all(not t.in_name for t in v.tags if t.group == "年代")
    assert all(t.in_name for t in v.tags if t.kind == "look" and t.group != "年代")
    assert all(not t.in_name for t in v.tags if t.kind == "scene")
    assert v.exclusive == {"髪の色", "髪の長さ", "年代"}
    assert all(t.prompts for t in v.tags)


def test_owner_file_overrides_and_disables(tmp_path):
    f = owner(tmp_path, '''
[[tag]]
id = "hair_blonde"
prompts = ["a photo of a person with golden hair"]
threshold = 0.2

[[tag]]
id = "hat_x"
enabled = false

[[tag]]
id = "face_hat"
enabled = false
''')
    v = load_vocab(f)
    t = by_id(v)["hair_blonde"]
    assert t.prompts == ("a photo of a person with golden hair",) and t.threshold == 0.2
    assert t.name == "金髪" and t.in_name is True  # keys not written stay
    assert "face_hat" not in by_id(v)
    assert len(v.tags) == len(load_vocab("").tags) - 1


def test_owner_file_adds_tag(tmp_path):
    f = owner(tmp_path, '''
[[tag]]
id = "hair_green"
name = "緑髪"
kind = "look"
group = "髪の色"
prompts = ["a photo of a person with green hair"]
''')
    t = by_id(load_vocab(f))["hair_green"]
    assert t.name == "緑髪" and t.in_name is True and t.threshold is None


@pytest.mark.parametrize("name", ["金/髪", "金_髪", ""])
def test_bad_display_name_is_config_error(tmp_path, name):
    f = owner(tmp_path, f'''
[[tag]]
id = "hair_blonde"
name = "{name}"
''')
    with pytest.raises(ValueError):
        load_vocab(f)


def test_duplicate_display_name_is_error(tmp_path):
    f = owner(tmp_path, '''
[[tag]]
id = "hair_green"
name = "金髪"
kind = "look"
group = "髪の色"
prompts = ["x"]
''')
    with pytest.raises(ValueError):
        load_vocab(f)


def test_scene_in_name_true_is_error(tmp_path):
    f = owner(tmp_path, '''
[[tag]]
id = "place_outdoor"
in_name = true
''')
    with pytest.raises(ValueError):
        load_vocab(f)


def test_bad_id_and_missing_file_are_errors(tmp_path):
    with pytest.raises(ValueError):
        load_vocab(owner(tmp_path, '[[tag]]\nid = "Bad Id"\nname = "x"\nkind = "look"\ngroup = "g"\nprompts = ["p"]\n'))
    with pytest.raises(ValueError):
        load_vocab(str(tmp_path / "missing.toml"))


def test_fingerprint_changes_with_prompts_not_with_name(tmp_path):
    base = load_vocab("").fingerprint()
    assert base == load_vocab("").fingerprint() and len(base) == 32
    renamed = load_vocab(owner(tmp_path, '[[tag]]\nid = "hair_blonde"\nname = "ブロンド"\n'))
    assert renamed.fingerprint() == base
    prompted = load_vocab(owner(tmp_path, '[[tag]]\nid = "hair_blonde"\nprompts = ["something else"]\n'))
    assert prompted.fingerprint() != base
