"""The menu's state block and its one recommendation (spec: menu and progress, 3.4 and 3.5). Read-only."""
from __future__ import annotations

import dataclasses
import os
import sqlite3

import pytest

from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.menu.state import MenuState, diff_line, read_state, recommend, state_rows


@pytest.fixture
def settings(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return dataclasses.replace(default_settings([Root("R", str(root), "unsorted")]), data_dir=tmp_path / "data")


def _db(settings):
    return open_db(settings.data_dir / "pmm.sqlite")


def _file(conn, rel, kind="image", state="done", analyzed="2026-11-17T10:00:00"):
    conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state, analyzed_at) VALUES ('R', ?, ?, ?, ?)",
                 (rel, kind, state, analyzed if state == "done" else None))


def test_state_counts(settings):
    conn = _db(settings)
    _file(conn, "a.jpg", state="pending")
    _file(conn, "b.jpg", state="pending")
    _file(conn, "c.mp4", kind="video", state="error")
    _file(conn, "d.jpg")
    conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', 'open')")
    conn.execute("INSERT INTO persons(number, created_at) VALUES (1, 'x')")
    conn.execute("INSERT INTO batches(kind, state) VALUES ('person_move', 'running')")
    conn.commit()
    conn.close()
    st = read_state(settings)
    assert st.problem is None
    assert (st.pending, st.errors, st.dups_open, st.uncategorized, st.moves_unfinished) == (2, 1, 1, 1, 1)
    assert st.tags == "未計算"


def test_state_read_only(settings):
    conn = _db(settings)
    _file(conn, "a.jpg")
    conn.commit()
    conn.close()
    path = settings.data_dir / "pmm.sqlite"
    before = (os.stat(path).st_mtime_ns, path.read_bytes())
    read_state(settings)
    assert (os.stat(path).st_mtime_ns, path.read_bytes()) == before


def test_state_connection_cannot_write(settings):
    from pmm.menu.state import _open_ro

    _db(settings).close()
    conn = _open_ro(settings.data_dir / "pmm.sqlite")
    with pytest.raises(sqlite3.OperationalError):  # a read-only connection
        conn.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
    conn.close()


def test_state_missing_db(settings):
    st = read_state(settings)
    assert st.problem and "まだ" in st.problem
    assert not (settings.data_dir / "pmm.sqlite").exists()


def test_state_old_schema(settings):
    conn = _db(settings)
    conn.execute("UPDATE meta SET value='7' WHERE key='schema_version'")
    conn.commit()
    conn.close()
    st = read_state(settings)
    assert st.problem and "版が 7" in st.problem and "a1d5282" in st.problem  # the same words as open_db


def test_state_unreadable(settings):
    settings.data_dir.mkdir(parents=True)
    (settings.data_dir / "pmm.sqlite").write_bytes(b"not a database at all" * 100)
    st = read_state(settings)
    assert st.problem and "読めません" in st.problem


def _st(**kw):
    base = dict(problem=None, files=10, pending=0, errors=0, dups_open=0, dups_unmoved=0, people_open=0,
                uncategorized=0, tags="計算済み", moves_unfinished=0, moves_planned=0,
                last_analyzed="2026-11-17T10:00:00", last_dups="2026-11-17T11:00:00",
                last_people="2026-11-17T12:00:00")
    base.update(kw)
    return MenuState(**base)


CASES = [
    (dict(moves_unfinished=1, pending=5), "serve"),
    (dict(pending=5, dups_open=3), "analyze"),
    (dict(last_dups="2026-11-17T09:00:00", dups_open=3), "dups"),
    (dict(last_dups=None, dups_open=0), "dups"),
    (dict(dups_open=3), "serve"),
    (dict(dups_unmoved=2), "serve"),
    (dict(last_people="2026-11-17T09:00:00", people_open=4), "people"),
    (dict(last_people=None), "people"),
    (dict(people_open=4), "serve"),
    (dict(tags="未計算", structure=True), "tags"),
    (dict(tags="古い", structure=True), "tags"),
    (dict(tags="語彙が変わった", structure=True), "tags"),
    (dict(tags="未計算"), ""),  # spec 2026-11-27-current-flow: no new structure, no tags
    (dict(uncategorized=5, structure=True), "serve"),
    (dict(uncategorized=5), ""),
    (dict(pre_files=7, people_open=4, dups_open=2), "watch"),
    (dict(files=0, last_analyzed=None, last_dups=None, last_people=None), "scan"),
    (dict(lookup_due="none", people_open=4), "lookup"),
    (dict(lookup_due="stale", dups_open=2), "lookup"),
    (dict(pre_due="stale", dups_open=2), "serve"),
    (dict(pre_undecided=3, uncategorized=5, structure=True), "serve"),
    (dict(person_to_move=8, structure=True), "serve"),
    (dict(unknown_to_move=8, structure=True), "serve"),
]


@pytest.mark.parametrize("kw, key", CASES)
def test_recommend_order(kw, key):
    assert recommend(_st(**kw), tag_model_present=True)[0] == key


