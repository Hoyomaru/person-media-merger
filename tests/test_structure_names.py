from __future__ import annotations

import pytest

from pmm.structure.names import (combo_folder_name, memo_default, name_problem, person_folder_name,
                                 suffix_candidates)


@pytest.mark.parametrize("bad", ["a/b", "a\\b", "a:", "a*", "a?", 'a"', "a<", "a>", "a|", "末尾 ", "末尾.", "",
                                 "x" * 256, "改\x01行"])
def test_name_problem_reports(bad):
    assert name_problem(bad)


def test_name_problem_accepts():
    assert name_problem("金髪_ショート") is None
    assert name_problem("あ" * 85) is None  # 255 bytes
    assert name_problem("あ" * 86)  # 258 bytes


def test_person_folder_name():
    assert person_folder_name(153, "金髪") == "P00153_金髪"
    assert person_folder_name(7, "") == "P00007"
    with pytest.raises(ValueError):
        person_folder_name(1, "あ" * 85)


def test_combo_folder_name():
    assert combo_folder_name([287, 153], None) == "P00153+P00287"
    assert combo_folder_name([1, 2, 3], 12) == "G00012"
    with pytest.raises(ValueError):
        combo_folder_name([1, 2, 3], None)


def test_memo_default():
    assert memo_default([("12345", 9), ("佐藤", 5), ("佐藤_2", 3)]) == "佐藤"
    assert memo_default([("001", 4), ("---", 2)]) == ""
    assert memo_default([]) == ""


def test_suffix_candidates():
    assert suffix_candidates("佐藤_2") == ["佐藤"]
    assert suffix_candidates("佐藤 - コピー") == ["佐藤"]
    assert suffix_candidates("佐藤(1)") == ["佐藤"]
    assert suffix_candidates("佐藤（1）") == ["佐藤"]
    assert suffix_candidates("佐藤 - Copy") == ["佐藤"]
    assert suffix_candidates("佐藤") == []


def test_name_with_tags():
    assert person_folder_name(153, "佐藤", ["金髪", "眼鏡"]) == "P00153_佐藤_金髪_眼鏡"
    assert person_folder_name(153, "佐藤", []) == "P00153_佐藤"


def test_name_tags_without_memo():
    assert person_folder_name(153, "", ["金髪", "眼鏡"]) == "P00153_金髪_眼鏡"
    assert person_folder_name(153, "", []) == "P00153"


def test_tag_already_in_memo_skipped():
    import unicodedata
    assert person_folder_name(1, "金髪の人", ["金髪", "眼鏡"]) == "P00001_金髪の人_眼鏡"
    nfd_memo = unicodedata.normalize("NFD", "ガール")  # the memo typed in NFD, the tag in NFC
    assert nfd_memo != "ガール"
    assert person_folder_name(1, nfd_memo, ["ガール"]) == f"P00001_{nfd_memo}"
    assert person_folder_name(1, "ガール", [unicodedata.normalize("NFD", "ガール")]) == "P00001_ガール"
    assert person_folder_name(1, "Blond hair", ["BLOND"]) == "P00001_Blond hair"  # half-width, other case
    assert person_folder_name(1, "ＢＬＯＮＤの人", ["ｂｌｏｎｄ"]) == "P00001_ＢＬＯＮＤの人"  # full-width, other case
    assert person_folder_name(1, "佐藤", ["佐藤似"]) == "P00001_佐藤_佐藤似"  # only a tag inside the memo is left out


def test_tags_dropped_to_fit_255_bytes():
    memo = "あ" * 80  # P00001_ + 240 bytes = 247
    assert person_folder_name(1, memo, ["い", "う", "え"]) == f"P00001_{memo}_い_う"  # 251 + 4 = 255 fits; 259 not
    assert person_folder_name(1, "あ" * 82, ["い"]) == f"P00001_{'あ' * 82}"  # 253 + 4 bytes > 255
    name = person_folder_name(1, "", ["金" * 40, "銀" * 40, "銅" * 40])
    assert name == f"P00001_{'金' * 40}_{'銀' * 40}"


def test_memo_never_cut():
    with pytest.raises(ValueError):
        person_folder_name(1, "あ" * 85, ["い"])
    assert person_folder_name(1, "あ" * 82, ["い", "う"]).endswith("あ")
