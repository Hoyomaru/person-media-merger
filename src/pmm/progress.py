"""How far a long command has got: a bar with counts, time left and the finish time (spec: menu and progress).

Commands only say what happens (`phase`, `advance`, `note`, `end_phase`); how it is shown lives here alone, so a
richer display can replace it later. One Progress serves the whole process (`get()`), so `pmm update` running
analyze and the rest in-process shows one display with "手順 i/n " in front.

Only counts, times and step names are ever shown: never a file or folder name.
"""
from __future__ import annotations

import sys
import threading
import time
import unicodedata
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TextIO
from collections.abc import Callable

WARMUP_S = 60.0
WARMUP_ITEMS = 20
WINDOW_S = 180.0
MIN_SAMPLES = 5
DRAW_EVERY_S = 0.25
LINE_EVERY_S = 60.0
SLOW_ITEM_S = 5.0


def disp_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def _cut(text: str, width: int) -> str:
    out, w = [], 0
    for c in text:
        cw = disp_width(c)
        if w + cw > width:
            break
        out.append(c)
        w += cw
    return "".join(out)


def fmt_left(seconds: float) -> str:
    if seconds < 60:
        return "1分未満"
    h, m = divmod(round(seconds / 60), 60)
    if not h:
        return f"約{m}分"
    return f"約{h}時間{m}分" if m else f"約{h}時間"


def fmt_dur(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}秒"
    if s < 3600:
        return f"{s // 60}分"
    return f"{s // 3600}時間{s % 3600 // 60}分"


def percent(done: int, total: int) -> int:
    """Rounded, but never 100 before the last item is done."""
    p = min(100, round(done * 100 / total))
    return min(p, 99) if done < total else p


def fmt_finish(now: datetime, finish: datetime) -> str:
    days = (finish.date() - now.date()).days
    if days <= 0:
        return f"{finish:%H:%M}"
    if days == 1:
        return f"明日 {finish:%H:%M}"
    return f"{finish.month}/{finish.day} {finish:%H:%M}"


