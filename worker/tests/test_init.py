"""`init` (M5 plan 5.3): a new data_dir in an empty folder, and never anywhere else."""

import sqlite3
import tomllib
from pathlib import Path

import pytest
from conftest import run_worker
from make_media import make_image
from pmm_worker import config, db


@pytest.fixture
def places(tmp_path) -> tuple[Path, Path, Path]:
    out = tmp_path / "新しい data", tmp_path / "nas" / "人物", tmp_path / "nas" / "未整理"
    for p in out:
        p.mkdir(parents=True)
    return out


def test_a_new_data_dir_is_ready_to_scan(protocol, places):
    data, person, unsorted = places
    code, lines, err = run_worker(
        protocol, "init", "--data-dir", data, "--person-root", person, "--unsorted-root", unsorted
    )
    assert code == 0, err
    assert lines[0]["cmd"] == "init" and lines[0]["run_id"] is None
    assert lines[-2]["roots"] == {"人物別": str(person), "Pre": str(unsorted)}
    assert {p.name for p in data.iterdir()} == {"pmm.sqlite", "pmm.toml"}
    settings = config.load(tomllib.loads((data / "pmm.toml").read_text(encoding="utf-8")))
    assert [(r.name, r.kind) for r in settings.roots] == [("人物別", "person"), ("Pre", "unsorted")]

    (person / "山田").mkdir()
    make_image(person / "山田" / "a.jpg")
    code, lines, err = run_worker(protocol, "scan", "--data-dir", data)
    assert code == 0, err
    assert lines[-2]["new"] == 1
    conn = sqlite3.connect(data / db.DB_NAME)
    try:
        assert conn.execute("SELECT command, status FROM worker_runs ORDER BY id").fetchall() == [
            ("init", "done"),
            ("scan", "done"),
        ]
        assert db.face_model(conn) == "face_kprpe"
    finally:
        conn.close()


def test_a_folder_with_anything_in_it_is_refused(protocol, places):
    data, person, _ = places
    (data / "memo.txt").write_text("x", encoding="utf-8")
    code, lines, _err = run_worker(protocol, "init", "--data-dir", data, "--person-root", person)
    assert code == 4 and "空のフォルダ" in lines[-2]["message"]
    assert [p.name for p in data.iterdir()] == ["memo.txt"]


def test_not_in_a_git_repository(protocol, places):
    data, person, _ = places
    (data.parent / ".git").write_text("gitdir: elsewhere", encoding="utf-8")  # as in a worktree
    code, lines, _err = run_worker(protocol, "init", "--data-dir", data, "--person-root", person)
    assert code == 4 and "git" in lines[-2]["message"]
    assert list(data.iterdir()) == []


def test_roots_that_cannot_be_are_refused_and_nothing_is_made(protocol, places):
    data, person, _ = places
    inside = person / "data"
    inside.mkdir()
    for where, root in ((data, person / "none"), (data, Path("人物")), (inside, person)):
        code, lines, _err = run_worker(protocol, "init", "--data-dir", where, "--person-root", root)
        assert code == 4 and lines[-2]["kind"] == "config", root
        assert list(where.iterdir()) == []
