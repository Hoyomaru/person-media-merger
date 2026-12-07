from __future__ import annotations

import importlib.metadata as md
import pytest

from pmm import envcheck
from pmm.config import Settings


def test_python_version_check():
    assert envcheck.check_python((3, 14)).ok
    r = envcheck.check_python((3, 15))
    assert not r.ok and "3.15" in r.detail


def test_cpu_onnxruntime_detected_as_failure(monkeypatch):
    real = md.distribution

    def fake(name):
        if name == "onnxruntime":
            return object()
        return real(name)

    monkeypatch.setattr(md, "distribution", fake)
    r = envcheck.check_onnxruntime_packages()
    assert not r.ok
    assert "onnxruntime" in r.detail


def test_gpu_package_missing_is_failure(monkeypatch):
    def fake(name):
        raise md.PackageNotFoundError(name)

    monkeypatch.setattr(md, "distribution", fake)
    assert not envcheck.check_onnxruntime_packages().ok


def test_exception_in_check_is_isolated():
    def boom():
        raise ValueError("kaboom")

    r = envcheck._run_check("x", boom)
    assert not r.ok and "kaboom" in r.detail


@pytest.mark.gpu
def test_full_env_check_passes(models_dir, tmp_path):
    settings = Settings(roots=(), data_dir=tmp_path / "data")
    report = tmp_path / "data" / "reports" / "envcheck-test.md"
    results = envcheck.run_env_check(settings, report, models_dir=models_dir, snapshot_checker=FakeChecker(True))
    failed = [r for r in results if not r.ok]
    assert not failed, failed
    assert report.exists()
    assert "OK" in report.read_text(encoding="utf-8")


class FakeChecker:
    def __init__(self, ok: bool, message: str = "") -> None:
        self.ok, self.message = ok, message

    def check(self, now=None):
        from pmm.move.snapshot import SnapshotStatus

        return SnapshotStatus(self.ok, "tank/media@auto-1" if self.ok else None, None, self.message)


def _settings(tmp_path, *roots, retreat_dir=""):
    from dataclasses import replace

    from pmm.config import MoveSettings, Root, default_settings

    s = default_settings([Root(n, str(p), "person") for n, p in roots])
    return replace(s, move=replace(MoveSettings(), retreat_dir=retreat_dir)) if retreat_dir else s


def test_roots_that_are_there_pass(tmp_path):
    (tmp_path / "a").mkdir()
    r = envcheck.check_roots(_settings(tmp_path, ("A", tmp_path / "a")))
    assert r.ok and "1 か所" in r.detail


def test_a_root_on_a_share_that_does_not_answer_fails_with_its_name(tmp_path):
    (tmp_path / "a").mkdir()
    r = envcheck.check_roots(_settings(tmp_path, ("A", tmp_path / "a"), ("B", tmp_path / "gone" / "b")))
    assert not r.ok and "B" in r.detail and "届きません" in r.detail and "A（" not in r.detail


def test_a_folder_not_made_yet_passes_with_a_note(tmp_path):
    r = envcheck.check_roots(_settings(tmp_path, ("A", tmp_path / "later")))
    assert r.ok and "まだないフォルダ" in r.detail


def test_retreat_dir_is_checked_too(tmp_path):
    (tmp_path / "a").mkdir()
    r = envcheck.check_roots(_settings(tmp_path, ("A", tmp_path / "a"), retreat_dir=str(tmp_path / "x" / "y")))
    assert not r.ok and "retreat_dir" in r.detail


def test_snapshot_check_reports_the_checkers_own_words():
    from pmm.config import Root, default_settings

    s = default_settings([Root("A", "C:/a", "person")])
    ok = envcheck.check_snapshot(s, FakeChecker(True))
    assert ok.ok and "tank/media@auto-1" in ok.detail
    ng = envcheck.check_snapshot(s, FakeChecker(False, "認証に失敗 (authentication failed)"))
    assert not ng.ok and ng.detail == "認証に失敗 (authentication failed)"


def test_snapshot_check_without_settings_says_so():
    from pmm.config import Root, default_settings

    r = envcheck.check_snapshot(default_settings([Root("A", "C:/a", "person")]))
    assert not r.ok and "[snapshot]" in r.detail
