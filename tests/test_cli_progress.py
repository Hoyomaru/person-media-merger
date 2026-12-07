"""Each long command tells the shared progress display what it is doing (spec: menu and progress, 4.4)."""
from __future__ import annotations

import dataclasses

import pytest

from pmm import cli
from pmm import progress as pg
from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.scan.scanner import scan_roots
from tests.fixtures.make_media import make_image, make_video
from tests.test_pipeline import fakes


class Recorder(pg.Progress):
    def __init__(self):
        super().__init__()
        self.calls: list[tuple] = []

    def phase(self, name, total=None, *, kinds=None, estimate=False):
        self.calls.append(("phase", self.prefix, name, total, kinds, estimate))
        super().phase(name, total, kinds=kinds, estimate=estimate)

    def advance(self, n=1, kind=""):
        self.calls.append(("advance", n, kind))
        super().advance(n, kind)

    def note(self, text):
        self.calls.append(("note", text))

    def end_phase(self):
        if self.name is not None:
            self.calls.append(("end", self.name))
        super().end_phase()

    def phases(self):
        return [c[2] for c in self.calls if c[0] == "phase"]


@pytest.fixture
def rec():
    r = Recorder()
    with pg.use(r):
        yield r


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    base = default_settings([Root("R", str(root), "unsorted")])
    settings = dataclasses.replace(
        base, data_dir=tmp_path / "data",
        analysis=dataclasses.replace(base.analysis, decode_workers=0, io_threads=2, gpu_threads=1))
    monkeypatch.setattr("pmm.config.load_settings", lambda path: settings)
    monkeypatch.setattr(cli, "_load_models", lambda s: fakes())
    return root, settings


def test_analyze_phase_totals(env, rec, capsys):
    root, settings = env
    for i in range(3):
        make_image(root / f"i{i}.jpg", (320, 240), seed=i)
    make_video(root / "v.mp4", seconds=2, fps=10, size=(320, 240), gop=10)
    conn = open_db(settings.data_dir / "pmm.sqlite")
    scan_roots(conn, settings)
    conn.close()
    assert cli._cmd_analyze("c.toml", None) == 0
    assert ("phase", "", "解析", None, {"image": 3, "video": 1}, False) in rec.calls
    adv = [c for c in rec.calls if c[0] == "advance"]
    assert sum(c[1] for c in adv) == 4 and sorted(c[2] for c in adv) == ["image"] * 3 + ["video"]
    out = capsys.readouterr().out
    assert "解析が終わりました: 4件" in out and "done=4" in out


def test_analyze_nothing_pending(env, rec, capsys):
    assert cli._cmd_analyze("c.toml", None) == 0
    assert "解析が終わりました: 0件" in capsys.readouterr().out


def test_scan_uses_previous_count(env, rec):
    root, settings = env
    for i in range(10):
        make_image(root / f"i{i}.jpg", (64, 64), seed=i)
    assert cli._cmd_scan("c.toml") == 0
    first = [c for c in rec.calls if c[0] == "phase"][0]
    assert first[3] is None  # an empty database: nothing to go by
    assert sum(c[1] for c in rec.calls if c[0] == "advance") == 10
    rec.calls.clear()
    assert cli._cmd_scan("c.toml") == 0
    again = [c for c in rec.calls if c[0] == "phase"][0]
    assert again[3] == 10 and again[5] is True


def test_measure_phase(env, rec, tmp_path):
    root, settings = env
    make_video(root / "v1.mp4", seconds=1, fps=10, size=(160, 120), gop=10)
    make_video(root / "v2.mp4", seconds=1, fps=10, size=(160, 120), gop=10)
    assert cli._cmd_scan("c.toml") == 0
    rec.calls.clear()
    assert cli._cmd_measure("c.toml") == 0
    ph = [c for c in rec.calls if c[0] == "phase"]
    assert ph and ph[0][2] == "動画の調べ" and ph[0][3] == 2
    assert sum(c[1] for c in rec.calls if c[0] == "advance") == 2


def test_outputs_carry_no_names(env, rec, capsys):
    root, settings = env
    (root / "秘密の名前").mkdir()
    make_image(root / "秘密の名前" / "ないしょ.jpg", (320, 240), seed=1)
    assert cli._cmd_scan("c.toml") == 0
    assert cli._cmd_analyze("c.toml", None) == 0
    out = capsys.readouterr().out + "".join(str(c) for c in rec.calls)
    assert "秘密" not in out and "ないしょ" not in out


def _scanned_and_analyzed(root, settings, names=("a.jpg", "b.jpg")):
    for n in names:
        make_image(root / n, (320, 240), seed=7)  # the same seed: the same picture
    conn = open_db(settings.data_dir / "pmm.sqlite")
    scan_roots(conn, settings)
    from pmm.analysis.pipeline import analyze
    analyze(conn, settings, fakes())
    conn.close()


def test_dups_phases_in_order(env, rec):
    root, settings = env
    _scanned_and_analyzed(root, settings)
    assert cli._cmd_dups("c.toml") == 0
    assert rec.phases()[:3] == ["完全一致", "見た目の画像", "動画（候補探し）"]


