"""pmm lookup (spec 2026-11-23-pre-lookup 5.1): rebuilds the lookup and prints counts only."""
from __future__ import annotations

import pytest

from tests.structure_fixtures import StructureEnv


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def test_lookup_command_prints_counts(env, monkeypatch, capsys):
    from pmm import cli

    env.folder("person", "secret_person", [1] * 4)
    env.build()
    env.folder("unsorted", "secret_folder", [1, 1, None])
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    assert cli.main(["lookup", "--config", "c.toml"]) == 0
    out = capsys.readouterr().out
    assert "人物さがしを作り直しました" in out and "Pre のファイル 3 件" in out and "secret" not in out
    assert env.conn.execute("SELECT count(*) FROM lookup_runs").fetchone()[0] == 1


def test_lookup_command_measures_accuracy(env, monkeypatch, capsys):
    from pmm import cli

    env.folder("person", "secret_person", [1] * 4)
    env.build()
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    assert cli.main(["lookup", "--config", "c.toml"]) == 0
    out = capsys.readouterr().out
    assert "人物さがしの当たり方: 100.0%" in out and "secret" not in out
    assert env.conn.execute("SELECT count(*) FROM lookup_accuracy_runs").fetchone()[0] == 1


def test_lookup_command_can_skip_accuracy(env, monkeypatch, capsys):
    from pmm import cli

    env.folder("person", "secret_person", [1] * 4)
    env.build()
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    assert cli.main(["lookup", "--config", "c.toml", "--no-accuracy"]) == 0
    assert "当たり方" not in capsys.readouterr().out
    assert env.conn.execute("SELECT count(*) FROM lookup_accuracy_runs").fetchone()[0] == 0


def test_lookup_command_survives_a_failed_measurement(env, monkeypatch, capsys):
    from pmm import cli

    def boom(*a, **kw):
        raise MemoryError("test")

    env.folder("person", "secret_person", [1] * 4)
    env.build()
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    monkeypatch.setattr("pmm.lookup.accuracy.record_accuracy", boom)
    assert cli.main(["lookup", "--config", "c.toml"]) == 0
    out = capsys.readouterr().out
    assert "人物さがしを作り直しました" in out and "当たり方を測れませんでした" in out


def test_lookup_command_reads_the_reference_faces_once(env, monkeypatch):
    import pmm.lookup.build as build
    from pmm import cli

    env.folder("person", "secret_person", [1] * 4)
    env.build()
    env.folder("unsorted", "secret_folder", [1])
    calls = []
    real = build.load_faces
    monkeypatch.setattr(build, "load_faces", lambda *a, **kw: calls.append(1) or real(*a, **kw))
    monkeypatch.setattr("pmm.config.load_settings", lambda path: env.settings)
    assert cli.main(["lookup", "--config", "c.toml"]) == 0
    assert len(calls) == 2  # the reference once (shared with the accuracy), the Pre files once