class Eta:
    """Time left from how fast items have been finishing lately, worked out per kind (images and videos take
    very different times) and added up. None until a minute has passed or 20 items are done."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.start({})

    def start(self, totals: dict[str, int]) -> None:
        self.totals = dict(totals)
        self.done_n: dict[str, int] = {}
        self.samples: dict[str, deque] = {}
        self.t0 = self.last = self.clock()

    def done(self, kind: str = "", n: int = 1) -> None:
        if n <= 0:
            return
        t = self.clock()
        self.samples.setdefault(kind, deque(maxlen=2000)).append((t, (t - self.last) / n, n))
        self.last = t
        self.done_n[kind] = self.done_n.get(kind, 0) + n

    def _per_item(self, rows) -> float | None:
        if not rows:
            return None
        now = self.clock()
        recent = [r for r in rows if r[0] >= now - WINDOW_S]
        if len(recent) < MIN_SAMPLES:
            recent = list(rows)[-MIN_SAMPLES:]
        n = sum(r[2] for r in recent)
        return sum(r[1] * r[2] for r in recent) / n if n else None

    def remaining(self) -> float | None:
        total_done = sum(self.done_n.values())
        if self.clock() - self.t0 < WARMUP_S and total_done < WARMUP_ITEMS:
            return None
        every = self._per_item([r for rows in self.samples.values() for r in rows])
        if every is None:
            return None
        left = 0.0
        for kind, total in self.totals.items():
            rest = max(total - self.done_n.get(kind, 0), 0)
            if rest:
                per = self._per_item(self.samples.get(kind)) if self.samples.get(kind) else None
                left += rest * (per if per is not None else every)
        return left


def render_bar(prefix: str, name: str, done: int, total: int | None, *, elapsed: float, left: float | None,
               calc: bool, finish: str | None, current_s: float | None, width: int, estimate: bool = False,
               bar: bool = True, counted: bool = True) -> str:
    """One line that fits `width` columns: parts are dropped (bar, counts, time left, the rest) until it fits."""
    head = f"{prefix}[{name}]"
    cur = f"処理中 {int(current_s) // 60}:{int(current_s) % 60:02d}" if current_s is not None \
        and current_s >= SLOW_ITEM_S else ""
    if total is None and not counted:  # a step that cannot count: its time only
        options = [[head, f"経過 {fmt_dur(elapsed)}"], [head]]
        bar_at = None
    elif total is None:
        options = [[head, f"{done:,}件", f"経過 {fmt_dur(elapsed)}", cur], [head, f"{done:,}件", cur],
                   [head, f"{done:,}件"]]
        bar_at = None
    else:
        pct = f"{percent(done, total)}%" if total else ""
        count = f"{done:,} / {total:,}件" + (f" ({pct})" if pct else "")
        lefts = "残り 計算中" if calc else (f"残り {fmt_left(left)}" + ("（目安）" if estimate else "")
                                         if left is not None else "")
        fin = f"終了予定 {finish}" if finish and not calc and left is not None else ""
        options = [[head, "BAR", count, lefts, fin, cur], [head, count, lefts, fin, cur],
                   [head, pct or count, lefts, fin, cur], [head, pct or count, fin, cur],
                   [head, pct or count, fin], [pct or count, fin]]
        bar_at = 0 if bar else None
        if not bar:
            options = options[1:]
    for i, option in enumerate(options):
        parts = [p for p in option if p]
        if bar_at == i:
            others = sum(disp_width(p) for p in parts if p != "BAR") + len(parts) - 1 + 2
            inner = min(30, width - others)
            if inner < 10:
                continue
            filled = inner * done // total if total else inner
            bar = f"[{'#' * filled}{'-' * (inner - filled)}]"
            parts = [bar if p == "BAR" else p for p in parts]
        line = " ".join(parts)
        if disp_width(line) <= width:
            return line
    return _cut(line, width)


class Progress:
    """The display every command talks to. Subclasses decide how a state is shown."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = datetime.now):
        self.clock, self.now = clock, now
        self.prefix = ""
        self.name: str | None = None
        self.lock = threading.RLock()

    def phase(self, name: str, total: int | None = None, *, kinds: dict[str, int] | None = None,
              estimate: bool = False) -> None:
        with self.lock:
            if self.name is not None:
                self.end_phase()
            self.name, self.estimate = name, estimate
            self.total = sum(kinds.values()) if kinds is not None else total
            self.done = 0
            self.eta = Eta(self.clock)
            self.eta.start(kinds if kinds is not None else ({"": total} if total is not None else {}))
            self.t0 = self.last_advance = self.clock()
            self._started()

    def advance(self, n: int = 1, kind: str = "") -> None:
        with self.lock:
            if self.name is None:
                return
            self.done += n
            self.eta.done(kind, n)
            self.last_advance = self.clock()
            self._changed(False)

    def note(self, text: str) -> None:
        with self.lock:
            self._note(text)

    def end_phase(self) -> None:
        with self.lock:
            if self.name is None:
                return
            took = fmt_dur(self.clock() - self.t0)
            count = f"{self.done:,}件 " if self.counted() else ""
            line = f"{self.prefix}[{self.name}] {count}{took}"
            self.name = None
            self._ended(line)

    def tick(self) -> None:
        """Called about once a second by a background thread, so a long item still shows time passing."""
        with self.lock:
            if self.name is not None:
                self._changed(True)

    def counted(self) -> bool:
        return self.total is not None or self.done > 0

    def line(self, width: int, bar: bool = True) -> str:
        total = self.total
        if self.estimate and total is not None and self.done > total:
            total = None
        elapsed = self.clock() - self.t0
        left = self.eta.remaining() if total is not None else None
        calc = total is not None and total > 0 and self.done < total and left is None
        finish = fmt_finish(self.now(), self.now() + timedelta(seconds=left)) if left is not None else None
        since = self.clock() - self.last_advance
        return render_bar(self.prefix, self.name or "", self.done, total, elapsed=elapsed, left=left, calc=calc,
                          finish=finish, current_s=since, width=width, estimate=self.estimate, bar=bar,
                          counted=self.counted())

    @property
    def stream(self) -> TextIO:
        return self._stream if self._stream is not None else sys.stdout

    def _started(self) -> None: ...
    def _changed(self, from_tick: bool) -> None: ...
    def _note(self, text: str) -> None: ...
    def _ended(self, line: str) -> None: ...


