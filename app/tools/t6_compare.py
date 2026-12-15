"""M1 plan 1.12: compare pmm-shell's ShellExplorer (pmm --explorer-serve) with the old pmm's.

Both read the foreground Explorer window at the same moment; every reading is compared. Moved from
spikes/m0-gpui/scripts (M0 T6, now in git history); it goes with the old pmm in M5.

    app\\target\\debug\\pmm --make-data                                        # the fake folders, once
    .venv\\Scripts\\python app\\tools\\t6_compare.py app\\target\\debug\\pmm.exe          # watch: browse by hand, 60 s
    .venv\\Scripts\\python app\\tools\\t6_compare.py app\\target\\debug\\pmm.exe --auto   # scripted scenarios

--auto opens Explorer windows only on the fake folders in %TEMP%\\pmm-m1\\explorer, plus the
Recycle Bin and This PC, selects items there, and closes the windows it opened. Keystrokes
(Ctrl+A, Ctrl+T, Ctrl+Tab) are sent only after checking the foreground window is the one
it opened. Results go to %TEMP%\\pmm-m1\\results\\t6.jsonl.

The new reader turns 8.3 short names into long ones (M1 plan A4) and the old one does not, so the two
are compared after turning the old one's paths long; the new one's must already be long.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pythoncom
import win32api
import win32com.client
import win32con
import win32gui

from pmm.lookup.explorer import ShellExplorer

ROOT = Path(os.environ["TEMP"]) / "pmm-m1"
FIX = ROOT / "explorer"
RESULTS = ROOT / "results" / "t6.jsonl"


class Rust:
    def __init__(self, exe: str) -> None:
        self.p = subprocess.Popen(
            [exe, "--explorer-serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

    def ask(self, line: str) -> dict:
        self.p.stdin.write(line + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def close(self) -> None:
        try:
            self.p.stdin.write("quit\n")
            self.p.stdin.flush()
        except OSError:
            pass
        self.p.wait(5)


def norm_py(c):
    if c is None:
        return None
    folder, sel = c
    return {"folder": folder, "selected": list(sel)}


class Compare:
    def __init__(self, exe: str) -> None:
        self.rust = Rust(exe)
        self.py = ShellExplorer()
        self.rust_us: list[int] = []
        self.py_ms: list[float] = []
        self.rows: list[dict] = []

    def read(self) -> tuple[object, object, int, float]:
        t = time.perf_counter()
        p = norm_py(self.py.current())
        py_ms = (time.perf_counter() - t) * 1000
        r = self.rust.ask("read")
        self.rust_us.append(r["us"])
        self.py_ms.append(py_ms)
        return p, r["current"], r["us"], py_ms

    def check(self, label: str, expected="skip") -> bool:
        p, r, us, py_ms = self.read()
        same = as_long(p) == in_order(r)
        ok_expected = expected == "skip" or in_order(r) == as_long(expected)
        row = {
            "scenario": label,
            "same": same,
            "as_expected": ok_expected,
            "rust_us": us,
            "py_ms": round(py_ms, 2),
            "rust": r,
            "python": p,
        }
        if expected != "skip":
            row["expected"] = expected
        self.rows.append(row)
        mark = "OK " if same and ok_expected else "NG "
        print(f"{mark} {label:<40} rust {us / 1000:6.2f}ms  py {py_ms:6.2f}ms  {short(r)}")
        if not same:
            print(f"     python: {short(p)}")
        if not ok_expected:
            print(f"     expected: {short(expected)}")
        return same and ok_expected


def long_name(p: str) -> str:
    """8.3 short names (Explorer reports them past 260 characters) -> long names."""
    try:
        return win32api.GetLongPathNameW("\\\\?\\" + p).removeprefix("\\\\?\\")
    except Exception:  # noqa: BLE001 - not a file path
        return p


def as_long(c):
    """For comparing with the expected answer: long names, selection order ignored
    (Explorer lists the selection in view order)."""
    if not isinstance(c, dict) or c["folder"] is None:
        return c
    return {"folder": long_name(c["folder"]), "selected": sorted(long_name(s) for s in c["selected"])}


def in_order(c):
    """The new reader's answer as it is (its paths must be long already), selection order ignored."""
    if not isinstance(c, dict) or c["folder"] is None:
        return c
    return {"folder": c["folder"], "selected": sorted(c["selected"])}


def short(c) -> str:
    if c is None:
        return "None（前面はエクスプローラーではない）"
    if not isinstance(c, dict):
        return str(c)
    folder = c["folder"]
    if folder is None:
        return "フォルダ無し（特殊な場所）"
    rel = folder.replace(str(FIX), "<fix>")
    if len(rel) > 60:
        rel = rel[:28] + "…" + rel[-28:]
    return f"{rel} 選択 {len(c['selected'])} 件"


