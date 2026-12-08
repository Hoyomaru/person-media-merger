import io
import re
from datetime import datetime, timedelta

import pytest

from pmm import progress as pg

BASE = datetime(2026, 11, 17, 21, 30)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _now(clock):
    return lambda: BASE + timedelta(seconds=clock.t)


def _bar(width=120):
    clock = Clock()
    out = io.StringIO()
    titles = []
    p = pg.BarProgress(out, clock=clock, now=_now(clock), width_fn=lambda: width, set_title=titles.append,
                       ticker=False)
    return p, clock, out, titles


def test_fmt_left():
    assert pg.fmt_left(7800) == "約2時間10分"
    assert pg.fmt_left(300) == "約5分"
    assert pg.fmt_left(30) == "1分未満"


def test_fmt_finish():
    now = datetime(2026, 11, 17, 21, 0)
    assert pg.fmt_finish(now, datetime(2026, 11, 17, 23, 40)) == "23:40"
    assert pg.fmt_finish(now, datetime(2026, 11, 18, 1, 10)) == "明日 01:10"
    assert pg.fmt_finish(now, datetime(2026, 11, 19, 8, 0)) == "11/19 08:00"


def test_eta_warmup():
    clock = Clock()
    eta = pg.Eta(clock)
    eta.start({"": 1000})
    for _ in range(19):
        clock.t += 3
        eta.done("")
    assert clock.t == 57 and eta.remaining() is None
    clock.t += 3
    eta.done("")
    assert eta.remaining() is not None


def test_eta_after_a_minute_with_few_items():
    clock = Clock()
    eta = pg.Eta(clock)
    eta.start({"": 100})
    clock.t = 61
    eta.done("")
    assert eta.remaining() == pytest.approx(99 * 61, rel=0.01)


def test_eta_per_kind():
    clock = Clock()
    eta = pg.Eta(clock)
    eta.start({"image": 200, "video": 20})
    for _ in range(100):
        clock.t += 0.1
        eta.done("image")
    for _ in range(10):
        clock.t += 10
        eta.done("video")
    assert eta.remaining() == pytest.approx(100 * 0.1 + 10 * 10, rel=0.1)


def test_zero_total():
    line = pg.render_bar("", "解析", 0, 0, elapsed=0, left=None, calc=True, finish=None, current_s=None, width=120)
    assert "0 / 0件" in line


def test_unknown_total():
    line = pg.render_bar("", "読み込み", 1234, None, elapsed=180, left=None, calc=False, finish=None,
                         current_s=None, width=120)
    assert "1,234件" in line and "経過 3分" in line and "#" not in line


@pytest.mark.parametrize("width", [120, 80, 40])
def test_bar_fits_narrow(width):
    line = pg.render_bar("手順 2/5 ", "解析", 12345, 40000, elapsed=600, left=7800, calc=False,
                         finish="23:40", current_s=42, width=width)
    assert pg.disp_width(line) <= width
    assert "31%" in line and "23:40" in line


def test_bar_ascii_only():
    line = pg.render_bar("", "解析", 12345, 40000, elapsed=600, left=7800, calc=False, finish="23:40",
                         current_s=None, width=120)
    bar = re.search(r"\[([#-]+)\]", line)
    assert bar and set(bar.group(1)) <= {"#", "-"} and "#" in bar.group(1)
    assert "12,345 / 40,000件 (31%)" in line and "残り 約2時間10分" in line and "終了予定 23:40" in line


def test_calculating_shown():
    p, clock, out, _ = _bar()
    p.phase("解析", 100)
    clock.t = 1
    p.advance()
    assert "残り 計算中" in out.getvalue()


def test_current_item_marker():
    p, clock, out, _ = _bar()
    p.phase("解析", 100)
    clock.t = 1
    p.advance()
    clock.t = 6
    p.tick()
    assert "処理中 0:05" in out.getvalue().rsplit("\r", 1)[-1]


def test_note_redraws():
    p, clock, out, _ = _bar(60)
    p.phase("解析", 100)
    clock.t = 1
    p.advance()
    before = len(out.getvalue())
    p.note("読めないファイル 1件")
    tail = out.getvalue()[before:]
    assert tail.startswith("\r" + " " * 60 + "\r")
    note_at = tail.index("読めないファイル 1件\n")
    assert "[解析]" in tail[note_at:]


def test_rate_limit():
    p, clock, out, _ = _bar()
    p.phase("解析", 1000)
    for i in range(100):
        clock.t = 1 + i / 100
        p.advance()
    assert out.getvalue().count("\r") <= 4 * 2 + 2  # each draw writes one \r


def test_title():
    p, clock, out, titles = _bar()
    p.phase("解析", 100)
    clock.t = 1
    p.advance(31)
    assert titles[-1] == "31% 解析 - pmm"


def test_line_progress():
    clock = Clock()
    out = io.StringIO()
    p = pg.LineProgress(out, clock=clock, now=_now(clock), ticker=False)
    p.phase("解析", 1000)
    for i in range(150):
        clock.t = i
        p.advance()
    p.end_phase()
    text = out.getvalue()
    assert "\r" not in text
    lines = [ln for ln in text.splitlines() if ln]
    assert len(lines) == 1 + 2 + 1  # start, at 60s and 120s, summary


def test_end_phase_summary():
    p, clock, out, _ = _bar()
    p.phase("解析", 40000)
    clock.t = 9060
    p.advance(40000)
    p.end_phase()
    assert out.getvalue().endswith("[解析] 40,000件 2時間31分\n")


def test_estimate_exceeded():
    p, clock, out, _ = _bar()
    p.phase("読み込み", 10, estimate=True)
    clock.t = 100
    p.advance(5)
    clock.t = 200
    p.advance(10)
    last = out.getvalue().rsplit("\r", 1)[-1]
    assert "残り" not in last and "15件" in last


def test_estimate_marked():
    p, clock, out, _ = _bar()
    p.phase("読み込み", 100, estimate=True)
    clock.t = 100
    p.advance(50)
    assert "（目安）" in out.getvalue().rsplit("\r", 1)[-1]


def test_use_swaps_and_restores():
    first = pg.get()
    fake = pg.Progress()  # the base class shows nothing
    with pg.use(fake):
        assert pg.get() is fake
    assert pg.get() is first


def test_default_display_follows_stdout(monkeypatch):
    monkeypatch.setattr(pg, "_current", None)
    first, second = io.StringIO(), io.StringIO()
    monkeypatch.setattr("sys.stdout", first)
    p = pg.get()
    first.close()
    monkeypatch.setattr("sys.stdout", second)
    p.phase("解析", 1)
    p.end_phase()
    assert "[解析]" in second.getvalue()


def test_uncounted_step_shows_time_only():
    p, clock, out, _ = _bar()
    p.phase("完全一致")
    clock.t = 30
    p.tick()
    running = out.getvalue().rsplit("\r", 1)[-1]
    assert "経過 30秒" in running and "件" not in running and "処理中" not in running
    clock.t = 720
    p.end_phase()
    assert out.getvalue().endswith("[完全一致] 12分\n")
