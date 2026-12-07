"""A mistake in the settings file is one worded line and exit code 2, never a traceback."""
from __future__ import annotations

from pathlib import Path

import pytest

from pmm import cli


@pytest.mark.parametrize("text, words", [
    (None, "設定ファイルが見つかりません"),
    ("data_dir = 'x'\nfoo = 1\n", "設定の値に誤りがあります"),
    ("data_dir = \n", "設定ファイルの書き方に誤りがあります"),
    ("[[roots]]\nname = 'a'\npath = 'C:\\\\a'\nkind = 'nobody'\n", "kind 'nobody' は使えません"),
])
def test_bad_config_is_one_line_and_exit_2(tmp_path: Path, capsys, text, words):
    path = tmp_path / "config.toml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert cli.main(["people", "--stats", "--config", str(path)]) == 2
    err = capsys.readouterr().err
    assert words in err and str(path) in err and "Traceback" not in err
    assert len(err.strip().splitlines()) == 1


def test_good_config_loads(tmp_path: Path):
    path = tmp_path / "config.toml"
    path.write_text(f"data_dir = '{tmp_path / 'data'}'\n[[roots]]\nname = 'a'\npath = '{tmp_path / 'a'}'\n"
                    "kind = 'person'\n", encoding="utf-8")
    assert [r.name for r in cli._load_settings(str(path)).roots] == ["a"]


def test_errors_of_the_command_itself_are_not_config_errors(tmp_path: Path, monkeypatch):
    """Only reading the settings is worded as a config problem: an OSError of the command (the NAS not
    answering during a scan) still surfaces as itself."""
    path = tmp_path / "config.toml"
    path.write_text(f"data_dir = '{tmp_path / 'data'}'\n[[roots]]\nname = 'a'\npath = '{tmp_path / 'a'}'\n"
                    "kind = 'person'\n", encoding="utf-8")

    def scan(_config_path):
        raise PermissionError(13, "the NAS said no")

    monkeypatch.setattr(cli, "_cmd_scan", scan)
    with pytest.raises(PermissionError):
        cli.main(["scan", "--config", str(path)])


@pytest.mark.parametrize("args", [["analyze", "--limit", "-1"], ["analyze", "--limit", "0"],
                                  ["measure", "--bench", "--limit", "0"]])
def test_a_count_below_one_is_refused_before_anything_runs(tmp_path: Path, args, capsys):
    """--limit -1 reached SQLite as LIMIT -1 (no limit: everything was analysed) and 0 silently did nothing."""
    with pytest.raises(SystemExit) as e:
        cli.main([*args, "--config", str(tmp_path / "none.toml")])
    assert e.value.code == 2 and "--limit" in capsys.readouterr().err
