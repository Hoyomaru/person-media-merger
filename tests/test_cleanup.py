"""Cleaning up the folders moves emptied (spec 2026-11-23-empty-folders-design)."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from pmm.config import PeopleSettings, Root, default_settings
from pmm.db import open_db
from pmm.cleanup import CleanupBusy, Folder, clean, emptied_folders

NOW = "2026-11-23T12:00:00"


class Env:
    def __init__(self, tmp_path: Path):
        self.base = tmp_path
        roots = []
        for name, kind in (("Pre", "unsorted"), ("P", "person"), ("G", "genre")):
            p = tmp_path / name
            p.mkdir()
            roots.append(Root(name, str(p), kind))
        target = tmp_path / "T"
        target.mkdir()
        s = default_settings(roots)
        self.settings = replace(s, data_dir=tmp_path / "data",
                                people=replace(PeopleSettings(), target_dir=str(target)))
        self.conn = open_db(tmp_path / "data" / "pmm.sqlite")
        self.batch = self.conn.execute(
            "INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, 'done')", (NOW,)).lastrowid
        self.seq = 0

    def path(self, root: str, rel: str = "") -> Path:
        p = Path(next(r.path for r in self.settings.roots if r.name == root))
        return p / rel if rel else p

    def moved(self, root: str, rel: str, state: str = "done", make_dir: bool = True) -> str:
        """A file once at root\\rel that a move took away (its folder made on disk, the file not)."""
        src = self.path(root, rel)
        if make_dir:
            src.parent.mkdir(parents=True, exist_ok=True)
        fid = self.conn.execute("INSERT INTO files(root, rel_path, kind) VALUES (?,?, 'image')", (root, rel)).lastrowid
        self.seq += 1
        self.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?,?,?,?,?,?)",
                          (self.batch, self.seq, fid, str(src), str(self.base / "T" / "x" / Path(rel).name), state))
        self.conn.commit()
        return str(src)

    def rels(self, group: str) -> list[tuple[str, str]]:
        return [(f.root, f.rel) for f in emptied_folders(self.conn, self.settings)[group]]


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.conn.close()


def test_a_folder_a_move_emptied_is_listed(env):
    env.moved("Pre", "X\\a.jpg")
    got = emptied_folders(env.conn, env.settings)
    assert [(f.root, f.rel, f.junk) for f in got["empty"]] == [("Pre", "X", ())]
    assert got["junk"] == []
    assert isinstance(got["empty"][0], Folder) and Path(got["empty"][0].path) == env.path("Pre", "X")


def test_its_emptied_parents_are_listed_too(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    assert env.rels("empty") == [("Pre", "X"), ("Pre", "X\\Y")]


def test_a_folder_with_another_file_is_not_listed(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    (env.path("Pre", "X") / "keep.jpg").write_bytes(b"1")
    assert env.rels("empty") == [("Pre", "X\\Y")]


def test_junk_only_goes_to_its_own_group(env):
    env.moved("Pre", "X\\a.jpg")
    (env.path("Pre", "X") / "THUMBS.DB").write_bytes(b"1")
    (env.path("Pre", "X") / "sub").mkdir()
    got = emptied_folders(env.conn, env.settings)
    assert [(f.rel, f.junk) for f in got["junk"]] == [("X", ("THUMBS.DB",))]
    assert got["empty"] == []


def test_junk_in_a_subfolder_is_named_with_it(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    (env.path("Pre", "X\\Y") / "desktop.ini").write_bytes(b"1")
    got = emptied_folders(env.conn, env.settings)
    assert [(f.rel, f.junk) for f in got["junk"]] == [("X", ("Y\\desktop.ini",)), ("X\\Y", ("desktop.ini",))]


@pytest.mark.parametrize("state", ["planned", "undone", "skipped"])
def test_moves_not_done_give_no_candidate(env, state):
    env.moved("Pre", "X\\a.jpg", state=state)
    assert env.rels("empty") == []


def test_out_of_scope_roots_and_root_folders_are_never_listed(env):
    env.moved("Pre", "a.jpg")  # in the root folder itself
    env.moved("G", "X\\a.jpg")  # a genre root
    target = Path(env.settings.people.target_dir)
    (target / "人物不明" / "X").mkdir(parents=True)
    env.moved("人物", "人物不明\\X\\a.jpg")  # the target root and its unknown-person place
    retreat = env.settings.move.retreat_dup_dirname
    env.moved("Pre", f"X\\{retreat}\\a.jpg")  # a retreat folder: neither it nor X (it holds it) is offered
    assert env.rels("empty") == [] and env.rels("junk") == []


def test_case_and_separator_give_one_candidate(env):
    env.moved("Pre", "X\\a.jpg")
    src = env.path("Pre", "x/b.jpg")
    fid = env.conn.execute("INSERT INTO files(root, rel_path, kind) VALUES ('Pre', 'x/b.jpg', 'image')").lastrowid
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, state) VALUES (?, 99, ?, ?, 'd', 'done')",
                     (env.batch, fid, str(src).replace("\\", "/")))
    env.conn.commit()
    assert env.rels("empty") == [("Pre", "X")]


def test_a_dir_move_lists_the_parent(env):
    env.path("Pre", "X").mkdir()
    env.conn.execute("INSERT INTO dir_ops(batch_id, seq, src, dst, state) VALUES (?, 1, ?, 'd', 'done')",
                     (env.batch, str(env.path("Pre", "X\\Moved"))))
    env.conn.commit()
    assert env.rels("empty") == [("Pre", "X")]


def test_a_folder_gone_from_disk_is_not_listed(env):
    env.moved("Pre", "X\\a.jpg", make_dir=False)
    assert env.rels("empty") == []


# --- removing the picked folders ---

def rows(env) -> list[tuple]:
    return [tuple(r) for r in env.conn.execute("SELECT run, root, path, removed_files FROM cleaned_dirs ORDER BY id")]


def test_removes_deepest_first_and_records(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    x, y = env.path("Pre", "X"), env.path("Pre", "X\\Y")
    got = clean(env.conn, env.settings, [(str(x), False), (str(y), False)], NOW)
    assert not x.exists() and not y.exists()
    assert got["skipped"] == [] and [Path(p) for p in got["removed"]] == [y, x]
    assert [(r[0], r[1], Path(r[2]), r[3]) for r in rows(env)] == [(NOW, "Pre", y, "[]"), (NOW, "Pre", x, "[]")]


def test_each_folder_is_recorded_before_the_next_is_removed(env, monkeypatch):
    # a run cut short (the power, the process) must still know the folders it removed: an undo makes them again
    import sqlite3

    import pmm.cleanup as cleanup

    env.moved("Pre", "X\\a.jpg")
    env.moved("Pre", "Z\\b.jpg")
    seen: list[int] = []
    real = cleanup._remove

    def look_first(path, *a):
        other = sqlite3.connect(env.base / "data" / "pmm.sqlite")  # what a later run would find
        seen.append(other.execute("SELECT count(*) FROM cleaned_dirs").fetchone()[0])
        other.close()
        return real(path, *a)
    monkeypatch.setattr(cleanup, "_remove", look_first)
    clean(env.conn, env.settings, [(str(env.path("Pre", "X")), False), (str(env.path("Pre", "Z")), False)], NOW)
    assert seen == [0, 1]


def test_picking_the_parent_records_the_folders_inside_too(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    clean(env.conn, env.settings, [(str(env.path("Pre", "X")), False)], NOW)
    assert {Path(r[2]) for r in rows(env)} == {env.path("Pre", "X"), env.path("Pre", "X\\Y")}


def test_a_new_file_since_the_page_stops_that_branch(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    picks = [(str(env.path("Pre", "X")), False), (str(env.path("Pre", "X\\Y")), False)]
    (env.path("Pre", "X\\Y") / "b.jpg").write_bytes(b"1")  # after the page was shown
    got = clean(env.conn, env.settings, picks, NOW)
    assert env.path("Pre", "X\\Y\\b.jpg").exists()
    assert sorted((Path(s["path"]), s["reason"]) for s in got["skipped"]) == sorted(
        [(env.path("Pre", "X"), "not_candidate"), (env.path("Pre", "X\\Y"), "not_candidate")])
    assert rows(env) == []


def test_a_file_appearing_between_the_check_and_the_removal_is_kept(env, monkeypatch):
    import pmm.cleanup as cleanup

    env.moved("Pre", "X\\a.jpg")
    x = env.path("Pre", "X")
    real = cleanup.emptied_folders

    def listed_then_changed(conn, settings, under=None, everything=False):
        got = real(conn, settings, under, everything)
        (x / "b.jpg").write_bytes(b"1")
        return got
    monkeypatch.setattr(cleanup, "emptied_folders", listed_then_changed)
    got = clean(env.conn, env.settings, [(str(x), False)], NOW)
    assert (x / "b.jpg").exists() and got["skipped"] == [{"path": str(x), "reason": "changed"}]


def test_junk_needs_its_ok(env):
    env.moved("Pre", "X\\a.jpg")
    (env.path("Pre", "X") / "Thumbs.db").write_bytes(b"1")
    got = clean(env.conn, env.settings, [(str(env.path("Pre", "X")), False)], NOW)
    assert (env.path("Pre", "X") / "Thumbs.db").exists()
    assert got["skipped"] == [{"path": str(env.path("Pre", "X")), "reason": "junk_not_allowed"}]


def test_junk_ok_removes_only_listed_names(env):
    env.moved("Pre", "X\\Y\\a.jpg")
    (env.path("Pre", "X") / "Thumbs.db").write_bytes(b"1")
    (env.path("Pre", "X\\Y") / ".DS_Store").write_bytes(b"1")
    got = clean(env.conn, env.settings, [(str(env.path("Pre", "X")), True)], NOW)
    assert not env.path("Pre", "X").exists()
    assert sorted(Path(p).name for p in got["files"]) == [".DS_Store", "Thumbs.db"]
    assert {(Path(r[2]).name, r[3]) for r in rows(env)} == {("X", '["Thumbs.db"]'), ("Y", '[".DS_Store"]')}


def test_refused_while_a_batch_runs(env):
    from pmm.move.claim import claim_batch

    env.moved("Pre", "X\\a.jpg")
    running = env.conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, 'running')",
                               (NOW,)).lastrowid
    env.conn.commit()
    with claim_batch(env.conn, env.settings, running, "execute"):
        with pytest.raises(CleanupBusy):
            clean(env.conn, env.settings, [(str(env.path("Pre", "X")), False)], NOW)
    assert env.path("Pre", "X").exists()


def test_a_batch_stopped_midway_does_not_block(env):
    env.moved("Pre", "X\\a.jpg")
    env.conn.execute("INSERT INTO batches(kind, created_at, state) VALUES ('person_move', ?, 'running')", (NOW,))
    env.conn.commit()
    got = clean(env.conn, env.settings, [(str(env.path("Pre", "X")), False)], NOW)
    assert got["skipped"] == [] and not env.path("Pre", "X").exists()


def test_a_path_not_listed_now_is_refused(env):
    env.moved("Pre", "X\\a.jpg")
    other = env.path("Pre", "Z")
    other.mkdir()
    got = clean(env.conn, env.settings, [(str(env.path("Pre")), False), (str(other), False)], NOW)
    assert env.path("Pre").exists() and other.exists()
    assert [s["reason"] for s in got["skipped"]] == ["not_candidate", "not_candidate"]


def test_the_cleanup_removes_only_through_its_two_calls():
    """The one place the tool removes anything outside an undo: junk files by name and empty folders."""
    text = (Path(__file__).resolve().parents[1] / "src" / "pmm" / "cleanup.py").read_text(encoding="utf-8")
    banned = ("os.rename(", "os.replace(", "shutil.", "os.unlink(", ".unlink(", "rmtree")
    assert [b for b in banned if b in text] == []
    assert text.count("os.remove(") == 1 and text.count("os.rmdir(") == 1


# --- final review fixes ---

def dir_op_whose_parent_was_cleaned(env, recorded: bool) -> tuple[int, Path, Path]:
    """A folder move Pre\\X\\Moved -> T\\Moved already done, then Pre\\X removed (by the cleanup when recorded)."""
    src, dst = env.path("Pre", "X\\Moved"), env.base / "T" / "Moved"
    dst.mkdir(parents=True)
    (dst / "a.jpg").write_bytes(b"a")
    op = env.conn.execute("INSERT INTO dir_ops(batch_id, seq, src, dst, state) VALUES (?, 1, ?, ?, 'done')",
                          (env.batch, str(src), str(dst))).lastrowid
    if recorded:
        env.conn.execute("INSERT INTO cleaned_dirs(run, root, path) VALUES (?, 'Pre', ?)", (NOW, str(src.parent)))
    env.conn.commit()
    return op, src, dst


def test_undoing_a_folder_move_recreates_its_cleaned_parent(env):
    from pmm.fs.winmove import move_no_replace
    from pmm.move.dirmove import undo_dir_ops

    op, src, dst = dir_op_whose_parent_was_cleaned(env, recorded=True)
    out = undo_dir_ops(env.conn, env.settings, env.base / "data" / "j.jsonl", env.batch, move_no_replace)
    assert out == [] and (src / "a.jpg").read_bytes() == b"a" and not dst.exists()
    assert env.conn.execute("SELECT restored_at FROM cleaned_dirs").fetchone()[0] is not None


def test_undoing_a_folder_move_whose_parent_the_owner_removed_says_so(env):
    from pmm.fs.winmove import move_no_replace
    from pmm.move.dirmove import undo_dir_ops

    op, src, dst = dir_op_whose_parent_was_cleaned(env, recorded=False)
    out = undo_dir_ops(env.conn, env.settings, env.base / "data" / "j.jsonl", env.batch, move_no_replace)
    assert out == [(op, "src_dir_missing")] and (dst / "a.jpg").exists() and not src.parent.exists()


def test_a_junction_keeps_its_folder(env, tmp_path):
    import subprocess

    env.moved("Pre", "X\\a.jpg")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Thumbs.db").write_bytes(b"t")
    link = env.path("Pre", "X") / "link"
    if subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True).returncode:
        pytest.skip("no junctions here")
    assert env.rels("empty") == [] and env.rels("junk") == []
    got = clean(env.conn, env.settings, [(str(env.path("Pre", "X")), True)], NOW)
    assert (outside / "Thumbs.db").exists() and link.exists()
    assert got["removed"] == []


def test_under_limits_the_candidates(env):
    a = env.moved("Pre", "X\\Y\\a.jpg")
    env.moved("Pre", "Z\\b.jpg")
    x = str(env.path("Pre", "X"))
    got = emptied_folders(env.conn, env.settings, under=[x])
    assert [(f.root, f.rel) for f in got["empty"]] == [("Pre", "X"), ("Pre", "X\\Y")]
    out = clean(env.conn, env.settings, [(x, True), (str(env.path("Pre", "Z")), True)], NOW, under=[x.lower()])
    assert not os.path.exists(x) and env.path("Pre", "Z").is_dir()
    assert {s["reason"] for s in out["skipped"]} == {"not_candidate"} and a


# 「全部を調べる」(spec 2026-11-23-empty-folders 2: added 2026-12-02): every folder of the person and Pre roots,
# also the ones that were empty before any move; only the highest empty folder of a branch is offered


def test_everything_finds_folders_no_move_emptied(env):
    (env.path("Pre", "zzold") / "empty").mkdir(parents=True)
    (env.path("P", "kept")).mkdir()
    (env.path("P", "kept") / "a.jpg").write_bytes(b"x")
    (env.path("P", "junky")).mkdir()
    (env.path("P", "junky") / "Thumbs.db").write_bytes(b"x")
    assert env.rels("empty") == []  # the moves alone know none of them
    got = emptied_folders(env.conn, env.settings, everything=True)
    assert [(f.root, f.rel) for f in got["empty"]] == [("Pre", "zzold")]  # not old\empty too: it goes with old
    assert [(f.root, f.rel) for f in got["junk"]] == [("P", "junky")]


def test_everything_leaves_out_genre_target_retreats_and_links(env, tmp_path):
    (env.path("G", "e")).mkdir()
    (tmp_path / "T" / "e").mkdir()
    (env.path("P", "_重複退避")).mkdir()
    got = emptied_folders(env.conn, env.settings, everything=True)
    assert got["empty"] == [] and got["junk"] == []


def test_everything_can_be_cleaned_with_the_same_flag(env):
    (env.path("Pre", "zzold") / "empty").mkdir(parents=True)
    path = str(env.path("Pre", "zzold"))
    refused = clean(env.conn, env.settings, [(path, False)], NOW)
    assert refused["skipped"] == [{"path": path, "reason": "not_candidate"}]
    out = clean(env.conn, env.settings, [(path, False)], NOW, everything=True)
    assert sorted(out["removed"]) == sorted([path, str(env.path("Pre", "zzold") / "empty")])
    assert not os.path.exists(path)


def test_the_page_offers_everything_only_when_asked(env, make_web_client):
    (env.path("Pre", "zzold")).mkdir()
    env.conn.commit()  # the Env's batch row: the page writes through another connection
    from tests.test_move import FakeSnapshot

    web = make_web_client(env.settings, env.settings.data_dir / "pmm.sqlite", FakeSnapshot())
    page = web.get("/moves/empty-folders").text
    assert 'href="/moves/empty-folders?all=1"' in page and "zzold" not in page
    page = web.get("/moves/empty-folders?all=1").text
    assert "zzold" in page and 'data-all-folders="1"' in page
    path = str(env.path("Pre", "zzold"))
    r = web.post("/moves/empty-folders", json={"picks": [{"path": path, "junk": False}], "all": True})
    assert r.status_code == 200 and r.json()["removed"] == [path]
