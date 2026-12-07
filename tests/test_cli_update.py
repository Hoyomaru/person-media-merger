"""pmm update: scan -> analyze -> (dups, framegrab) -> people -> (tags, with [people] target_dir) -> lookup, stopping
at the first failure."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from pmm import cli
from pmm.config import Root, default_settings
from pmm.db import open_db


@pytest.fixture
def calls(monkeypatch, tmp_path):
    seen: list[str] = []
    results: dict[str, int] = {}
    root = tmp_path / "root"
    root.mkdir()
    settings = default_settings([Root("R", str(root), "unsorted")])
    import dataclasses
    settings = dataclasses.replace(settings, data_dir=tmp_path / "data")
    monkeypatch.setattr(cli, "_update_settings", lambda path: settings)
    model_dir = settings.models_dir / "siglip2"
    model_dir.mkdir(parents=True)
    for name in ("vision_model.onnx", "text_model.onnx", "tokenizer.json"):
        (model_dir / name).write_bytes(b"")

    def fake(name):
        def run(config_path, *args, **kw):
            seen.append(name)
            return results.get(name, 0)
        return run

    for name in ("scan", "analyze", "dups", "framegrab", "people", "tags", "pre", "lookup"):
        monkeypatch.setattr(cli, f"_cmd_{name}", fake(name))
    return seen, results, settings


def with_target(settings):
    """The settings with [people] target_dir set: the new structure's steps (the tags) run too."""
    import dataclasses

    return dataclasses.replace(settings, people=dataclasses.replace(settings.people, target_dir=str(settings.data_dir)))


@pytest.fixture
def calls_target(calls, monkeypatch):
    seen, results, settings = calls
    settings = with_target(settings)
    monkeypatch.setattr(cli, "_update_settings", lambda path: settings)
    return seen, results, settings


# spec 2026-11-27-current-flow 5, 6: pmm pre is no longer part of pmm update; the tags only with target_dir


def test_update_runs_in_order(calls):
    seen, _, _ = calls
    assert cli.main(["update", "--config", "c.toml"]) == 0
    assert seen == ["scan", "analyze", "people", "lookup"]


def test_with_dups_adds_dups_and_framegrab(calls):
    seen, _, _ = calls
    assert cli.main(["update", "--config", "c.toml", "--with-dups"]) == 0
    assert seen == ["scan", "analyze", "dups", "framegrab", "people", "lookup"]


def test_update_runs_lookup_last(calls_target):  # spec 2026-11-23-pre-lookup 5.1
    seen, _, _ = calls_target
    assert cli.main(["update", "--config", "c.toml"]) == 0
    assert seen == ["scan", "analyze", "people", "tags", "lookup"]


def test_update_no_tags(calls_target):  # --no-tags still leaves them out
    seen, _, _ = calls_target
    assert cli.main(["update", "--config", "c.toml", "--no-tags"]) == 0
    assert seen == ["scan", "analyze", "people", "lookup"]


def test_update_skips_tags_without_model_files(calls_target, capsys):
    seen, _, settings = calls_target
    (settings.models_dir / "siglip2" / "text_model.onnx").unlink()
    assert cli.main(["update", "--config", "c.toml"]) == 0
    assert seen == ["scan", "analyze", "people", "lookup"]
    assert "tags を飛ばしました" in capsys.readouterr().out


def test_tags_failure_is_reported(calls_target):
    seen, results, _ = calls_target
    results["tags"] = 1
    assert cli.main(["update", "--config", "c.toml"]) == 1
    assert seen[-1] == "tags"  # lookup does not run after a failure


def test_stops_at_first_failure(calls):
    seen, results, _ = calls
    results["analyze"] = 130
    assert cli.main(["update", "--config", "c.toml"]) == 130
    assert seen == ["scan", "analyze"]


def test_prints_new_count_only(calls, capsys):
    seen, _, settings = calls
    conn = open_db(settings.data_dir / "pmm.sqlite")
    old = (datetime.now() - timedelta(days=1)).isoformat(timespec="microseconds")
    conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state, analyzed_at) VALUES"
                 " ('R', 'old_secret.jpg', 'image', 'done', ?)", (old,))
    conn.commit()

    def analyze(config_path, *a, **kw):
        seen.append("analyze")
        conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state, analyzed_at) VALUES"
                     " ('R', 'new_secret.jpg', 'image', 'done', ?)", (datetime.now().isoformat(timespec="microseconds"),))
        conn.commit()
        return 0

    cli._cmd_analyze = analyze  # restored by monkeypatch (set in the fixture)
    assert cli.main(["update", "--config", "c.toml"]) == 0
    conn.close()
    out = capsys.readouterr().out
    assert "増えたファイル 1 件" in out
    assert "secret" not in out
