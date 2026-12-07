"""pmm menu: the screen, switching production / test, running a command and coming back (spec 3)."""
from __future__ import annotations

import io

import pytest

from pmm.menu import app
from pmm.menu.state import MenuState


class Inputs:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt=""):
        self.prompts.append(prompt)
        if not self.answers:
            raise EOFError
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a


@pytest.fixture
def proj(tmp_path, monkeypatch):
    (tmp_path / "config.toml").write_text("", encoding="utf-8")
    (tmp_path / "config-test.toml").write_text("", encoding="utf-8")
    monkeypatch.setattr(app, "_load_settings", lambda path: object())
    monkeypatch.setattr(app, "read_state", lambda s: MenuState(files=5, pending=1234, last_analyzed="2026-11-17T10:00:00"))
    monkeypatch.setattr(app, "tag_model_present", lambda s: False)
    return tmp_path


def _run(proj, inputs, runner=None, opener=None, port_open=lambda port: False):
    out = io.StringIO()
    calls: list[list[str]] = []

    def rec_runner(argv):
        calls.append(argv)
        return runner(argv) if runner else 0

    opened: list[list[str]] = []
    rc = app.run_menu(proj, input_fn=inputs, runner=rec_runner, opener=opener or opened.append, out=out,
                      port_open=port_open)
    return rc, out.getvalue(), calls, opened


def test_screen_shows_mode_state_and_recommendation(proj):
    rc, text, _, _ = _run(proj, Inputs("q"))
    assert rc == 0
    assert "【本番】" in text and "1,234件" in text and "おすすめ" in text and "2 解析する" in text


def test_switch_to_test_persists(proj):
    _run(proj, Inputs("t", "q"))
    _, text, calls, _ = _run(proj, Inputs("2", "", "q"))
    assert "【テスト】" in text
    assert calls == [["analyze", "--config", str(proj / "config-test.toml")]]


def test_runs_selected_command(proj, monkeypatch):
    reads = []
    monkeypatch.setattr(app, "read_state", lambda s: reads.append(1) or MenuState())
    _, text, calls, _ = _run(proj, Inputs("2", "", "q"))
    assert calls == [["analyze", "--config", str(proj / "config.toml")]]
    assert "終わりました" in text and len(reads) == 3  # the screen, just before the command, the screen after


def test_nonzero_exit_message(proj):
    _, text, _, _ = _run(proj, Inputs("3", "", "q"), runner=lambda argv: 1)
    assert "止まりました（コード 1）" in text


def test_run_survives_ctrl_c(proj):
    def boom(argv):
        raise KeyboardInterrupt

    rc, text, calls, _ = _run(proj, Inputs("2", "", "q"), runner=boom)
    assert rc == 0 and "止めました" in text and text.count("pmm メニュー") == 2


def test_ctrl_c_at_prompt_does_not_quit(proj):
    rc, text, _, _ = _run(proj, Inputs(KeyboardInterrupt(), "q"))
    assert rc == 0 and "q で終わります" in text


def test_limit_prompt(proj):
    _, _, calls, _ = _run(proj, Inputs("0", "7", "", "", "0", "7", "50", "", "q"))
    cfg = str(proj / "config.toml")
    assert calls == [["analyze", "--config", cfg], ["analyze", "--config", cfg, "--limit", "50"]]


def test_serve_opens_another_window(proj):
    _, text, calls, opened = _run(proj, Inputs("9", "q"))
    assert calls == [] and opened == [["serve", "--config", str(proj / "config.toml")]]


def test_missing_config(proj, monkeypatch):
    (proj / "config.toml").unlink()
    _, text, calls, _ = _run(proj, Inputs("2", "", "q"))
    assert "config.toml がありません" in text
    assert calls == [["analyze", "--config", str(proj / "config.toml")]]


def test_unknown_choice(proj):
    _, text, calls, _ = _run(proj, Inputs("x", "q"))
    assert calls == [] and "その番号はありません" in text


def test_resolve_op_not_listed():
    every = [i.cmd for i in app.MAIN + app.OTHER if i.cmd]
    assert not any("resolve-op" in c for c in every)


def test_no_control_codes_when_not_tty(proj):
    _, text, _, _ = _run(proj, Inputs("q"))
    assert "\x1b[" not in text


def test_choice_file_is_ignored_by_git():
    from pathlib import Path

    assert ".pmm-menu.json" in (Path(__file__).parents[1] / ".gitignore").read_text(encoding="utf-8")


def test_cli_menu_uses_current_folder(monkeypatch, tmp_path):
    from pmm import cli

    seen = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("pmm.menu.app.run_menu", lambda d: seen.append(d) or 0)
    assert cli.main(["menu"]) == 0
    assert seen == [tmp_path]


