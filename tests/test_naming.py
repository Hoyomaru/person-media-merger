import unicodedata

from pmm.fs.naming import (
    MAX_NAME_BYTES,
    candidate_names,
    fit_memo,
    name_key,
    pick_free_name,
    utf8_len,
)


def test_key_ignores_case_and_nfd():
    assert name_key("ガ.JPG") == name_key(unicodedata.normalize("NFD", "ガ") + ".jpg")


def test_pick_free_name_skips_nfd_and_case_variants():
    nfd = unicodedata.normalize("NFD", "ガ.jpg")
    assert pick_free_name("ガ.jpg", ["GA.txt", nfd.upper()]) == "ガ (2).jpg"


def test_pick_free_name_respects_255_bytes():
    long = "あ" * 84 + ".jpg"  # 252+4 = 256 bytes
    assert pick_free_name(long, []) is None


def test_private_use_and_emoji_roundtrip():
    n = "x😀.mp4"  # SMB replacement char and emoji
    assert pick_free_name(n, []) == n


def test_fit_memo_truncates_by_bytes():
    assert utf8_len(fit_memo("P00153", "あ" * 100)) <= 255


def test_utf8_len_and_constant():
    assert MAX_NAME_BYTES == 255
    assert utf8_len("あa😀") == 3 + 1 + 4


def test_candidate_names_order_and_extension():
    it = candidate_names("a.b.jpg")
    assert [next(it) for _ in range(3)] == ["a.b.jpg", "a.b (2).jpg", "a.b (3).jpg"]


def test_candidate_names_without_extension():
    it = candidate_names("noext")
    assert [next(it) for _ in range(2)] == ["noext", "noext (2)"]


def test_candidate_names_leading_dot_has_no_extension():
    it = candidate_names(".hidden")
    assert [next(it) for _ in range(2)] == [".hidden", ".hidden (2)"]


def test_pick_free_name_skips_taken_and_returns_first_free():
    assert pick_free_name("a.jpg", ["a.jpg", "A (2).JPG"]) == "a (3).jpg"
    assert pick_free_name("a.jpg", []) == "a.jpg"


def test_pick_free_name_limit():
    existing = ["a.jpg", "a (2).jpg", "a (3).jpg"]
    assert pick_free_name("a.jpg", existing, limit=3) is None
    assert pick_free_name("a.jpg", existing, limit=4) == "a (4).jpg"


def test_pick_free_name_suffix_pushes_over_limit():
    name = "あ" * 83 + ".jpg"  # 249+4 = 253 bytes; " (2)" makes 257
    assert pick_free_name(name, [name]) is None


def test_fit_memo_cases():
    assert fit_memo("P1", "memo") == "P1_memo"
    assert fit_memo("P1", "") == "P1"
    assert fit_memo("x" * 256, "m") is None
    assert fit_memo("x" * 255, "m") == "x" * 255
    out = fit_memo("P1", "😀" * 100)
    assert utf8_len(out) <= 255 and out == "P1_" + "😀" * 63