# --- driving Explorer (only windows this script opened) ---

shell = None


def windows():
    out = []
    for w in shell.Windows():
        with contextlib.suppress(Exception):  # IE leftovers, closing windows
            out.append((int(w.HWND), w))
    return out


def folder_of(w) -> str:
    try:
        return str(w.Document.Folder.Self.Path)
    except Exception:  # noqa: BLE001
        return ""


def open_window(path: Path):
    before_h = {h for h, _ in windows()}
    subprocess.Popen(["explorer.exe", str(path)])
    want = str(path).lower()
    for _ in range(100):
        time.sleep(0.1)
        for h, w in windows():
            if h not in before_h and folder_of(w).lower() == want:
                return h, w
    raise RuntimeError(f"Explorer did not open {path}")


def wait_folder(w, path: str, timeout: float = 5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if long_name(folder_of(w)).lower() == path.lower():
            time.sleep(0.3)  # let the view settle
            return True
        time.sleep(0.1)
    return False


def foreground(hwnd: int) -> bool:
    for _ in range(5):
        # An Alt tap lets a background process take the foreground.
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        with contextlib.suppress(Exception):  # refused; checked just below
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.4)
        if win32gui.GetForegroundWindow() == hwnd:
            return True
    return False


def keys(hwnd: int, *vks: int) -> bool:
    """Press a key combination, only if `hwnd` is the foreground window."""
    if win32gui.GetForegroundWindow() != hwnd:
        print("     (skipped keys: foreground is not the test window)")
        return False
    for vk in vks:
        win32api.keybd_event(vk, 0, 0, 0)
    for vk in reversed(vks):
        win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.6)
    return True


def select(w, names: list[str]) -> None:
    doc = w.Document
    folder = doc.Folder
    if not names:
        first = folder.Items().Item(0)
        doc.SelectItem(first, 4)  # deselect others ...
        doc.SelectItem(first, 0)  # ... and this one
    for i, n in enumerate(names):
        item = folder.ParseName(n)
        doc.SelectItem(item, 1 | (4 if i == 0 else 0) | 8)
    time.sleep(0.4)


def exp(folder: Path | None, names: list[str] = ()) -> dict:
    if folder is None:
        return {"folder": None, "selected": []}
    return {"folder": str(folder), "selected": [str(folder / n) for n in names]}