def test_recommend_no_dups_record_but_groups_exist():
    assert recommend(_st(last_dups=None, dups_open=2), tag_model_present=True)[0] == "serve"


def test_recommend_tags_need_the_model():
    assert recommend(_st(tags="未計算"), tag_model_present=False)[0] == ""


def test_recommend_nothing_to_do():
    key, why = recommend(_st(), tag_model_present=True)
    assert key == "" and "追加分をまとめて取り込む" in why


def test_recommend_with_missing_db():
    st = _st(problem="データベースがまだありません", db_missing=True)
    assert recommend(st, tag_model_present=True)[0] == "scan"


def test_recommend_with_other_problem():
    assert recommend(_st(problem="データベースを読めません"), tag_model_present=True) == ("", "")


@pytest.mark.parametrize("kw, key", CASES + [(dict(), "")])
def test_every_recommendation_is_a_menu_item(kw, key):
    from pmm.menu.app import item_for

    got = recommend(_st(**kw), tag_model_present=True)[0]
    assert got == "" or item_for(got).cmd[0] == got


@pytest.mark.parametrize("kw", [k for k, _ in CASES] + [dict(), dict(dups_unmoved=2, dups_open=0)])
def test_recommend_text_has_no_old_words(kw):
    why = recommend(_st(**kw), tag_model_present=True)[1]
    assert not any(w in why for w in ("退避", "語彙", "未計算", "古い", "未確認"))


def test_missing_db_problem_has_no_number(tmp_path):
    from types import SimpleNamespace

    settings = SimpleNamespace(data_dir=tmp_path)
    st = read_state(settings)
    assert st.db_missing and not any(c.isdigit() for c in st.problem)


@pytest.mark.parametrize("kw, model, head, value", [
    (dict(pending=1234, errors=3), True, "未解析", "1,234件（エラー 3件）"),
    (dict(pending=5), True, "未解析", "5件"),
    (dict(dups_open=56, dups_unmoved=12), True, "重複", "確認待ち 56組 ・ よける移動がまだ 12組"),
    (dict(people_open=140, uncategorized=820, structure=True), True, "人物", "提案の確認待ち 140件 ・ 分類のない人物 820人"),
    (dict(people_open=None, uncategorized=820, structure=True), True, "人物",
     "候補をまだ作っていません ・ 分類のない人物 820人"),
    (dict(people_open=140, uncategorized=820), True, "人物", "提案の確認待ち 140件"),
    (dict(tags="未計算", structure=True), True, "特徴タグ", "まだ付けていません"),
    (dict(tags="計算済み", structure=True), True, "特徴タグ", "付けてあります"),
    (dict(tags="古い", structure=True), True, "特徴タグ", "人物を作り直す前のものです（付け直すとよい）"),
    (dict(tags="語彙が変わった", structure=True), True, "特徴タグ", "タグの一覧が変わりました（付け直すとよい）"),
    (dict(tags="語彙ファイルを読めません", structure=True), True, "特徴タグ", "タグの一覧のファイルを読めません"),
    (dict(tags="未計算", structure=True), False, "特徴タグ", "まだ付けていません（タグ付けに使うモデルがまだありません）"),
    (dict(pre_files=1234), True, "Pre", "写真・動画 1,234件 ・ 人物さがしは作ってあります"),
    (dict(), True, "移動", "途中で止まったものはありません"),
    (dict(moves_unfinished=2, moves_planned=5), True, "移動", "途中で止まったもの 2件 ・ 実行を待つもの 5件"),
    (dict(moves_planned=5), True, "移動", "途中で止まったものはありません ・ 実行を待つもの 5件"),
])
def test_state_rows_words(kw, model, head, value):
    rows = dict(state_rows(_st(**kw), model))
    assert list(rows) == ["未解析", "Pre", "人物", "重複"] + (["特徴タグ"] if kw.get("structure") else []) + ["移動"]
    assert rows[head] == value


def test_diff_changed():
    assert diff_line(MenuState(pending=1234), MenuState(pending=0, dups_open=56)) ==         "前回のコマンドで: 未解析 1,234 → 0 ・ 重複の確認待ち 0 → 56"


def test_diff_tags_and_people_none():
    got = diff_line(MenuState(people_open=None, tags="未計算"), MenuState(people_open=3, tags="計算済み"))
    assert got == "前回のコマンドで: 人物の提案の確認待ち なし → 3 ・ 特徴タグ まだ付けていません → 付けてあります"


def test_diff_unchanged():
    assert diff_line(MenuState(pending=3), MenuState(pending=3)) == "前回のコマンドで: 状態に変わりはありません"


@pytest.mark.parametrize("before, after", [(MenuState(problem="x"), MenuState()), (MenuState(), MenuState(problem="x"))])
def test_diff_skips_problem(before, after):
    assert diff_line(before, after) is None


# spec 2026-11-23-next-step 5.2: the lumps work in its order