def test_ctrl_c_while_drawing_does_not_quit(proj, monkeypatch):
    hits = []

    def state(s):
        hits.append(1)
        if len(hits) == 1:
            raise KeyboardInterrupt
        return MenuState()

    monkeypatch.setattr(app, "read_state", state)
    rc, text, _, _ = _run(proj, Inputs("q"))
    assert rc == 0 and "q で終わります" in text and len(hits) == 2


@pytest.mark.parametrize("code", [130, 3221225786, -1073741510])
def test_stopped_child_reads_as_stopped(proj, code):
    _, text, _, _ = _run(proj, Inputs("2", "", "q"), runner=lambda argv: code)
    assert "止めました" in text and "コード" not in text


def test_shortcut_script_has_bom():
    from pathlib import Path

    data = (Path(__file__).parents[1] / "scripts" / "make_shortcut.ps1").read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")


def test_main_order():
    assert [i.cmd[0] for i in app.MAIN if i.cmd] == ["scan", "analyze", "dups", "framegrab", "people", "watch",
                                                     "lookup", "update", "serve"]
    assert [i.key for i in app.MAIN] == [str(n) for n in range(1, 10)] + ["0"]


def test_enter_runs_recommendation(proj):
    _, _, calls, _ = _run(proj, Inputs("", "", "q"))
    assert calls == [["analyze", "--config", str(proj / "config.toml")]]


def test_enter_without_recommendation_does_nothing(proj, monkeypatch):
    monkeypatch.setattr(app, "read_state", lambda s: MenuState(
        files=5, last_analyzed="2026-11-17T10:00:00", last_dups="2026-11-17T11:00:00",
        last_people="2026-11-17T12:00:00", people_open=0, tags="計算済み"))
    inputs = Inputs("", "q")
    _, text, calls, opened = _run(proj, inputs)
    assert calls == [] and opened == [] and "今やることはありません" in text
    assert inputs.prompts[0] == "番号を選んでください: "


def test_prompt_mentions_enter_when_recommended(proj):
    inputs = Inputs("q")
    _run(proj, inputs)
    assert inputs.prompts == ["番号を選んでください（Enter でおすすめ）: "]


def test_state_words_on_screen(proj, monkeypatch):
    monkeypatch.setattr(app, "read_state", lambda s: MenuState(files=5, dups_open=56, dups_unmoved=12))
    _, text, _, _ = _run(proj, Inputs("q"))
    assert "確認待ち 56組 ・ よける移動がまだ 12組" in text and "空です" in text
    assert "特徴タグ" not in text  # spec 2026-11-27-current-flow: no new structure, no tags row
    assert "退避" not in text and "未計算" not in text


def test_other_screen_lists_items(proj):
    _, text, _, _ = _run(proj, Inputs("0", "b", "q"))
    assert "その他" in text and "環境を確かめる" in text and "check-env" in text


def _choice(proj):
    import json

    return json.loads((proj / ".pmm-menu.json").read_text(encoding="utf-8"))["config"]


def test_switch_to_prod_asks(proj):
    _run(proj, Inputs("t", "q"))
    assert _choice(proj) == "config-test.toml"
    inputs = Inputs("t", "n", "q")
    _, text, _, _ = _run(proj, inputs)
    assert _choice(proj) == "config-test.toml"
    assert "本番（config.toml）に切り替えます。よろしいですか？ [y/N]: " in inputs.prompts
    _run(proj, Inputs("t", "", "q"))
    assert _choice(proj) == "config-test.toml"
    _, text, _, _ = _run(proj, Inputs("t", "y", "q"))
    assert _choice(proj) == "config.toml" and "【本番】" in text


def test_switch_to_test_does_not_ask(proj):
    inputs = Inputs("t", "q")
    _run(proj, inputs)
    assert not any("よろしいですか" in pr for pr in inputs.prompts) and _choice(proj) == "config-test.toml"


def test_prod_confirm_ctrl_c_keeps_test(proj):
    _run(proj, Inputs("t", "q"))
    inputs = Inputs("t", KeyboardInterrupt(), "q")
    rc, _, _, _ = _run(proj, inputs)
    assert rc == 0 and _choice(proj) == "config-test.toml"
    assert inputs.prompts[1] == PROD_CONFIRM and inputs.prompts[2].startswith("番号を選んでください")


def test_limit_ctrl_c_cancels(proj):
    inputs = Inputs("0", "7", KeyboardInterrupt(), "q")
    rc, _, calls, _ = _run(proj, inputs)
    assert rc == 0 and calls == [] and inputs.prompts.count(app.LIMIT_ASK) == 1
    assert inputs.prompts[3].startswith("番号を選んでください")


def test_redirected_cp932_output_does_not_crash(proj):
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="cp932", newline="")
    rc = app.run_menu(proj, input_fn=Inputs("2", "", "q"), runner=lambda a: 0, opener=lambda a: None, out=out,
                      port_open=lambda p: False)
    out.flush()
    assert rc == 0 and "おすすめ".encode("cp932") in raw.getvalue()