def test_dups_records_time(env, rec):
    root, settings = env
    _scanned_and_analyzed(root, settings)
    assert cli._cmd_dups("c.toml") == 0
    conn = open_db(settings.data_dir / "pmm.sqlite")
    row = conn.execute("SELECT value FROM meta WHERE key='dups_done_at'").fetchone()
    conn.close()
    assert row is not None and row[0][:4].isdigit()


def test_dups_video_check_counts(env, rec, monkeypatch):
    def fake_videos(conn, settings, stats, store=None, progress=None, note=None):
        stats.update(skipped_degenerate=0, skipped_fanout=0, candidates=3, checked=0, matched=0, errors=0)
        note("... loaded 9 frames of 3 videos")
        for i in range(1, 4):
            stats["checked"] = i
            progress({**stats, "to_check": 3})

    monkeypatch.setattr("pmm.dup.video.find_video_dups", fake_videos)
    assert cli._cmd_dups("c.toml") == 0
    assert ("phase", "", "動画（確かめ）", 3, None, False) in rec.calls
    assert ("note", "... loaded 9 frames of 3 videos") in rec.calls
    assert sum(c[1] for c in rec.calls if c[0] == "advance") == 3


def test_framegrab_phase_total(env, rec, monkeypatch):
    def fake_run(conn, settings, store, stats, progress):
        stats.update(candidates=5, processed=0, matched=0, not_grab=0, errors=0)
        for i in range(1, 6):
            stats["processed"] = i
            progress(stats, float(i))

    monkeypatch.setattr("pmm.framegrab.fine.run_framegrab", fake_run)
    (env[1].data_dir / "features" / "dino").mkdir(parents=True)
    open_db(env[1].data_dir / "pmm.sqlite").close()
    assert cli._cmd_framegrab("c.toml") == 0
    assert ("phase", "", "切り抜きの照合", 5, None, False) in rec.calls
    assert sum(c[1] for c in rec.calls if c[0] == "advance") == 5


def test_dups_no_names(env, rec, capsys):
    root, settings = env
    (root / "秘密の名前").mkdir()
    _scanned_and_analyzed(root, settings, names=("秘密の名前/ないしょ1.jpg", "秘密の名前/ないしょ2.jpg"))
    assert cli._cmd_dups("c.toml") == 0
    out = capsys.readouterr().out + "".join(str(c) for c in rec.calls)
    assert "秘密" not in out and "ないしょ" not in out


def test_people_phases(env, rec, capsys):
    root, settings = env
    _scanned_and_analyzed(root, settings)
    assert cli._cmd_people("c.toml") == 0
    names = rec.phases()
    assert names[:5] == ["人物 1/5 対象を読む", "人物 2/5 顔を読む", "人物 3/5 フォルダの判定",
                         "人物 4/5 提案を作る", "人物 5/5 書き込み"]
    out = capsys.readouterr().out
    assert "人物の候補を作り直しました" in out and "... targets done" not in out


def test_tags_phases(env, rec, monkeypatch, capsys):
    from tests.tag_fixtures import FakeTagModel

    root, settings = env
    _scanned_and_analyzed(root, settings)
    assert cli._cmd_people("c.toml") == 0
    rec.calls.clear()
    monkeypatch.setattr("pmm.tags.model.load_tag_model", lambda d, n, gpu=True: FakeTagModel())
    assert cli._cmd_tags("c.toml") == 0
    assert rec.phases() == ["場面の特徴", "見た目の特徴", "判定"]
    scene = [c for c in rec.calls if c[0] == "phase"][0]
    assert scene[3] == 2  # two analyzed pictures


def test_update_prefixes_steps(monkeypatch, tmp_path, rec):
    settings = dataclasses.replace(default_settings([Root("R", str(tmp_path), "unsorted")]), data_dir=tmp_path / "d")
    monkeypatch.setattr(cli, "_update_settings", lambda path: settings)
    seen = []

    def fake(name):
        def run(*a, **k):
            p = pg.get()
            seen.append((name, p.prefix, p is rec))
            p.phase(name, 1)
            p.advance()
            return 0
        return run

    for name in ("scan", "analyze", "people", "pre", "lookup"):
        monkeypatch.setattr(cli, f"_cmd_{name}", fake(name))
    assert cli.main(["update", "--config", "c.toml"]) == 0
    # spec 2026-11-27-current-flow: no pmm pre, and no tags without [people] target_dir
    assert seen == [("scan", "手順 1/4 ", True), ("analyze", "手順 2/4 ", True), ("people", "手順 3/4 ", True),
                    ("lookup", "手順 4/4 ", True)]
    assert rec.prefix == ""


def test_scan_counts_video_fingerprints(env, rec):
    root, settings = env
    make_video(root / "v1.mp4", seconds=1, fps=10, size=(160, 120), gop=10)
    make_video(root / "v2.mp4", seconds=1, fps=10, size=(160, 120), gop=10)
    make_image(root / "i.jpg", (64, 64), seed=1)
    assert cli._cmd_scan("c.toml") == 0
    fp = [c for c in rec.calls if c[0] == "phase" and c[2] == "動画の指紋"]
    assert fp and fp[0][3] == 2
    i = rec.calls.index(("phase", "", "動画の指紋", 2, None, False))
    assert sum(c[1] for c in rec.calls[i:] if c[0] == "advance") == 2