def auto(c: Compare) -> None:
    global shell
    shell = win32com.client.Dispatch("Shell.Application")
    opened = []
    try:
        ja = FIX / "日本語のフォルダ"
        h, w = open_window(ja)
        opened.append(w)
        assert foreground(h), "could not bring the test window to the front"
        c.check("日本語・選択なし", exp(ja))
        select(w, ["写真 001.jpg"])
        c.check("日本語・1 件", exp(ja, ["写真 001.jpg"]))
        select(w, ["写真 002.jpg", "写真 005.jpg", "写真 010.jpg"])
        c.check("日本語・3 件", exp(ja, ["写真 002.jpg", "写真 005.jpg", "写真 010.jpg"]))

        for sub, names in [
            ("空白 入り の 名前", ["動画 a b.mp4", " 先頭に空白.jpg"]),
            ("絵文字😀と濁点が", ["顔 😀.jpg", "家族👨‍👩‍👧.jpg"]),
            ("サロゲート\U00020bb7野家", ["\U00020bb7.jpg"]),
            ("全角　ＡＢＣ（１）", ["ｶﾀｶﾅ半角.jpg"]),
        ]:
            f = FIX / sub
            w.Navigate2(str(f))
            if not wait_folder(w, str(f)):
                print(f"NG  could not open {sub}")
                continue
            c.check(f"{sub[:12]}・選択なし", exp(f))
            select(w, names)
            c.check(f"{sub[:12]}・{len(names)} 件", exp(f, names))

        deep = max((p for p in FIX.joinpath("長いパス").rglob("*") if p.is_dir()), key=lambda p: len(str(p)))
        w.Navigate2(str(deep))
        if wait_folder(w, str(deep)):
            c.check(f"260 文字超（{len(str(deep))} 文字）・選択なし", exp(deep))
            raw = c.rows[-1]["rust"]["folder"]
            print(f"     Explorer reports {len(raw)} characters{' (8.3 short names)' if '~' in raw else ''}")
            select(w, ["奥の写真 01.jpg", "奥の写真 02.jpg"])
            c.check("260 文字超・2 件", exp(deep, ["奥の写真 01.jpg", "奥の写真 02.jpg"]))
        else:
            print(f"NG  Explorer could not open the {len(str(deep))}-character folder: {folder_of(w)}")
            c.check("260 文字超（開けず）")

        thousand = FIX / "千件"
        w.Navigate2(str(thousand))
        if wait_folder(w, str(thousand), 10):
            select(w, ["0001.jpg", "0500.jpg", "1000.jpg"])
            c.check("千件・3 件", exp(thousand, ["0001.jpg", "0500.jpg", "1000.jpg"]))
            if keys(h, win32con.VK_CONTROL, ord("A")):
                time.sleep(0.5)
                c.check("千件・Ctrl+A（1,000 件 > 500 → 選択なし）", exp(thousand))

        for label, target in [("ごみ箱", "shell:RecycleBinFolder"), ("PC", "shell:MyComputerFolder")]:
            w.Navigate2(target)
            time.sleep(1.5)
            c.check(f"{label}（特殊な場所）", exp(None))

        # Tabs (Windows 11): a second tab in the same window.
        w.Navigate2(str(ja))
        wait_folder(w, str(ja))
        if foreground(h) and keys(h, win32con.VK_CONTROL, ord("T")):
            time.sleep(1.0)
            tabs = [x for hh, x in windows() if hh == h]
            new = [x for x in tabs if folder_of(x).lower() != str(ja).lower()]
            if len(tabs) >= 2 and new:
                sp = FIX / "空白 入り の 名前"
                new[0].Navigate2(str(sp))
                wait_folder(new[0], str(sp))
                time.sleep(0.5)
                c.check("タブ 2 つ・新しいタブが前", exp(sp))
                if keys(h, win32con.VK_CONTROL, win32con.VK_SHIFT, win32con.VK_TAB):
                    time.sleep(0.5)
                    c.check("タブ 2 つ・最初のタブへ戻す", exp(ja))
                if keys(h, win32con.VK_CONTROL, win32con.VK_TAB):
                    time.sleep(0.5)
                    c.check("タブ 2 つ・また新しいタブへ", exp(sp))
            else:
                print(f"--  tabs: Ctrl+T did not make a second tab ({len(tabs)} tab(s))")

        # Navigate2 from Rust: the window read last moves; Python then sees it there.
        target = FIX / "サロゲート\U00020bb7野家"
        c.read()  # makes this window Rust's "last"
        nav = c.rust.ask(f"nav {target}")
        time.sleep(1.5)
        c.check(f"Rust の Navigate2（{nav.get('navigated')}{nav.get('error', '')}）", exp(target))

        # The desktop / taskbar in front.
        tray = win32gui.FindWindow("Shell_TrayWnd", None)
        if tray and foreground(tray):
            c.check("タスクバーが前（エクスプローラーではない）", None)
        else:
            print("--  could not bring the taskbar to the front")

        # Closing while reading: no crash, every answer is a valid shape.
        foreground(h)
        for hh, x in windows():
            if hh == h:
                with contextlib.suppress(Exception):  # already closing
                    x.Quit()
        crashes = 0
        for _ in range(10):
            try:
                c.read()
            except Exception as e:  # noqa: BLE001
                crashes += 1
                print(f"NG  read while closing: {e!r}")
            time.sleep(0.05)
        print(f"{'OK ' if crashes == 0 else 'NG '} 閉じる最中に 10 回読む（落ちた回数 {crashes}）")
        opened.clear()
    finally:
        for w in opened:
            with contextlib.suppress(Exception):  # closed meanwhile
                w.Quit()


def watch(c: Compare, seconds: float) -> None:
    last = object()
    end = time.time() + seconds
    while time.time() < end:
        p, r, us, py_ms = c.read()
        if (p, r) != last:
            mark = "OK " if p == r else "NG "
            print(f"{mark} rust {us / 1000:6.2f}ms py {py_ms:6.2f}ms  {short(r)}")
            if p != r:
                print(f"     python: {short(p)}")
            last = (p, r)
        time.sleep(0.5)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe")
    ap.add_argument("--auto", action="store_true")
    ap.add_argument("--seconds", type=float, default=60)
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    pythoncom.CoInitialize()
    c = Compare(a.exe)
    try:
        if a.auto:
            auto(c)
        else:
            watch(c, a.seconds)
    finally:
        c.rust.close()
    us = sorted(c.rust_us)
    if us:
        p95 = us[min(len(us) - 1, int(len(us) * 0.95))]
        print(
            f"Rust: {len(us)} 回 中央値 {statistics.median(us) / 1000:.2f}ms 95% 点 {p95 / 1000:.2f}ms 最大 {us[-1] / 1000:.2f}ms"
            f" / Python: 中央値 {statistics.median(c.py_ms):.2f}ms 最大 {max(c.py_ms):.2f}ms"
        )
    if c.rows:
        bad = [r for r in c.rows if not (r["same"] and r["as_expected"])]
        print(f"場面 {len(c.rows)} / 一致しない・期待と違う {len(bad)}")
        RESULTS.parent.mkdir(parents=True, exist_ok=True)
        with RESULTS.open("a", encoding="utf-8") as f:
            for r in c.rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
