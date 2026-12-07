"""pmm menu: pick a command by number instead of remembering it (spec: menu and progress, 3).

The screen shows which settings file is in use (production or test), the state, and one suggested next step
(Enter runs it). It is drawn with rich (spec: menu look); only this package imports rich.
A command runs as a child process in the same window; Ctrl+C stops the child only and the menu comes back.
The review app opens in a window of its own so the menu stays usable.
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import TextIO
from collections.abc import Callable

from rich import box as _box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from pmm.menu.items import MAIN, OTHER, Item, item_for
from pmm.menu.state import MenuState, diff_line, read_state, recommend, state_rows, tag_model_present

PROD, TEST = "config.toml", "config-test.toml"
CHOICE_FILE = ".pmm-menu.json"


BOX = _box.ROUNDED  # one place to switch to plain ASCII (_box.ASCII2) if a window draws the lines too wide
MAX_WIDTH = 80


# exit codes of a command stopped by Ctrl+C: pmm's own 130, and Windows' STATUS_CONTROL_C_EXIT (0xC000013A)
STOPPED_CODES = {130, 0xC000013A, 0xC000013A - (1 << 32)}


def choice_file(project_dir: Path) -> Path:
    return Path(project_dir) / CHOICE_FILE


def _load_choice(project_dir: Path) -> str:
    try:
        name = json.loads(choice_file(project_dir).read_text(encoding="utf-8")).get("config")
    except (OSError, ValueError, AttributeError):
        return PROD
    return name if name in (PROD, TEST) else PROD


def _save_choice(project_dir: Path, name: str) -> None:
    try:
        choice_file(project_dir).write_text(json.dumps({"config": name}), encoding="utf-8")
    except OSError:  # remembering is a nicety
        pass


def _load_settings(path: Path):
    from pmm.config import load_settings

    return load_settings(path)


def _enable_color(out: TextIO) -> bool:
    try:
        if not out.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k.SetConsoleMode(h, mode.value | 0x0004))  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except Exception:  # noqa: BLE001 - an old console: no colours
        return False


def default_runner(argv: list[str]) -> int:
    """Run `pmm <argv>` in this window and wait. Ctrl+C reaches the child too; the menu just keeps waiting."""
    p = subprocess.Popen([sys.executable, "-m", "pmm", *argv])
    while True:
        try:
            return p.wait()
        except KeyboardInterrupt:
            continue


def port_in_use(port: int) -> bool:
    """Something answers on 127.0.0.1:port (the review app is already open)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


SERVE_OPEN = ("確認画面はもう開いています（別の窓）。ブラウザのタブが閉じていたら、その窓を Ctrl+C で閉じてから"
              "もう一度選んでください")
PROD_CONFIRM = "本番（config.toml）に切り替えます。よろしいですか？ [y/N]: "
LIMIT_ASK = "件数（空のまま Enter で決まった数、b でやめる）: "


def drop_pending_keys() -> None:
    """Forget keys typed while a command ran, so a stray Enter cannot start the recommended step on its own."""
    if sys.platform != "win32":
        return
    try:
        if not sys.stdin.isatty():
            return
        import msvcrt

        while msvcrt.kbhit():
            msvcrt.getwch()
    except Exception:  # noqa: BLE001, S110 - a nicety: never fail the menu over it
        pass


def default_opener(argv: list[str]) -> None:
    flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    subprocess.Popen([sys.executable, "-m", "pmm", *argv], creationflags=flags)


