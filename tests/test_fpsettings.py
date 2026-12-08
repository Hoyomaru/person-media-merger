from __future__ import annotations

from dataclasses import replace

import pytest

from pmm.fpsettings import KEY, FingerprintSettingsChanged, check_fp_settings
from pmm.move.executor import execute_batch
from pmm.move.undo import undo_batch
from pmm.scan.scanner import scan_roots
from tests.test_move import Env, FakeSnapshot, env  # noqa: F401  (env is a fixture)


def other(settings, **change):
    return replace(settings, analysis=replace(settings.analysis, **change))


def recorded(env: Env) -> str | None:
    row = env.conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    return row[0] if row else None


def test_the_first_check_records_the_settings_and_the_same_ones_pass(env: Env):
    assert recorded(env) is None
    check_fp_settings(env.conn, env.settings)
    assert recorded(env) is not None
    check_fp_settings(env.conn, env.settings)
    check_fp_settings(env.conn, other(env.settings, video_fp_points=tuple(env.settings.analysis.video_fp_points)))


@pytest.mark.parametrize("change", [{"video_fp_points": (0.0, 0.5)}, {"video_fp_chunk_bytes": 4096}])
def test_other_settings_are_refused_with_the_recorded_ones_named(env: Env, change):
    check_fp_settings(env.conn, env.settings)
    with pytest.raises(FingerprintSettingsChanged, match="video_fp_chunk_bytes = 262144"):
        check_fp_settings(env.conn, other(env.settings, **change))


def test_scan_move_and_undo_stop_before_touching_anything(env: Env):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    check_fp_settings(env.conn, env.settings)
    changed = other(env.settings, video_fp_chunk_bytes=4096)
    with pytest.raises(FingerprintSettingsChanged):
        scan_roots(env.conn, changed)
    with pytest.raises(FingerprintSettingsChanged):
        execute_batch(env.conn, changed, batch, FakeSnapshot())
    state = lambda: env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0]
    assert state() == "planned" and (env.root("person") / "a/x.jpg").exists()

    env.run(batch)
    with pytest.raises(FingerprintSettingsChanged):
        undo_batch(env.conn, changed, batch)
    assert state() == "done" and not (env.root("person") / "a/x.jpg").exists()


def test_cli_says_it_in_one_line(env: Env, monkeypatch, capsys):
    from pmm import cli

    check_fp_settings(env.conn, env.settings)

    def scan(_config):
        check_fp_settings(env.conn, other(env.settings, video_fp_chunk_bytes=4096))
        return 0

    monkeypatch.setattr(cli, "_cmd_scan", scan)
    assert cli._dispatch_reported(cli.build_parser().parse_args(["scan", "--config", "x.toml"])) == 2
    assert "video_fp_points" in capsys.readouterr().err
