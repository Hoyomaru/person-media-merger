"""Spec 2026-11-23-pre-lookup 5.2: the window follows Explorer (the COM part replaced by a fake)."""
from __future__ import annotations

import os
import sqlite3
from dataclasses import replace

from pmm.config import LookupSettings
from pmm.lookup.index import LookupIndex, Person
from pmm.lookup.window import Watcher

PRE = r"\\HOST\Share\Pre"
X = ("人物別", "X")


def index() -> LookupIndex:
    files = {("Pre", f"a\\f{i}.jpg"): (i, True) for i in range(3)}
    rows = {i: [(X, 0.75, None, None)] for i in range(3)}
    return LookupIndex(roots={"Pre": PRE}, files=files, rows=rows,
                       people={X: Person("X", (r"\\HOST\Share\人物別\X",), "")}, lookup=LookupSettings())


class FakeExplorer:
    def __init__(self, *states):
        self.states = list(states)
        self.went: list[str] = []

    def current(self):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def navigate(self, path):
        self.went.append(path)


def test_tick_only_when_changed():
    w = Watcher(index, FakeExplorer((PRE + r"\a", []), (PRE + r"\a", [])))
    assert w.tick().cands[0].name == "X"
    assert w.tick() is None


def test_not_explorer_keeps_last():
    w = Watcher(index, FakeExplorer((PRE + r"\a", []), None))
    assert w.tick() is not None
    assert w.tick() is None


def test_shell_place_without_path():  # Review Focus 4
    assert Watcher(index, FakeExplorer((None, []))).tick().state == "outside"


def test_reload_failure_keeps_last_index():  # Review Focus 5
    calls = []

    def loader():
        calls.append(1)
        if len(calls) > 1:
            raise sqlite3.OperationalError("database is locked")
        return index()

    w = Watcher(loader, FakeExplorer((PRE + r"\a", [])))
    msg = w.reload()
    assert msg and "読み直せませんでした" in msg
    assert w.tick().cands[0].name == "X"


def test_reload_redraws_and_next_navigates():
    ex = FakeExplorer((PRE + r"\b", []))
    w = Watcher(index, ex)
    w.tick()
    assert w.reload() is None and w.tick() is not None  # the same place is drawn again after a reload
    w.go_next()
    assert ex.went == [PRE + r"\a"]


def test_next_draws_the_new_folder_at_once_and_moves_on():  # final review, Important 1
    files = {("Pre", f"{d}\\f{i}.jpg"): (10 * n + i, True) for n, d in enumerate("abc") for i in range(3)}
    rows = {fid: [(X, 0.75, None, None)] for _, (fid, _) in files.items()}

    def loader():
        return LookupIndex(roots={"Pre": PRE}, files=files, rows=rows,
                           people={X: Person("X", (r"\\HOST\Share\人物別\X",), "")}, lookup=LookupSettings())

    ex = FakeExplorer(None)  # the button click makes the lookup window the front one
    w = Watcher(loader, ex)
    v = w.go_next()
    assert v is not None and v.title == "a" and v.cands[0].name == "X"
    w.go_next()
    assert ex.went == [PRE + r"\a", PRE + r"\b"]


# ---- spec 2026-11-23-lookup-move 5.2: the move and undo buttons (real moves in a temporary folder)


class MoveWorld:
    """A temporary Pre root with two trip folders, every photo alike person P (the person root's folder P)."""

    def __init__(self, tmp_path):
        from pmm.db import open_db
        from tests.test_move import Env

        self.env = Env(tmp_path)
        self.env.settings = replace(self.env.settings, snapshot=replace(self.env.settings.snapshot, max_age_minutes=1440))
        self.pre = str(self.env.root("unsorted"))
        self.dest = str(self.env.root("person") / "P")
        self.ids = {d: [self.env.add("unsorted", f"{d}\\f{i}.jpg", f"{d}-{i}".encode()) for i in range(3)]
                    for d in ("trip1", "trip2")}
        self.db = self.env.settings.data_dir / "pmm.sqlite"
        self.open = lambda: open_db(self.db)

    def load(self) -> LookupIndex:
        files = {("unsorted", rel.lower()): (fid, True) for fid, rel in self.env.conn.execute(
            "SELECT id, rel_path FROM files WHERE root='unsorted' AND present=1 AND kind IN ('image','video')")}
        key = ("person", "P")
        return LookupIndex(roots={"unsorted": self.pre}, files=files,
                           rows={fid: [(key, 0.75, None, None)] for fid, _ in files.values()},
                           people={key: Person("P", (self.dest,), "", self.dest)}, lookup=LookupSettings())

    def watcher(self, ex, snap=None):
        from tests.test_move import FakeSnapshot

        return Watcher(self.load, ex, settings=self.env.settings, snapshot_factory=lambda: snap or FakeSnapshot(),
                       db_opener=self.open)


