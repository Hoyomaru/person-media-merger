from __future__ import annotations

import json
import os
import shutil
import sqlite3
import unicodedata
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from pmm.config import Root, Settings, default_settings
from pmm.db import open_db
from pmm.fs.fingerprint import full_hash, video_fp
from pmm.fs.winmove import MoveResult, move_no_replace
from pmm.move.executor import _recover, execute_batch
from pmm.move.journal import Journal
from pmm.move.planner import plan_retreat
from pmm.move.snapshot import SnapshotRequired, SnapshotStatus


class FakeSnapshot:
    def __init__(self, ok: bool = True, message: str = "ok"):
        self.ok, self.message, self.calls = ok, message, 0

    def check(self, now: datetime | None = None) -> SnapshotStatus:
        self.calls += 1
        return SnapshotStatus(self.ok, "auto-1" if self.ok else None, None, self.message)


class Env:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        roots = []
        for name, kind in (("person", "person"), ("unsorted", "unsorted"), ("genre", "genre")):
            p = tmp_path / name
            p.mkdir()
            roots.append(Root(name, str(p), kind))
        self.settings: Settings = replace(default_settings(roots), data_dir=tmp_path / "data")
        self.conn = open_db(self.settings.data_dir / "pmm.sqlite")
        self.group_id = 0

    def root(self, name: str) -> Path:
        return Path(next(r.path for r in self.settings.roots if r.name == name))

    def add(self, root: str, rel: str, data: bytes, kind: str = "image", parent: int | None = None) -> int:
        path = self.root(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if kind == "image":
            fp = full_hash(str(path))
        elif kind == "video":
            a = self.settings.analysis
            fp = video_fp(str(path), len(data), a.video_fp_points, a.video_fp_chunk_bytes)
        else:
            fp = None
        cur = self.conn.execute(
            "INSERT INTO files(root, rel_path, kind, parent_id, size, fp) VALUES (?,?,?,?,?,?)",
            (root, rel, kind, parent, len(data), fp),
        )
        self.conn.commit()
        return cur.lastrowid

    def group(self, retreat: list[int], keep: list[int] | None = None, status: str = "decided") -> int:
        """A group with the given retreat members. keep=None adds a fresh keep file of its own;
        keep=[] makes a group with no keep member at all."""
        if keep is None:
            self.keeps = getattr(self, "keeps", 0) + 1
            keep = [self.add(self.settings.roots[0].name, f"_keeps/k{self.keeps}.dat", f"keep-{self.keeps}".encode())]
        gid = self.conn.execute("INSERT INTO dup_groups(kind, status) VALUES ('exact', ?)", (status,)).lastrowid
        for fid in retreat:
            self.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'retreat')", (gid, fid))
        for fid in keep:
            self.conn.execute("INSERT INTO dup_members(group_id, file_id, role) VALUES (?,?,'keep')", (gid, fid))
        self.conn.commit()
        return gid

    def plan(self, retreat: list[int], kind: str = "dup_retreat") -> int:
        return plan_retreat(self.conn, self.settings, [self.group(retreat)], kind)

    def ops(self, batch_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM move_ops WHERE batch_id=? ORDER BY seq", (batch_id,)).fetchall()

    def run(self, batch_id: int, mover=move_no_replace, snap=None):
        return execute_batch(self.conn, self.settings, batch_id, snap or FakeSnapshot(), mover)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def dup_dir(env: Env, root: str) -> Path:
    return env.root(root) / "_重複退避"


def test_plan_retreat_paths_and_sidecars(env: Env):
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    srt = env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    env.add("person", "a/keep.mp4", b"other", kind="video")
    batch = env.plan([x])
    ops = env.ops(batch)
    assert [o["seq"] for o in ops] == [1, 2]
    assert [o["file_id"] for o in ops] == [x, srt]
    assert ops[0]["dst"] == str(dup_dir(env, "person") / "a" / "x.mp4")
    assert ops[1]["dst"] == str(dup_dir(env, "person") / "a" / "x.srt")
    assert ops[0]["src"] == str(env.root("person") / "a" / "x.mp4")
    assert ops[0]["fp"].count(":") == 1 and not ops[0]["fp"].startswith("b2:")
    assert ops[1]["fp"].startswith("b2:")  # sidecar hashed at plan time
    assert {o["state"] for o in ops} == {"planned"}
    row = env.conn.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
    assert row["state"] == "planned" and row["kind"] == "dup_retreat" and row["created_at"]


def test_plan_retreat_framegrab_dirname_and_retreat_base(env: Env, tmp_path: Path):
    base = tmp_path / "elsewhere"
    roots = (Root("person", str(env.root("person")), "person", str(base)),)
    env.settings = replace(env.settings, roots=roots)
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f], kind="framegrab_retreat")
    assert env.ops(batch)[0]["dst"] == str(base / "_フレーム切り抜き退避" / "x.jpg")