def test_lookup_item_is_seven_and_the_window_is_six():  # spec 2026-11-27-current-flow 7
    from pmm.menu.app import MAIN, OTHER, item_for

    assert [(i.key, (i.cmd or ("",))[0]) for i in MAIN] == [
        ("1", "scan"), ("2", "analyze"), ("3", "dups"), ("4", "framegrab"), ("5", "people"), ("6", "watch"),
        ("7", "lookup"), ("8", "update"), ("9", "serve"), ("0", "")]
    assert item_for("lookup").key == "7"
    assert item_for("watch").own_window and item_for("watch").key == "6"
    assert item_for("tags").key == "0→9" and item_for("tags").cmd == ("tags",)
    assert any(i.cmd == ("pre",) for i in OTHER)


def test_decided_dups_no_longer_come_first():
    cmd, why = recommend(_st(people_open=2, dups_open=3), tag_model_present=True)
    assert cmd == "serve" and "人物" in why and "重複" not in why


def test_pre_undecided_is_no_step():  # spec 2026-11-23-pre-lookup 7
    assert recommend(_st(pre_undecided=4), tag_model_present=False)[0] == ""


def test_a_screen_step_names_its_screen():
    assert "割り当て" in recommend(_st(uncategorized=5, structure=True), True)[1]
    assert "人物の移動" in recommend(_st(person_to_move=3, structure=True), True)[1]


@pytest.mark.parametrize("due, words", [("none", "人物さがしをまだ作っていません"),
                                        ("stale", "解析のあとに人物さがしを作り直していません（作り直すとよい）"),
                                        (None, "人物さがしは作ってあります")])
def test_state_rows_lookup(due, words):
    assert dict(state_rows(_st(lookup_due=due), True))["Pre"] == "空です ・ " + words


def _run(conn, run_id, created, question=True, candidate=True):
    conn.execute("INSERT INTO pre_runs(id, created_at, settings_json) VALUES (?, ?, '{}')", (run_id, created))
    q = None
    if question:
        q = conn.execute("INSERT INTO pre_questions(run_id, anchor_file_id, n_tiles, n_files) VALUES (?, 1, 1, 2)",
                         (run_id,)).lastrowid
    if candidate:
        conn.execute("INSERT INTO pre_candidates(run_id, anchor_file_id, approved, n_open, question_id)"
                     " VALUES (?, 1, 0, 2, ?)", (run_id, q))


@pytest.mark.parametrize("make, due", [
    (lambda c: None, "none"),
    (lambda c: _run(c, 1, "2026-11-18T00:00:00", question=False), "old"),
    (lambda c: _run(c, 1, "2026-11-16T00:00:00"), "stale"),
    (lambda c: _run(c, 1, "2026-11-18T00:00:00"), None),
    (lambda c: _run(c, 1, "2026-11-18T00:00:00", question=False, candidate=False), None),  # nothing to ask
])
def test_read_pre_due(settings, make, due):  # Review Focus 1
    conn = _db(settings)
    _file(conn, "a.jpg")
    make(conn)
    conn.commit()
    conn.close()
    assert read_state(settings).pre_due == due


def test_no_pre_root_never_asks_for_pmm_pre(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    s = dataclasses.replace(default_settings([Root("P", str(root), "person")]), data_dir=tmp_path / "data")
    conn = _db(s)
    _file(conn, "a.jpg")
    conn.commit()
    conn.close()
    assert read_state(s).pre_due is None


def _two_roots(tmp_path):
    for n in ("p", "u"):
        (tmp_path / n).mkdir()
    return dataclasses.replace(default_settings([Root("P", str(tmp_path / "p"), "person"),
                                                 Root("U", str(tmp_path / "u"), "unsorted")]),
                               data_dir=tmp_path / "data")


@pytest.mark.parametrize("run_at, due", [(None, "none"), ("2026-11-17T09:00:00", "stale"),
                                         ("2026-11-18T00:00:00", None)])
def test_read_lookup_due(tmp_path, run_at, due):
    s = _two_roots(tmp_path)
    conn = _db(s)
    conn.execute("INSERT INTO files(root, rel_path, kind, analysis_state, analyzed_at)"
                 " VALUES ('U', 'a.jpg', 'image', 'done', '2026-11-17T10:00:00')")
    if run_at:
        conn.execute("INSERT INTO lookup_runs(created_at, settings_json) VALUES (?, '{}')", (run_at,))
    conn.commit()
    conn.close()
    assert read_state(s).lookup_due == due


def test_no_pre_root_never_asks_for_pmm_lookup(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    s = dataclasses.replace(default_settings([Root("P", str(root), "person")]), data_dir=tmp_path / "data")
    conn = _db(s)
    _file(conn, "a.jpg")
    conn.commit()
    conn.close()
    assert read_state(s).lookup_due is None


def test_read_main_pending(settings):  # final review, Important 2
    conn = _db(settings)
    _file(conn, "a.jpg")
    fid = conn.execute("SELECT id FROM files").fetchone()[0]
    conn.execute("INSERT INTO main_pending(file_id, persons, ratios, suggested) VALUES (?, '1,2', '{}', '')", (fid,))
    conn.commit()
    conn.close()
    assert read_state(settings).main_pending == 1