def test_move_reports_and_goes_next(tmp_path):
    world = MoveWorld(tmp_path)
    ex = FakeExplorer((world.pre + r"\trip1", []), None)
    w = world.watcher(ex)
    v = w.tick()
    out = w.move_to(v.cands[0])
    assert "Pへ 3 件移しました" in out.message and out.undo_ok
    assert out.view is not None and out.view.title == "trip2"
    assert ex.went == [world.pre + r"\trip2"]
    assert sorted(os.listdir(world.dest)) == ["f0.jpg", "f1.jpg", "f2.jpg"]


def test_folder_left_keeps_explorer_here(tmp_path):  # Review Focus 2
    world = MoveWorld(tmp_path)
    (tmp_path / "unsorted" / "trip1" / "memo.txt").write_bytes(b"memo")
    ex = FakeExplorer((world.pre + r"\trip1", []), None)
    w = world.watcher(ex)
    out = w.move_to(w.tick().cands[0])
    assert "まだ何か残っています" in out.message and "3 件移しました" in out.message
    assert ex.went == [] and out.view is not None and out.view.state == "not_imported"


def test_old_snapshot_message(tmp_path):
    from tests.test_move import FakeSnapshot

    world = MoveWorld(tmp_path)
    w = world.watcher(FakeExplorer((world.pre + r"\trip1", []), None), FakeSnapshot(ok=False, message="old"))
    out = w.move_to(w.tick().cands[0])
    assert "スナップショットを取ってください（24 時間以内のものが要ります）" in out.message and not out.undo_ok
    assert sorted(os.listdir(tmp_path / "unsorted" / "trip1")) == ["f0.jpg", "f1.jpg", "f2.jpg"]


def test_busy_message(tmp_path):
    from pmm.move.claim import claim_batch

    world = MoveWorld(tmp_path)
    other = world.env.plan([world.env.add("person", "d\\o.jpg", b"o")])
    w = world.watcher(FakeExplorer((world.pre + r"\trip1", []), None))
    c = w.tick().cands[0]
    with claim_batch(world.env.conn, world.env.settings, other, "execute"):
        out = w.move_to(c)
    assert "ほかの移動が動いています" in out.message and not out.undo_ok


def test_undo_last(tmp_path):
    world = MoveWorld(tmp_path)
    w = world.watcher(FakeExplorer((world.pre + r"\trip1", []), None))
    w.move_to(w.tick().cands[0])
    msg = w.undo_last()
    assert "取り消しました" in msg
    assert sorted(os.listdir(tmp_path / "unsorted" / "trip1")) == ["f0.jpg", "f1.jpg", "f2.jpg"]
    assert ("unsorted", "trip1\\f0.jpg") in w.index.files
    assert "取り消せる移動がありません" in w.undo_last()


def test_undo_that_cannot_bring_everything_back_says_so(tmp_path):
    world = MoveWorld(tmp_path)
    w = world.watcher(FakeExplorer((world.pre + r"\trip1", []), None))
    w.move_to(w.tick().cands[0])
    (tmp_path / "person" / "P" / "f0.jpg").write_bytes(b"edited since the move")  # undo never moves a changed file
    msg = w.undo_last()
    assert "戻せませんでした" in msg and "移動の履歴" in msg
    assert (tmp_path / "person" / "P" / "f0.jpg").read_bytes() == b"edited since the move"