def test_plan_only_decided_groups_retreat_members_and_no_double_planning(env: Env):
    a = env.add("person", "a.jpg", b"a")
    b = env.add("person", "b.jpg", b"b")
    keep = env.add("person", "k.jpg", b"k")
    nofp = env.add("person", "n.jpg", b"n")
    env.conn.execute("UPDATE files SET fp=NULL WHERE id=?", (nofp,))
    open_group = env.group([b], status="open")
    g = env.group([a, nofp], keep=[keep])
    batch = plan_retreat(env.conn, env.settings, [open_group, g], "dup_retreat")
    ops = {o["file_id"]: o for o in env.ops(batch)}
    assert set(ops) == {a, nofp}
    assert ops[a]["state"] == "planned"
    assert (ops[nofp]["state"], ops[nofp]["reason"]) == ("skipped", "no_fingerprint")
    # a is in an unfinished batch -> a second plan must not plan it again
    second = plan_retreat(env.conn, env.settings, [g], "dup_retreat")
    again = {o["file_id"]: o for o in env.ops(second)}
    assert (again[a]["state"], again[a]["reason"]) == ("skipped", "already_planned")


def test_execute_moves_and_records_created_dirs(env: Env):
    f = env.add("person", "a/b/x.jpg", b"img")
    batch = env.plan([f])
    rep = env.run(batch)
    dst = dup_dir(env, "person") / "a" / "b" / "x.jpg"
    assert rep.done == 1 and rep.skipped == [] and rep.ambiguous == []
    assert dst.read_bytes() == b"img" and not (env.root("person") / "a/b/x.jpg").exists()
    dirs = env.conn.execute("SELECT path, depth FROM created_dirs WHERE batch_id=? ORDER BY depth", (batch,)).fetchall()
    assert [d["path"] for d in dirs] == [
        str(dup_dir(env, "person")),
        str(dup_dir(env, "person") / "a"),
        str(dup_dir(env, "person") / "a" / "b"),
    ]
    assert [d["depth"] for d in dirs] == [len(Path(d["path"]).parts) for d in dirs]
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0] == "done"
    assert env.ops(batch)[0]["state"] == "done"


def test_existing_dir_not_recorded_as_created(env: Env):
    (dup_dir(env, "person") / "a").mkdir(parents=True)
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    assert env.conn.execute("SELECT COUNT(*) FROM created_dirs").fetchone()[0] == 0


def test_existing_name_gets_suffix_not_overwritten(env: Env):
    d = dup_dir(env, "person") / "a"
    d.mkdir(parents=True)
    (d / "x.mp4").write_bytes(b"old1")
    (d / "X (2).MP4").write_bytes(b"old2")
    f = env.add("person", "a/x.mp4", b"new", kind="video")
    batch = env.plan([f])
    rep = env.run(batch)
    assert rep.done == 1
    assert (d / "x.mp4").read_bytes() == b"old1"
    assert (d / "X (2).MP4").read_bytes() == b"old2"
    assert (d / "x (3).mp4").read_bytes() == b"new"


def test_existing_name_nfd_variant_counts_as_taken(env: Env):
    nfc = "が.jpg"
    nfd = unicodedata.normalize("NFD", nfc)
    d = dup_dir(env, "person")
    d.mkdir()
    (d / nfd).write_bytes(b"old")
    f = env.add("person", nfc, b"new")
    env.run(env.plan([f]))
    assert (d / nfd).read_bytes() == b"old"
    assert (d / "が (2).jpg").read_bytes() == b"new"