class NullProgress(Progress):
    """Shows nothing (tests, and callers that print their own lines)."""


def _console_title(text: str) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(text)
    except Exception:  # noqa: BLE001, S110 - the title is a nicety: never fail a run over it
        pass


def _terminal_width() -> int:
    import shutil

    return max(20, shutil.get_terminal_size((100, 24)).columns - 1)


class _Ticker:
    def __init__(self, target: Progress):
        t = threading.Thread(target=self._run, args=(target,), daemon=True)
        t.start()

    @staticmethod
    def _run(target: Progress) -> None:
        while True:
            time.sleep(1.0)
            try:
                target.tick()
            except Exception:  # noqa: BLE001 - a closed stream at exit: stop quietly
                return


class BarProgress(Progress):
    """One line rewritten in place (a console window)."""

    def __init__(self, stream: TextIO | None, clock=time.monotonic, now=datetime.now, width_fn=_terminal_width,
                 set_title=_console_title, ticker: bool = True):
        super().__init__(clock, now)
        self._stream, self.width_fn, self.set_title = stream, width_fn, set_title
        self.last_draw = float("-inf")
        self.drawn = False
        if ticker:
            _Ticker(self)

    def _draw(self) -> None:
        width = self.width_fn()
        text = self.line(width)
        self.stream.write("\r" + text + " " * max(0, width - disp_width(text)))
        self.stream.flush()
        self.drawn = True
        self.last_draw = self.clock()
        if self.total:
            self.set_title(f"{percent(self.done, self.total)}% {self.name} - pmm")
        else:
            self.set_title(f"{self.name} - pmm")

    def _clear(self) -> None:
        if self.drawn:
            self.stream.write("\r" + " " * self.width_fn() + "\r")
            self.drawn = False

    def _started(self) -> None:
        self._draw()

    def _changed(self, from_tick: bool) -> None:
        if self.clock() - self.last_draw >= (0.9 if from_tick else DRAW_EVERY_S):
            self._draw()

    def _note(self, text: str) -> None:
        self._clear()
        self.stream.write(text + "\n")
        if self.name is not None:
            self._draw()
        self.stream.flush()

    def _ended(self, line: str) -> None:
        self._clear()
        self.stream.write(line + "\n")
        self.stream.flush()
        self.set_title("pmm")


class LineProgress(Progress):
    """Plain lines for output that is not a console (a file, another program): one a minute and one at the end."""

    def __init__(self, stream: TextIO | None, clock=time.monotonic, now=datetime.now, ticker: bool = True):
        super().__init__(clock, now)
        self._stream = stream
        if ticker:
            _Ticker(self)

    def _out(self, text: str) -> None:
        self.stream.write(text + "\n")
        self.stream.flush()

    def _started(self) -> None:
        self.last_line = self.clock()
        total = f"（全部で {self.total:,}件{'・目安' if self.estimate else ''}）" if self.total is not None else ""
        self._out(f"{self.prefix}[{self.name}] 開始{total}")

    def _changed(self, from_tick: bool) -> None:
        if self.clock() - self.last_line >= LINE_EVERY_S:
            self.last_line = self.clock()
            self._out(self.line(200, bar=False))

    def _note(self, text: str) -> None:
        self._out(text)

    def _ended(self, line: str) -> None:
        self._out(line)


_current: Progress | None = None


def get() -> Progress:
    """The process-wide display: a bar on a console, lines otherwise."""
    global _current
    if _current is None:
        out = sys.stdout
        try:
            tty = out.isatty()
        except (AttributeError, ValueError):
            tty = False
        _current = BarProgress(None) if tty else LineProgress(None)  # None: whatever sys.stdout is when writing
    return _current


@contextmanager
def use(p: Progress):
    global _current
    old = _current
    _current = p
    try:
        yield p
    finally:
        _current = old