def test_face_loader_cuts_each_face_once_off_the_thread():
    import threading
    import time

    from pmm.lookup.window import FaceLoader

    calls, threads = [], set()

    def crop(src, size):
        calls.append(src)
        threads.add(threading.get_ident())
        return None if src == "gone" else f"jpeg-{src}-{size}".encode()

    loader = FaceLoader(crop, size=56)
    for fid, src in ((1, "a"), (2, "gone"), (1, "a")):
        loader.request(fid, src)
    got: list = []
    deadline = time.monotonic() + 5
    while len(calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.05)
    got += loader.ready()
    loader.close()
    assert calls == ["a", "gone"] and got == [(1, b"jpeg-a-56")]
    assert threading.get_ident() not in threads


def test_faces_are_drawn_as_large_as_the_review_app():
    from pmm.lookup.window import FACE_SIZE
    from pmm.people.face_crop import FACE_PX

    assert FACE_SIZE == FACE_PX == 112  # small squares hid what the original files show


def test_a_saved_window_too_small_for_the_faces_grows_and_keeps_its_place():
    from pmm.lookup.window import MIN_SIZE, fit_geometry

    assert fit_geometry("420x380+1500+600") == f"{MIN_SIZE[0]}x{MIN_SIZE[1]}+1500+600"
    assert fit_geometry("420x380-20-60") == f"{MIN_SIZE[0]}x{MIN_SIZE[1]}-20-60"
    assert fit_geometry("900x700+10+10") == "900x700+10+10"
    assert fit_geometry("junk") == "junk"


# ---- B3 (spec 2026-11-27-lookup-new-person): 「新しい人物として移す」


def test_new_person_moves_into_a_new_folder_and_undoes(tmp_path):
    world = MoveWorld(tmp_path)
    ex = FakeExplorer((world.pre + r"\trip1", []), None)
    w = world.watcher(ex)
    w.tick()
    assert w.new_person_name() == "trip1"
    parent = str(tmp_path / "person")
    out = w.move_new_person(parent, "新しい人")
    assert "新しい人へ 3 件移しました" in out.message and out.undo_ok
    assert sorted(os.listdir(tmp_path / "person" / "新しい人")) == ["f0.jpg", "f1.jpg", "f2.jpg"]
    assert ex.went == [world.pre + r"\trip2"]
    assert "取り消しました" in w.undo_last()
    assert sorted(os.listdir(tmp_path / "unsorted" / "trip1")) == ["f0.jpg", "f1.jpg", "f2.jpg"]


def test_new_person_refuses_without_moving(tmp_path):
    world = MoveWorld(tmp_path)
    w = world.watcher(FakeExplorer((world.pre + r"\trip1", []), None))
    w.tick()
    person = tmp_path / "person"
    (person / "いる人").mkdir(parents=True)
    (person / "_重複退避").mkdir()
    cases = [
        (str(person), "いる人", "もうあります"),
        (str(tmp_path / "unsorted"), "x", "人物別の中から"),
        (str(tmp_path), "x", "人物別の中から"),
        (str(person / "_重複退避"), "x", "人物別の中から"),
        (str(person), "", "名前を入れてください"),
        (str(person), "a/b", "使えない文字"),
        (str(person), "..", "使えない文字"),
        (str(person), "末尾.", "使えない文字"),
        (str(person), "あ" * 90, "長すぎます"),
    ]
    for parent, name, words in cases:
        out = w.move_new_person(parent, name)
        assert words in out.message, (parent, name, out.message)
        assert not out.undo_ok
    assert sorted(os.listdir(tmp_path / "unsorted" / "trip1")) == ["f0.jpg", "f1.jpg", "f2.jpg"]


def test_new_person_name_is_the_opened_folder_even_with_a_selection(tmp_path):
    world = MoveWorld(tmp_path)
    w = world.watcher(FakeExplorer((world.pre + r"\trip2", [world.pre + r"\trip2\f0.jpg"]), None))
    w.tick()
    assert w.new_person_name() == "trip2"