class _Menu:
    def __init__(self, project_dir: Path, input_fn, runner, opener, out: TextIO, port_open=port_in_use):
        self.dir = Path(project_dir)
        self.input, self.runner, self.opener, self.out = input_fn, runner, opener, out
        self.port_open = port_open
        self.before: MenuState | None = None  # the state just before a main command, for the diff line
        self.color = _enable_color(out)
        self.config = _load_choice(self.dir)
        self.notes: list[str] = []  # lines shown once on the next screen (it clears what was said before)
        if self.color:
            import shutil

            width = min(MAX_WIDTH, shutil.get_terminal_size((MAX_WIDTH, 24)).columns)
        else:
            width = MAX_WIDTH
        # not a console (tests, a file): no colour and no screen clearing, so the text can be compared
        enc = (getattr(out, "encoding", None) or "utf-8").lower().replace("-", "")
        # a redirect on Windows writes cp932, which has no ▶ or —; rich already swaps the box lines itself
        self.mark, self.dash = ("▶", "—") if enc.startswith("utf") else (">", "-")
        self.console = Console(file=out, width=width, force_terminal=self.color, no_color=not self.color,
                               color_system="auto" if self.color else None, legacy_windows=False,
                               markup=False, highlight=False, emoji=False)

    def say(self, text="") -> None:
        self.console.print(text, soft_wrap=True)
        self.out.flush()

    def ask(self, prompt: str, interrupt_cancels: bool = False) -> str | None:
        """The answer, "" for Enter, or None at the end of input (or on Ctrl+C when `interrupt_cancels`)."""
        while True:
            try:
                return self.input(prompt).strip()
            except EOFError:
                return None
            except KeyboardInterrupt:
                self.say()
                if interrupt_cancels:
                    return None
                self.say("q で終わります")

    @property
    def config_path(self) -> Path:
        return self.dir / self.config

    def _state(self) -> tuple[MenuState, bool]:
        if not self.config_path.exists():
            return MenuState(problem=f"設定ファイル {self.config} がありません"), False
        try:
            settings = _load_settings(self.config_path)
        except Exception as e:  # noqa: BLE001 - a bad settings file: say why, keep the menu usable
            return MenuState(problem=f"設定ファイル {self.config} を読めません（{e}）"), False
        return read_state(settings), tag_model_present(settings)

    def screen(self) -> str:
        """Clear and draw the whole menu; the recommended command ("" for none)."""
        st, model = self._state()
        prod = self.config == PROD
        if self.color:
            self.console.clear()
        title = Text.assemble(("pmm メニュー", "bold"), "  ",
                              ("【本番】", "bold red") if prod else ("【テスト】", "bold yellow"), f" {self.config}")
        if st.problem:
            body = Text(st.problem)
        else:
            body = Table(box=None, show_header=False, padding=(0, 2, 0, 0))
            body.add_column(style="bold", no_wrap=True)
            body.add_column()
            for head, value in state_rows(st, model):
                body.add_row(head, value)
        self.console.print(Panel(body, title=title, title_align="left", box=BOX, border_style="" if prod else "yellow",
                                 padding=(0, 1)))
        if self.before is not None:
            line = diff_line(self.before, st)
            self.before = None
            if line:
                self.notes.insert(0, line)
        for note in self.notes:
            self.say(Text(note, style="cyan"))
        self.notes = []
        cmd, why = recommend(st, model)
        self.say()
        if cmd:
            item = item_for(cmd)
            self.say(Text.assemble((f"{self.mark} おすすめ  ", "bold green"), (f"{item.key} {item.label}", "bold green"),
                                   f" {self.dash} {why}   ", ("[Enter で実行]", "green")))
        elif why:
            self.say(Text(f"おすすめ: {why}", style="dim"))
        self.say()
        self._items(MAIN)
        self.say(Text("  t 本番／テストを切り替える    q 終わる", style="dim"))
        return cmd

    def _items(self, items: list[Item]) -> None:
        """One table for every group, so the columns line up; a group's name heads its rows."""
        table = Table(box=None, show_header=False, padding=(0, 1), pad_edge=False)
        table.add_column(justify="right", style="bold cyan", min_width=3, no_wrap=True)
        table.add_column()
        table.add_column(style="dim", no_wrap=True)
        group = None
        for item in items:
            if item.group != group:
                if group is not None or item.group:  # no blank row above an unnamed first group
                    table.add_row("", Text(item.group, style="bold") if item.group else "", "")
                group = item.group
            table.add_row(item.key, item.label, " ".join(item.cmd) if item.cmd else "")
        self.console.print(table)
        self.say()

    def _ask_limit(self) -> str | None:
        """"" for the usual number, the number typed, or None to give up (b, or the end of input)."""
        while True:
            n = self.ask(LIMIT_ASK, interrupt_cancels=True)
            if n is None or n.lower() == "b":
                return None
            if n == "":
                return n
            if n.isdecimal() and int(n) > 0:  # not isdigit(): "²" is a digit that int() refuses
                return str(int(n))
            self.say("件数は 1 以上の数字で入れてください")

    def _serve_is_open(self) -> bool:
        """The review app already answers on its port; False when the settings (so the port) cannot be read."""
        try:
            port = _load_settings(self.config_path).web.port
        except Exception:  # noqa: BLE001 - a bad settings file: the review app is just not open
            return False
        return self.port_open(port)

    def run_item(self, item: Item, diff: bool = True) -> None:
        argv = [*item.cmd, "--config", str(self.config_path)]
        if item.ask_limit:
            n = self._ask_limit()
            if n is None:
                return
            if n:
                argv += ["--limit", n]
        if item.own_window:
            if item.cmd[0] != "serve":
                self.opener(argv)
                self.notes.append("人物さがしの窓を開きました（閉じるときはその窓の ×）")
                return
            if self._serve_is_open():
                self.notes.append(SERVE_OPEN)
                return
            self.opener(argv)
            self.notes.append("確認画面を別の窓で開きました（閉じるときはその窓で Ctrl+C）")
            return
        if diff:
            before, _ = self._state()
            self.before = None if before.problem else before
        self.say(f"--- {item.label} を始めます ---")
        try:
            rc = self.runner(argv)
        except KeyboardInterrupt:
            rc = None
        if rc is None or rc in STOPPED_CODES:
            self.say("止めました。もう一度選べば続きから進みます")
        elif rc == 0:
            self.say(f"--- {item.label} が終わりました ---")
        else:
            self.say(f"--- 止まりました（コード {rc}） ---")
        self.ask("Enter でメニューに戻る")

    def other(self) -> None:
        if self.color:
            self.console.clear()
        self.console.print(Panel(Text("統計や計測など、ふだんは使わないもの"), title=Text("その他", style="bold"),
                                 title_align="left", box=BOX, padding=(0, 1)))
        self._items(OTHER)
        self.say(Text("  b 戻る", style="dim"))
        got = self.ask("番号を選んでください: ")
        if got is None or got in ("", "b"):
            return
        item = next((i for i in OTHER if i.key == got), None)
        if item is None:
            self.notes.append("その番号はありません")
            return
        self.run_item(item, diff=False)

    def loop(self) -> int:
        while True:
            try:
                done = self.step()
            except KeyboardInterrupt:  # e.g. a second Ctrl+C while the state is being read
                self.say()
                self.say("q で終わります")
                continue
            if done:
                return 0

    def step(self) -> bool:
        """One screen and one choice; True when the owner quits."""
        rec = self.screen()
        drop_pending_keys()
        got = self.ask("番号を選んでください（Enter でおすすめ）: " if rec else "番号を選んでください: ")
        if got is None or got.lower() == "q":
            return True
        if got == "" and rec:
            got = item_for(rec).key
        if got.lower() == "t":
            if self.config == TEST and (self.ask(PROD_CONFIRM, interrupt_cancels=True) or "").lower() != "y":
                self.notes.append("本番には切り替えませんでした")
                return False
            self.config = TEST if self.config == PROD else PROD
            _save_choice(self.dir, self.config)
            return False
        item = next((i for i in MAIN if i.key == got), None)
        if item is None:
            if got:
                self.notes.append("その番号はありません")
            return False
        if item.cmd is None:
            self.other()
        else:
            self.run_item(item)
        return False


def run_menu(project_dir: Path, input_fn: Callable[[str], str] = input, runner=None, opener=None,
             out: TextIO | None = None, port_open: Callable[[int], bool] | None = None) -> int:
    return _Menu(project_dir, input_fn, runner or default_runner, opener or default_opener,
                 out or sys.stdout, port_open or port_in_use).loop()