def test_pending_keys_dropped_before_each_menu_prompt(proj, monkeypatch):
    order = []
    monkeypatch.setattr(app, "drop_pending_keys", lambda: order.append("drop"))

    def inputs(prompt=""):
        order.append(prompt)
        return {"番": "2", "E": ""}.get(prompt[:1], "q") if len(order) < 6 else "q"

    _run(proj, inputs)
    menu_prompts = [i for i, x in enumerate(order) if x.startswith("番号")]
    assert menu_prompts and all(order[i - 1] == "drop" for i in menu_prompts)


def _with_port(monkeypatch, port=8765):
    from types import SimpleNamespace

    monkeypatch.setattr(app, "_load_settings", lambda path: SimpleNamespace(web=SimpleNamespace(port=port)))


PROD_CONFIRM = "本番（config.toml）に切り替えます。よろしいですか？ [y/N]: "
SERVE_OPEN = "確認画面はもう開いています（別の窓）。ブラウザのタブが閉じていたら、その窓を Ctrl+C で閉じてからもう一度選んでください"


def test_serve_already_open(proj, monkeypatch):
    _with_port(monkeypatch, 9001)
    asked = []
    _, text, _, opened = _run(proj, Inputs("9", "q"), port_open=lambda p: asked.append(p) or True)
    assert opened == [] and asked == [9001] and SERVE_OPEN in text


def test_serve_opens_when_free(proj, monkeypatch):
    _with_port(monkeypatch)
    _, text, _, opened = _run(proj, Inputs("9", "q"), port_open=lambda p: False)
    assert opened == [["serve", "--config", str(proj / "config.toml")]] and SERVE_OPEN not in text


def test_serve_opens_when_settings_unreadable(proj, monkeypatch):
    def bad(path):
        raise ValueError("broken")

    monkeypatch.setattr(app, "_load_settings", bad)
    asked = []
    _, _, _, opened = _run(proj, Inputs("9", "q"), port_open=lambda p: asked.append(p) or True)
    assert asked == [] and opened == [["serve", "--config", str(proj / "config.toml")]]


def test_port_in_use_false_for_closed_port():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]  # bound but not listening: nothing answers
        assert app.port_in_use(port) is False


def test_port_in_use_true_for_listening_port():
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        assert app.port_in_use(sock.getsockname()[1]) is True


def _changing_state(monkeypatch, *states):
    seq = list(states)

    def read(s):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    monkeypatch.setattr(app, "read_state", read)


def test_diff_shown_once_after_command(proj, monkeypatch):
    _changing_state(monkeypatch, MenuState(files=5, pending=1234), MenuState(files=5, pending=1234),
                    MenuState(files=5, pending=0))
    _, text, calls, _ = _run(proj, Inputs("2", "", "", "q"))
    assert len(calls) == 1 and text.count("前回のコマンドで: 未解析 1,234 → 0") == 1


def test_diff_unchanged_after_command(proj):
    _, text, _, _ = _run(proj, Inputs("3", "", "q"))
    assert "前回のコマンドで: 状態に変わりはありません" in text


def test_no_diff_after_other_items(proj):
    _, text, _, _ = _run(proj, Inputs("0", "1", "", "q"))
    assert "前回のコマンドで" not in text


def test_no_diff_after_serve(proj):
    _, text, _, _ = _run(proj, Inputs("9", "q"))
    assert "前回のコマンドで" not in text


def test_limit_retries(proj):
    inputs = Inputs("0", "7", "abc", "0", "50", "", "q")
    _, text, calls, _ = _run(proj, inputs)
    assert calls == [["analyze", "--config", str(proj / "config.toml"), "--limit", "50"]]
    assert text.count("件数は 1 以上の数字で入れてください") == 2
    assert "件数（空のまま Enter で決まった数、b でやめる）: " in inputs.prompts


def test_limit_b_cancels(proj):
    _, _, calls, _ = _run(proj, Inputs("0", "7", "b", "q"))
    assert calls == []


def test_limit_eof_quits_cleanly(proj):
    rc, _, calls, _ = _run(proj, Inputs("0", "7"))
    assert rc == 0 and calls == []


def test_lookup_window_opens_while_the_review_app_is_open(proj):  # final review, Important 2
    _, text, _, opened = _run(proj, Inputs("6", "q"), port_open=lambda p: True)
    assert opened == [["watch", "--config", str(proj / "config.toml")]]
    assert SERVE_OPEN not in text and "人物さがしの窓を開きました" in text and "Ctrl+C" not in text


def test_limit_with_a_digit_that_is_not_0_to_9_asks_again(proj):
    """"²" passes str.isdigit() but not int(): it used to end the menu with a traceback."""
    inputs = Inputs("0", "7", "²", "50", "", "q")
    _, text, calls, _ = _run(proj, inputs)
    assert calls == [["analyze", "--config", str(proj / "config.toml"), "--limit", "50"]]
    assert text.count("件数は 1 以上の数字で入れてください") == 1