def test_sidecar_follows_parent_suffix(env: Env):
    d = dup_dir(env, "person") / "a"
    d.mkdir(parents=True)
    (d / "x.mp4").write_bytes(b"old")
    x = env.add("person", "a/x.mp4", b"new", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    rep = env.run(env.plan([x]))
    assert rep.done == 2
    assert (d / "x (2).mp4").read_bytes() == b"new"
    assert (d / "x (2).srt").read_bytes() == b"subs"


def test_sidecar_name_taken_is_skipped_not_renamed(env: Env):
    d = dup_dir(env, "person")
    d.mkdir()
    (d / "x.srt").write_bytes(b"someone else's")
    x = env.add("person", "x.mp4", b"new", kind="video")
    env.add("person", "x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    rep = env.run(batch)
    assert rep.done == 1 and rep.skipped == [(env.ops(batch)[1]["id"], "sidecar_name_taken")]
    assert (d / "x.srt").read_bytes() == b"someone else's"
    assert (env.root("person") / "x.srt").read_bytes() == b"subs"


def test_sidecar_skipped_with_parent_reason_when_parent_changed(env: Env):
    x = env.add("person", "x.mp4", b"new", kind="video")
    env.add("person", "x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    (env.root("person") / "x.mp4").write_bytes(b"changed!!")  # parent changed since scan
    rep = env.run(batch)
    assert rep.done == 0
    assert [r for _, r in rep.skipped] == ["changed", "changed"]
    assert (env.root("person") / "x.srt").exists()


def test_changed_file_skipped(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    (env.root("person") / "x.jpg").write_bytes(b"edited")
    rep = env.run(batch)
    op = env.ops(batch)[0]
    assert rep.skipped == [(op["id"], "changed")] and op["state"] == "skipped"
    assert (env.root("person") / "x.jpg").read_bytes() == b"edited"
    assert not dup_dir(env, "person").exists()


def test_missing_src_skipped(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    os.remove(env.root("person") / "x.jpg")
    rep = env.run(batch)
    assert rep.skipped == [(env.ops(batch)[0]["id"], "src_missing")]


def test_missing_src_folder_is_skipped_and_the_rest_moves(env: Env):  # 2026-11-29: one folder moved away in
    a = env.add("person", "gone\\x.jpg", b"img")  # Explorer stopped a whole by-person move with error:2
    b = env.add("person", "here\\y.jpg", b"img2")
    batch = env.plan([a, b])
    shutil.rmtree(env.root("person") / "gone")
    rep = env.run(batch)
    ops = {o["file_id"]: o for o in env.ops(batch)}
    assert ops[a]["state"] == "skipped" and ops[a]["reason"] == "src_missing"
    assert ops[b]["state"] == "done" and rep.errors == []


def test_cross_device_skipped_not_copied(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])

    def fake(src, dst):
        return MoveResult.CROSS_DEVICE, 17

    rep = env.run(batch, mover=fake)
    assert rep.skipped == [(env.ops(batch)[0]["id"], "cross_device")] and rep.done == 0
    assert (env.root("person") / "x.jpg").read_bytes() == b"img"
    assert os.listdir(dup_dir(env, "person")) == []  # no copy left behind


def test_exists_from_mover_retries_with_next_name(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    calls = []

    def racing(src, dst):
        calls.append(dst)
        if len(calls) == 1:  # someone creates the name between listing and moving
            Path(dst).write_bytes(b"raced")
            return MoveResult.EXISTS, 80
        return move_no_replace(src, dst)

    rep = env.run(batch, mover=racing)
    d = dup_dir(env, "person")
    assert rep.done == 1
    assert (d / "x.jpg").read_bytes() == b"raced" and (d / "x (2).jpg").read_bytes() == b"img"


def test_snapshot_required_blocks_everything(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    with pytest.raises(SnapshotRequired, match="too old"):
        env.run(batch, snap=FakeSnapshot(ok=False, message="snapshot too old"))
    assert (env.root("person") / "x.jpg").exists() and not dup_dir(env, "person").exists()
    assert not (env.settings.data_dir / "backups").exists()
    assert not (env.settings.data_dir / "journal").exists()
    row = env.conn.execute("SELECT state, db_backup FROM batches WHERE id=?", (batch,)).fetchone()
    assert (row["state"], row["db_backup"]) == ("planned", None)
    assert env.ops(batch)[0]["state"] == "planned"


def test_db_backup_made_before_execution(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    row = env.conn.execute("SELECT db_backup, snapshot_name FROM batches WHERE id=?", (batch,)).fetchone()
    assert row["snapshot_name"] == "auto-1"
    assert Path(row["db_backup"]).parent == env.settings.data_dir / "backups"
    bk = sqlite3.connect(row["db_backup"])
    try:
        assert bk.execute("SELECT state FROM move_ops").fetchone()[0] == "planned"
    finally:
        bk.close()


def _running_ops(env: Env, n: int):
    files = [env.add("person", f"f{i}.jpg", f"data{i}".encode()) for i in range(n)]
    batch = env.plan(files)
    ops = env.ops(batch)
    for o in ops:
        dst = str(dup_dir(env, "person") / os.path.basename(o["src"]))
        env.conn.execute("UPDATE move_ops SET state='running', dst=? WHERE id=?", (dst, o["id"]))
    env.conn.commit()
    dup_dir(env, "person").mkdir(exist_ok=True)
    return batch, env.ops(batch)


def test_recover_running_table(env: Env):
    batch, ops = _running_ops(env, 5)
    d = dup_dir(env, "person")
    # 0: src there, dst absent -> planned (nothing to do)
    # 1: src gone, dst there with matching fp -> done
    os.rename(ops[1]["src"], ops[1]["dst"])
    # 2: both there -> ambiguous
    Path(ops[2]["dst"]).write_bytes(b"data2")
    # 3: neither -> ambiguous
    os.remove(ops[3]["src"])
    # 4: src gone, dst there with a different fp -> ambiguous
    os.remove(ops[4]["src"])
    Path(ops[4]["dst"]).write_bytes(b"different")
    amb = _recover(env.conn, batch, env.settings)[1]  # the first step of execute_batch
    states = [o["state"] for o in env.ops(batch)]
    assert states == ["planned", "done", "ambiguous", "ambiguous", "ambiguous"]
    assert amb == [ops[2]["id"], ops[3]["id"], ops[4]["id"]]
    assert (d / "f1.jpg").read_bytes() == b"data1"


def test_execute_stops_and_reports_ambiguous_without_moving_anything(env: Env):
    batch, ops = _running_ops(env, 2)
    Path(ops[0]["dst"]).write_bytes(b"data0")  # both exist
    rep = env.run(batch)
    assert rep.ambiguous == [ops[0]["id"]] and rep.done == 0
    assert (env.root("person") / "f1.jpg").exists()
    assert env.ops(batch)[1]["state"] == "planned"
    assert not (dup_dir(env, "person") / "f1.jpg").exists()
    assert env.conn.execute("SELECT db_backup FROM batches WHERE id=?", (batch,)).fetchone()[0] is None


class Crash(Exception):
    pass


def test_interrupt_after_rename_before_done_recovers_as_done(env: Env):
    a = env.add("person", "a.jpg", b"AAA")
    b = env.add("person", "b.jpg", b"BBB")
    batch = env.plan([a, b])

    def crashing(src, dst):
        move_no_replace(src, dst)
        raise Crash()  # process "dies" after the rename, before 'done' is recorded

    with pytest.raises(Crash):
        env.run(batch, mover=crashing)
    d = dup_dir(env, "person")
    assert env.ops(batch)[0]["state"] == "running"
    assert (d / "a.jpg").read_bytes() == b"AAA" and not (env.root("person") / "a.jpg").exists()

    real_calls = []

    def counting(src, dst):
        real_calls.append(src)
        return move_no_replace(src, dst)

    rep = env.run(batch, mover=counting)
    states = [o["state"] for o in env.ops(batch)]
    assert states == ["done", "done"] and rep.ambiguous == [] and rep.skipped == []
    assert rep.done == 2  # the recovered op is counted too
    assert real_calls == [str(env.root("person") / "b.jpg")]  # a.jpg was not moved twice
    assert sorted(os.listdir(d)) == ["a.jpg", "b.jpg"]
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0] == "done"


def test_oserror_mid_batch_keeps_rest_planned(env: Env):
    files = [env.add("person", f"f{i}.jpg", f"d{i}".encode()) for i in range(5)]
    batch = env.plan(files)
    n = 0

    def flaky(src, dst):
        nonlocal n
        n += 1
        if n == 3:
            raise OSError(121, "semaphore timeout")
        return move_no_replace(src, dst)

    rep = env.run(batch, mover=flaky)
    ops = env.ops(batch)
    assert [o["state"] for o in ops] == ["done", "done", "skipped", "done", "done"]
    assert ops[2]["reason"] == "error:121"
    assert rep.done == 4 and rep.skipped == [(ops[2]["id"], "error:121")]
    assert (env.root("person") / "f2.jpg").exists()


def test_oserror_after_rename_is_not_called_skipped(env: Env):
    f = env.add("person", "a.jpg", b"AAA")
    batch = env.plan([f])

    def lying(src, dst):
        move_no_replace(src, dst)
        raise OSError(121, "timeout after the rename")

    rep = env.run(batch, mover=lying)
    assert rep.done == 1 and rep.skipped == [] and env.ops(batch)[0]["state"] == "done"


def test_journal_jsonl_mirrors_db(env: Env):
    x = env.add("person", "a/x.mp4", b"vid", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    env.run(batch)
    path = env.settings.data_dir / "journal" / f"batch-{batch}.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert lines and all(
        set(line) == {"op_id", "batch_id", "state", "reason", "dst", "src", "ts"} for line in lines
    )
    assert {line["batch_id"] for line in lines} == {batch}
    last = {}
    for line in lines:
        last[line["op_id"]] = line
    for op in env.ops(batch):
        assert last[op["id"]]["state"] == op["state"] == "done"
        assert last[op["id"]]["dst"] == op["dst"] and last[op["id"]]["src"] == op["src"]
    # 'running' with the chosen dst is journaled before 'done'
    first = [line for line in lines if line["op_id"] == env.ops(batch)[0]["id"]]
    assert [line["state"] for line in first] == ["running", "done"] and first[0]["dst"]


def test_journal_set_state_directly(env: Env, tmp_path: Path):
    f = env.add("person", "x.jpg", b"i")
    batch = env.plan([f])
    op = env.ops(batch)[0]
    j = Journal(env.conn, tmp_path / "j" / "b.jsonl")
    j.set_state(op["id"], "skipped", "why", expect="planned")
    row = env.conn.execute("SELECT state, reason, updated_at FROM move_ops WHERE id=?", (op["id"],)).fetchone()
    assert (row["state"], row["reason"]) == ("skipped", "why") and row["updated_at"]
    assert json.loads((tmp_path / "j" / "b.jsonl").read_text(encoding="utf-8"))["reason"] == "why"


def test_only_move_package_uses_rename():
    src = Path(__file__).resolve().parents[1] / "src" / "pmm"
    banned = ("os.rename(", "os.replace(", "os.renames(", "shutil.move(", "shutil.copy", "MoveFileExW")
    # analysis/thumbs.py atomically replaces its own thumbnail cache files in the tool's data dir
    # (never media or NAS paths); tracked as a concern in the Task 14 report.
    # tags/model.py atomically writes models_dir/siglip2/logit.json (tool data, never media or NAS paths)
    allowed = {Path("move"), Path("fs") / "winmove.py", Path("analysis") / "thumbs.py", Path("tags") / "model.py"}
    offenders = []
    for py in src.rglob("*.py"):
        rel = py.relative_to(src)
        if any(rel == a or a in rel.parents for a in allowed):
            continue
        text = py.read_text(encoding="utf-8")
        offenders += [f"{rel}: {b}" for b in banned if b in text]
    assert offenders == []


def test_move_package_never_copies_or_deletes():
    pkg = Path(__file__).resolve().parents[1] / "src" / "pmm" / "move"
    banned = ("os.rename(", "os.replace(", "shutil.", "os.remove(", "os.unlink(", ".unlink(", "os.rmdir(")
    for py in pkg.glob("*.py"):
        text = py.read_text(encoding="utf-8")
        # undo.py alone may os.rmdir (empty folders the batch itself created); see test_undo.py
        allowed = ("os.rmdir(",) if py.name == "undo.py" else ()
        assert [b for b in banned if b in text and b not in allowed] == [], py.name


def _rename_then(result, code):
    def mover(src, dst):
        move_no_replace(src, dst)
        return result, code

    return mover


@pytest.mark.parametrize("result,code", [(MoveResult.OTHER, 64), (MoveResult.NOT_FOUND, 2)])
def test_failure_result_after_successful_rename_is_done_not_skipped(env: Env, result, code):
    f = env.add("person", "a.jpg", b"AAA")
    batch = env.plan([f])
    rep = env.run(batch, mover=_rename_then(result, code))
    assert rep.done == 1 and rep.skipped == [] and env.ops(batch)[0]["state"] == "done"
    assert (dup_dir(env, "person") / "a.jpg").read_bytes() == b"AAA"


def test_other_result_with_nothing_moved_is_skipped_with_code(env: Env):
    f = env.add("person", "a.jpg", b"AAA")
    batch = env.plan([f])
    rep = env.run(batch, mover=lambda s, d: (MoveResult.OTHER, 64))
    assert rep.skipped == [(env.ops(batch)[0]["id"], "error:64")]
    assert (env.root("person") / "a.jpg").exists()


def _ambiguous_mover(src, dst):
    move_no_replace(src, dst)
    Path(src).write_bytes(b"reappeared")  # src and dst both exist afterwards
    return MoveResult.OTHER, 64


def test_ambiguous_mid_run_stops_batch_and_blocks_replanning(env: Env):
    files = [env.add("person", f"f{i}.jpg", f"d{i}".encode()) for i in range(4)]
    batch = env.plan(files)
    n = 0

    def mover(src, dst):
        nonlocal n
        n += 1
        return _ambiguous_mover(src, dst) if n == 2 else move_no_replace(src, dst)

    rep = env.run(batch, mover=mover)
    ops = env.ops(batch)
    assert [o["state"] for o in ops] == ["done", "ambiguous", "planned", "planned"]
    assert rep.done == 1 and rep.ambiguous == [ops[1]["id"]] and n == 2
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0] == "running"
    again = plan_retreat(env.conn, env.settings, [env.group([files[1]])], "dup_retreat")
    op = env.ops(again)[0]
    assert (op["state"], op["reason"]) == ("skipped", "already_planned")


def test_unreachable_src_stops_batch_and_keeps_rest_planned(env: Env, monkeypatch):
    files = [env.add("person", f"f{i}.jpg", f"d{i}".encode()) for i in range(3)]
    batch = env.plan(files)
    bad = str(env.root("person") / "f1.jpg")
    real_stat = os.stat

    def stat(path, *a, **k):
        if os.fspath(path) == bad:
            raise OSError(121, "semaphore timeout")
        return real_stat(path, *a, **k)

    monkeypatch.setattr(os, "stat", stat)
    rep = env.run(batch)
    monkeypatch.undo()
    ops = env.ops(batch)
    assert [o["state"] for o in ops] == ["done", "planned", "planned"]
    assert rep.done == 1 and rep.skipped == [] and rep.errors == [(ops[1]["id"], "error:121")]
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0] == "running"
    # the next run picks up where it stopped
    rep2 = env.run(batch)
    assert rep2.done == 2 and env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0] == "done"


def test_exists_retry_returns_op_to_planned_in_between(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    calls = []

    def racing(src, dst):
        calls.append(dst)
        if len(calls) == 1:
            Path(dst).write_bytes(b"raced")
            return MoveResult.EXISTS, 80
        return move_no_replace(src, dst)

    env.run(batch, mover=racing)
    path = env.settings.data_dir / "journal" / f"batch-{batch}.jsonl"
    states = [json.loads(x)["state"] for x in path.read_text(encoding="utf-8").splitlines()]
    assert states == ["running", "planned", "running", "done"]


def test_missing_files_row_is_skipped(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.conn.execute("PRAGMA foreign_keys=OFF")
    env.conn.execute("DELETE FROM files WHERE id=?", (f,))
    env.conn.commit()
    rep = env.run(batch)
    assert rep.skipped == [(env.ops(batch)[0]["id"], "file_row_missing")]


def test_unknown_and_finished_batches_are_rejected(env: Env):
    with pytest.raises(ValueError):
        env.run(999)
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    with pytest.raises(ValueError):
        env.run(batch)


def test_name_too_long_is_skipped(env: Env):
    name = "あ" * 83 + ".jpg"  # 253 bytes: fits, but " (2)" would not
    d = dup_dir(env, "person")
    d.mkdir()
    (d / name).write_bytes(b"old")
    f = env.add("person", name, b"new")
    batch = env.plan([f])
    rep = env.run(batch)
    assert rep.skipped == [(env.ops(batch)[0]["id"], "name_too_long")]
    assert (d / name).read_bytes() == b"old" and (env.root("person") / name).exists()


def test_shared_retreat_dir_keeps_the_root_name(env: Env, tmp_path: Path):
    shared = tmp_path / "倉庫"
    shared.mkdir()
    env.settings = replace(env.settings, move=replace(env.settings.move, retreat_dir=str(shared)))
    x = env.add("person", "a/x.jpg", b"img-x")
    y = env.add("unsorted", "a/x.jpg", b"img-y")  # same relative path under another root: must not collide
    batch = env.plan([x, y])
    dst = {o["file_id"]: o["dst"] for o in env.ops(batch)}
    assert dst[x] == str(shared / "_重複退避" / "person" / "a" / "x.jpg")
    assert dst[y] == str(shared / "_重複退避" / "unsorted" / "a" / "x.jpg")
    f = env.add("person", "g.jpg", b"grab")
    fb = env.plan([f], kind="framegrab_retreat")
    assert env.ops(fb)[0]["dst"] == str(shared / "_フレーム切り抜き退避" / "person" / "g.jpg")
    env.run(batch)
    assert (shared / "_重複退避" / "person" / "a" / "x.jpg").read_bytes() == b"img-x"
    assert (shared / "_重複退避" / "unsorted" / "a" / "x.jpg").read_bytes() == b"img-y"
    assert not (env.root("person") / "a" / "x.jpg").exists()


def test_shared_retreat_dir_is_the_anchor_for_recovery(env: Env, tmp_path: Path):
    from pmm.move.verify import anchors_of

    shared = tmp_path / "倉庫"
    shared.mkdir()
    env.settings = replace(env.settings, move=replace(env.settings.move, retreat_dir=str(shared)))
    x = env.add("person", "x.jpg", b"img")
    op = env.ops(env.plan([x]))[0]
    assert anchors_of(env.conn, env.settings, op) == (str(shared), str(env.root("person")))


def test_ops_moved_before_the_shared_retreat_dir_keep_their_own_anchor(env: Env, tmp_path: Path):
    from pmm.move.verify import anchors_of

    x = env.add("person", "x.jpg", b"img")
    op = env.ops(env.plan([x]))[0]  # planned under the root's own retreat folder
    shared = tmp_path / "倉庫"
    shared.mkdir()
    env.settings = replace(env.settings, move=replace(env.settings.move, retreat_dir=str(shared)))
    assert anchors_of(env.conn, env.settings, op) == (str(env.root("person")), str(env.root("person")))


def _count_listdir(monkeypatch, folder: Path) -> list[str]:
    seen: list[str] = []
    real = os.listdir

    def counting(path="."):
        if os.path.normcase(os.path.normpath(str(path))) == os.path.normcase(os.path.normpath(str(folder))):
            seen.append(str(path))
        return real(path)

    monkeypatch.setattr(os, "listdir", counting)
    return seen


def test_destination_folder_is_listed_once_per_run(env: Env, monkeypatch):
    """The names of a destination folder are read once per run and kept up to date, not read
    again before every file (O(N^2) names over SMB); names the run itself gave still get suffixes."""
    files = [env.add("person", f"IMG_{i}.jpg", f"img-{i}".encode()) for i in range(5)]
    files.append(env.add("person", "sub/IMG_0.jpg", b"other"))  # its own folder: listed once as well
    d = dup_dir(env, "person")
    d.mkdir(parents=True)
    (d / "IMG_1.jpg").write_bytes(b"there before")
    seen = _count_listdir(monkeypatch, d)
    rep = env.run(env.plan(files))
    assert rep.done == 6 and len(seen) == 1
    assert (d / "IMG_1.jpg").read_bytes() == b"there before" and (d / "IMG_1 (2).jpg").read_bytes() == b"img-1"
    assert all((d / f"IMG_{i}.jpg").read_bytes() == f"img-{i}".encode() for i in (0, 2, 3, 4))


def test_name_taken_by_another_program_during_the_run_is_read_again(env: Env):
    """A name another program puts into a folder after the run listed it: the mover refuses (EXISTS) and the
    folder is read again, so nothing is overwritten and the file takes the next free name."""
    a = env.add("person", "a.jpg", b"img-a")
    b = env.add("person", "b.jpg", b"img-b")
    d = dup_dir(env, "person")

    def outside(src, dst):
        result = move_no_replace(src, dst)
        if Path(dst).name == "a.jpg":
            (d / "b.jpg").write_bytes(b"outside")  # not through this run
        return result

    rep = env.run(env.plan([a, b]), mover=outside)
    assert rep.done == 2
    assert (d / "b.jpg").read_bytes() == b"outside" and (d / "b (2).jpg").read_bytes() == b"img-b"


def _cut_off(monkeypatch, gone: Path):
    """Everything under `gone` stops answering, as a share cut off from the network does (WinError 53)."""
    key = os.path.normcase(str(gone))
    real_stat, real_mkdir, real_listdir = os.stat, os.mkdir, os.listdir

    def check(path):
        if os.path.normcase(os.fspath(path)).startswith(key):
            raise OSError(53, "The network path was not found", str(path))

    monkeypatch.setattr(os, "stat", lambda p, *a, **k: (check(p), real_stat(p, *a, **k))[1])
    monkeypatch.setattr(os, "mkdir", lambda p, *a, **k: (check(p), real_mkdir(p, *a, **k))[1])
    monkeypatch.setattr(os, "listdir", lambda p=".": (check(p), real_listdir(p))[1])


def test_destination_share_cut_off_stops_the_batch(env: Env, tmp_path: Path, monkeypatch):
    """A retreat_dir share that no longer answers stops the batch with the rest left planned
    (as an undo does), instead of skipping every remaining op one by one and ending 'done'."""
    shared = tmp_path / "倉庫"
    shared.mkdir()
    env.settings = replace(env.settings, move=replace(env.settings.move, retreat_dir=str(shared)))
    files = [env.add("person", f"a/f{i}.jpg", f"d{i}".encode()) for i in range(3)]
    batch = env.plan(files)
    _cut_off(monkeypatch, shared)
    rep = env.run(batch)
    assert rep.done == 0 and rep.skipped == [] and [r for _, r in rep.errors] == ["error:53"]
    assert [o["state"] for o in env.ops(batch)] == ["planned"] * 3
    assert env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0] == "running"
    assert all((env.root("person") / "a" / f"f{i}.jpg").exists() for i in range(3))


def test_one_unusable_destination_folder_is_skipped_and_the_rest_go_on(env: Env, monkeypatch):
    """The other side of A-8: when the folders above still answer, only that op is skipped."""
    a = env.add("person", "a/x.jpg", b"img-a")
    b = env.add("person", "b/y.jpg", b"img-b")
    batch = env.plan([a, b])
    bad = dup_dir(env, "person") / "a"
    real_mkdir = os.mkdir

    def refuse(path, *args, **kw):
        if os.path.normcase(os.fspath(path)) == os.path.normcase(str(bad)):
            raise PermissionError(13, "Access is denied", str(path))
        return real_mkdir(path, *args, **kw)

    monkeypatch.setattr(os, "mkdir", refuse)
    rep = env.run(batch)
    assert rep.done == 1 and [r for _, r in rep.skipped] == ["error:13"] and rep.errors == []
    assert (dup_dir(env, "person") / "b" / "y.jpg").read_bytes() == b"img-b"


def test_a_sidecar_keeps_its_middle_part_whatever_the_case():
    """Windows names ignore case: "img_1.JPG.xmp" belongs to "IMG_1.JPG" and keeps its ".JPG" part. It used to
    lose it ("IMG_1 (2).xmp") and could clash with an "IMG_1.xmp" sidecar."""
    from pmm.move.verify import sidecar_name

    assert sidecar_name(r"a\img_1.JPG.xmp", r"a\IMG_1.JPG", "IMG_1 (2).JPG") == "IMG_1 (2).JPG.xmp"
    assert sidecar_name(r"a\IMG_1.JPG.xmp", r"a\IMG_1.JPG", "IMG_1 (2).JPG") == "IMG_1 (2).JPG.xmp"
    assert sidecar_name(r"a\IMG_1.srt", r"a\IMG_1.mp4", "IMG_1 (2).mp4") == "IMG_1 (2).srt"
