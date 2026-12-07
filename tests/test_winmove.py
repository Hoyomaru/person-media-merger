from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from pmm.fs.winmove import MoveResult, _classify, _extended_path, move_no_replace

EXT = "\\\\?\\"
UNC = "\\\\?\\UNC\\"


def test_move_ok(tmp_path: Path) -> None:
    src = tmp_path / "a.txt"
    dst = tmp_path / "b.txt"
    src.write_bytes(b"hello")
    assert move_no_replace(str(src), str(dst)) == (MoveResult.OK, 0)
    assert not src.exists()
    assert dst.read_bytes() == b"hello"


def test_existing_dst_not_overwritten(tmp_path: Path) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_bytes(b"new")
    dst.write_bytes(b"old")
    result, code = move_no_replace(str(src), str(dst))
    assert result is MoveResult.EXISTS
    assert code in (80, 183)
    assert dst.read_bytes() == b"old"
    assert src.read_bytes() == b"new"


def test_case_variant_dst_is_exists(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"old")
    src = tmp_path / "b.txt"
    src.write_bytes(b"new")
    result, _ = move_no_replace(str(src), str(tmp_path / "A.TXT"))
    assert result is MoveResult.EXISTS
    assert (tmp_path / "a.txt").read_bytes() == b"old"
    assert src.exists()


def test_missing_src_not_found(tmp_path: Path) -> None:
    result, code = move_no_replace(str(tmp_path / "nope.txt"), str(tmp_path / "x.txt"))
    assert result is MoveResult.NOT_FOUND
    assert code in (2, 3)


def test_missing_dst_dir_not_found(tmp_path: Path) -> None:
    src = tmp_path / "a.txt"
    src.write_bytes(b"x")
    result, _ = move_no_replace(str(src), str(tmp_path / "nodir" / "a.txt"))
    assert result is MoveResult.NOT_FOUND
    assert src.exists()


def test_long_path_over_260(tmp_path: Path) -> None:
    deep = str(tmp_path)
    for _ in range(6):
        deep = deep + "\\" + "d" * 50
    os.makedirs(_extended_path(deep))
    src = deep + "\\" + "s" * 40 + ".txt"
    dst = deep + "\\" + "t" * 40 + ".txt"
    assert len(src) > 260 and len(dst) > 260
    with open(_extended_path(src), "wb") as f:
        f.write(b"long")
    assert move_no_replace(src, dst) == (MoveResult.OK, 0)
    assert not os.path.exists(_extended_path(src))
    with open(_extended_path(dst), "rb") as f:
        assert f.read() == b"long"


def test_short_relative_path_with_long_absolute_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = str(tmp_path)
    while len(cwd) < 235:
        cwd += "\\" + "c" * min(40, 235 - len(cwd) - 1)
    os.makedirs(cwd, exist_ok=True)
    monkeypatch.chdir(cwd)
    src, dst = "s" * 30 + ".txt", "t" * 30 + ".txt"
    assert len(os.path.abspath(src)) >= 260 and len(src) < 260
    assert _extended_path(src) == EXT + os.path.abspath(src)
    with open(_extended_path(src), "wb") as f:
        f.write(b"rel")
    assert move_no_replace(src, dst) == (MoveResult.OK, 0)
    with open(_extended_path(dst), "rb") as f:
        assert f.read() == b"rel"


def test_classify() -> None:
    assert _classify(183) is MoveResult.EXISTS
    assert _classify(80) is MoveResult.EXISTS
    assert _classify(17) is MoveResult.CROSS_DEVICE
    assert _classify(3) is MoveResult.NOT_FOUND
    assert _classify(2) is MoveResult.NOT_FOUND
    assert _classify(5) is MoveResult.OTHER


def test_extended_path_unc() -> None:
    p = "\\\\server\\share\\" + "x" * 260 + "\\f.txt"
    assert _extended_path(p) == UNC + "server\\share\\" + "x" * 260 + "\\f.txt"
    assert _extended_path(p.replace("\\", "/")) == _extended_path(p)


def test_extended_path_drive_short_and_prefixed() -> None:
    long_p = "C:\\" + "x" * 260 + "\\f.txt"
    assert _extended_path(long_p) == EXT + long_p
    short = "C:\\a\\b.txt"
    assert _extended_path(short) == short
    already = EXT + long_p
    assert _extended_path(already) == already
    unc_short = "\\\\server\\share\\f.txt"
    assert _extended_path(unc_short) == unc_short


@pytest.fixture
def d_tmp():
    if not os.path.isdir("D:\\"):
        pytest.skip("D: drive not present")
    base = Path("D:\\Tools\\person-media-merger-data\\test-tmp")
    base.mkdir(parents=True, exist_ok=True)
    d = Path(tempfile.mkdtemp(dir=base))
    yield d
    shutil.rmtree(d, ignore_errors=True)  # only the folder this test created


@pytest.mark.twodrives
def test_cross_drive_is_cross_device(tmp_path: Path, d_tmp: Path) -> None:
    if tmp_path.drive.upper() == "D:":
        pytest.skip("tmp_path is on D:")
    src = tmp_path / "x.bin"
    src.write_bytes(b"data")
    dst = d_tmp / "x.bin"
    result, code = move_no_replace(str(src), str(dst))
    assert result is MoveResult.CROSS_DEVICE
    assert code == 17
    assert src.read_bytes() == b"data"
    assert not dst.exists()
