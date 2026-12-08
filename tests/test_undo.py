from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from pmm.fs.winmove import MoveResult, move_no_replace
from pmm.move.executor import journal_path
from pmm.move.undo import UndoBlocked, undo_batch, undo_blockers
from tests.test_move import Env, dup_dir, env  # noqa: F401  (env is a fixture)


def count_files(root: Path) -> int:
    return sum(len(fs) for _, _, fs in os.walk(root))


def batch_state(env: Env, batch: int) -> str:
    return env.conn.execute("SELECT state FROM batches WHERE id=?", (batch,)).fetchone()[0]


def op_states(env: Env, batch: int) -> list[tuple[str, str | None]]:
    return [(o["state"], o["reason"]) for o in env.ops(batch)]


def undo(env: Env, batch: int, mover=move_no_replace):
    return undo_batch(env.conn, env.settings, batch, mover)


def test_undo_restores_files_and_removes_empty_created_dirs(env: Env):
    f = env.add("person", "a/b/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    rep = undo(env, batch)
    assert rep.undone == 1 and rep.skipped == []
    assert (env.root("person") / "a/b/x.jpg").read_bytes() == b"img"
    assert not dup_dir(env, "person").exists()
    assert len(rep.removed_dirs) == 3
    assert batch_state(env, batch) == "undone"
    op = env.ops(batch)[0]
    assert op["state"] == "undone" and op["undo_dst"] == str(env.root("person") / "a/b/x.jpg")


def test_undo_keeps_non_empty_created_dir(env: Env):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    other = dup_dir(env, "person") / "a" / "user.txt"
    other.write_bytes(b"mine")
    rep = undo(env, batch)
    assert rep.undone == 1 and other.read_bytes() == b"mine"
    assert rep.removed_dirs == []
    assert batch_state(env, batch) == "undone"


def test_undo_skips_file_moved_by_user(env: Env):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    (dup_dir(env, "person") / "a" / "x.jpg").unlink()
    rep = undo(env, batch)
    assert rep.undone == 0 and rep.skipped == [(env.ops(batch)[0]["id"], "dst_missing")]
    assert op_states(env, batch) == [("undo_skipped", "dst_missing")]
    assert batch_state(env, batch) == "done"  # nothing went back: the batch still offers an undo


def test_undo_skips_changed_file(env: Env):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    (dup_dir(env, "person") / "a" / "x.jpg").write_bytes(b"edited")
    rep = undo(env, batch)
    assert [r for _, r in rep.skipped] == ["changed"]
    assert (dup_dir(env, "person") / "a" / "x.jpg").read_bytes() == b"edited"
    assert not (env.root("person") / "a/x.jpg").exists()


def test_undo_original_path_occupied_gets_suffix(env: Env):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    (env.root("person") / "a/x.jpg").write_bytes(b"newcomer")
    rep = undo(env, batch)
    assert rep.undone == 1
    assert (env.root("person") / "a/x.jpg").read_bytes() == b"newcomer"
    assert (env.root("person") / "a/x (2).jpg").read_bytes() == b"img"


def test_undo_blocked_by_newer_batch_touching_same_file(env: Env):
    f = env.add("person", "x.jpg", b"img")
    first = env.plan([f])
    env.run(first)
    # same file, retreated again later by a newer batch (file now lives in the retreat folder)
    env.conn.execute("UPDATE files SET rel_path=? WHERE id=?", ("_重複退避/x.jpg", f))
    env.conn.commit()
    # (plan_retreat refuses a still-retreated file, so build the newer batch by hand)
    src = str(env.root("person") / "_重複退避" / "x.jpg")
    dst = str(env.root("person") / "_フレーム切り抜き退避" / "_重複退避" / "x.jpg")
    fp = env.conn.execute("SELECT fp FROM files WHERE id=?", (f,)).fetchone()[0]
    second = env.conn.execute(
        "INSERT INTO batches(kind, created_at, state) VALUES ('framegrab_retreat','2026-11-07T00:00:00','planned')"
    ).lastrowid
    env.conn.execute(
        "INSERT INTO move_ops(batch_id, seq, file_id, src, dst, fp, state) VALUES (?,1,?,?,?,?,'planned')",
        (second, f, src, dst, fp),
    )
    env.conn.commit()
    env.run(second)
    assert undo_blockers(env.conn, first) == [second]
    with pytest.raises(UndoBlocked) as e:
        undo(env, first)
    assert e.value.blockers == [second]
    assert batch_state(env, first) == "done"
    undo(env, second)
    assert undo_blockers(env.conn, first) == []
    rep = undo(env, first)
    assert rep.undone == 1 and batch_state(env, first) == "undone"
    assert (env.root("person") / "x.jpg").read_bytes() == b"img"


def test_undo_allowed_when_newer_batch_disjoint(env: Env):
    a = env.add("person", "a.jpg", b"aaa")
    b = env.add("person", "b.jpg", b"bbb")
    first = env.plan([a])
    env.run(first)
    second = env.plan([b])
    env.run(second)
    assert undo_blockers(env.conn, first) == []
    assert undo(env, first).undone == 1
    assert batch_state(env, second) == "done"


def test_undo_never_deletes_files(env: Env):
    a = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=a)
    b = env.add("person", "b.jpg", b"b")
    batch = env.plan([a, b])
    env.run(batch)
    (dup_dir(env, "person") / "b.jpg").write_bytes(b"changed")
    before = count_files(env.tmp / "person")
    rep = undo(env, batch)
    assert count_files(env.tmp / "person") == before
    assert rep.undone == 2 and len(rep.skipped) == 1
    assert (env.root("person") / "a/x.srt").read_bytes() == b"subs"
    assert batch_state(env, batch) == "partially_undone"  # the changed file is still out


def test_undo_only_accepts_done_or_partially_undone(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    with pytest.raises(ValueError):
        undo(env, batch)
    env.run(batch)
    undo(env, batch)
    with pytest.raises(ValueError):
        undo(env, batch)
    with pytest.raises(ValueError):
        undo(env, 9999)


def test_undo_skips_when_original_folder_is_gone(env: Env):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    (env.root("person") / "a").rmdir()
    rep = undo(env, batch)
    assert [r for _, r in rep.skipped] == ["src_dir_missing"]
    assert not (env.root("person") / "a").exists()


def test_undo_exists_from_mover_retries_with_next_name(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    calls = []

    def mover(src, dst):
        calls.append(dst)
        if len(calls) == 1:  # someone grabbed the name between listing and moving
            (env.root("person") / "x.jpg").write_bytes(b"racer")
        return move_no_replace(src, dst)

    rep = undo(env, batch, mover)
    assert rep.undone == 1 and len(calls) == 2
    assert (env.root("person") / "x.jpg").read_bytes() == b"racer"
    assert (env.root("person") / "x (2).jpg").read_bytes() == b"img"


def test_undo_cross_device_is_skipped(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    rep = undo(env, batch, lambda s, d: (MoveResult.CROSS_DEVICE, 17))
    assert [r for _, r in rep.skipped] == ["cross_device"]
    assert env.ops(batch)[0]["undo_dst"] is None


def test_undo_writes_target_before_mover_and_journals_it(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    seen = []

    def mover(src, dst):
        seen.append(env.ops(batch)[0]["undo_dst"])
        return move_no_replace(src, dst)

    undo(env, batch, mover)
    assert seen == [str(env.root("person") / "x.jpg")]
    lines = [json.loads(x) for x in journal_path(env.settings, batch).read_text(encoding="utf-8").splitlines()]
    assert any(x.get("undo_dst") == seen[0] and x["state"] == "done" for x in lines)
    assert lines[-1]["state"] == "undone"


def test_undo_crash_after_move_back_recovers_via_undo_dst(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)

    def crashing(src, dst):
        move_no_replace(src, dst)
        raise KeyboardInterrupt  # process dies right after the rename, state still 'done'

    with pytest.raises(KeyboardInterrupt):
        undo(env, batch, crashing)
    assert op_states(env, batch) == [("done", None)]
    rep = undo(env, batch)
    assert rep.undone == 1 and rep.skipped == [] and rep.ambiguous == []
    assert (env.root("person") / "x.jpg").read_bytes() == b"img"
    assert op_states(env, batch) == [("undone", "recovered")]
    assert batch_state(env, batch) == "undone"


def test_undo_rerun_with_both_present_is_ambiguous(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    op = env.ops(batch)[0]
    target = env.root("person") / "x.jpg"
    env.conn.execute("UPDATE move_ops SET undo_dst=? WHERE id=?", (str(target), op["id"]))
    env.conn.commit()
    target.write_bytes(b"img")  # a copy appeared at the recorded target while dst still exists
    rep = undo(env, batch)
    assert rep.ambiguous == [op["id"]] and rep.undone == 0
    assert op_states(env, batch) == [("done", None)]
    assert batch_state(env, batch) == "done"
    assert (dup_dir(env, "person") / "x.jpg").exists() and target.exists()


def test_undo_mover_error_but_moved_back_counts_as_undone(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)

    def mover(src, dst):
        move_no_replace(src, dst)
        return MoveResult.OTHER, 5

    rep = undo(env, batch, mover)
    assert rep.undone == 1 and op_states(env, batch) == [("undone", "recovered")]


def test_undo_mover_error_nothing_moved_stays_done(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    rep = undo(env, batch, lambda s, d: (MoveResult.OTHER, 5))
    assert rep.skipped == [] and [r for _, r in rep.errors] == ["error:5"]
    assert op_states(env, batch) == [("done", None)] and env.ops(batch)[0]["undo_dst"] is None
    assert (dup_dir(env, "person") / "x.jpg").exists()


def test_undo_mover_error_unclear_stops_and_reports(env: Env):
    a = env.add("person", "a.jpg", b"aaa")
    b = env.add("person", "b.jpg", b"bbb")
    batch = env.plan([a, b])
    env.run(batch)

    def mover(src, dst):  # a broken mover that leaves BOTH files present
        Path(dst).write_bytes(Path(src).read_bytes())
        return MoveResult.OTHER, 5

    rep = undo(env, batch, mover)
    second_op = env.ops(batch)[1]["id"]  # ops are undone in descending seq, so b goes first
    assert rep.ambiguous == [second_op] and rep.undone == 0
    assert op_states(env, batch) == [("done", None), ("done", None)]  # a untouched
    assert batch_state(env, batch) == "done"


def test_undo_connection_error_stops_and_keeps_rest(env: Env, monkeypatch):
    a = env.add("person", "a.jpg", b"aaa")
    b = env.add("person", "b.jpg", b"bbb")
    batch = env.plan([a, b])
    env.run(batch)
    dst_b = str(dup_dir(env, "person") / "b.jpg")
    real_stat = os.stat

    def flaky(path, *args, **kw):
        if str(path) == dst_b:
            raise OSError(53, "network path not found")
        return real_stat(path, *args, **kw)

    monkeypatch.setattr("pmm.move.undo.os.stat", flaky)
    rep = undo(env, batch)
    monkeypatch.undo()
    assert rep.undone == 0 and rep.errors == [(env.ops(batch)[1]["id"], "error:53")]
    assert op_states(env, batch) == [("done", None), ("done", None)]
    assert batch_state(env, batch) == "done"
    assert dup_dir(env, "person").exists()  # no rmdir after an aborted undo


def test_rerun_partially_undone_retries_remaining_ops(env: Env):
    a = env.add("person", "a.jpg", b"aaa")
    b = env.add("person", "b.jpg", b"bbb")
    batch = env.plan([a, b])
    env.run(batch)
    targets = []

    def stop_on_second(src, dst):
        targets.append(dst)
        if len(targets) == 2:  # leave a stray copy: unclear whether it moved
            Path(dst).write_bytes(Path(src).read_bytes())
            return MoveResult.OTHER, 5
        return move_no_replace(src, dst)

    rep = undo(env, batch, stop_on_second)
    assert rep.undone == 1 and len(rep.ambiguous) == 1
    assert batch_state(env, batch) == "partially_undone"
    Path(targets[1]).unlink()  # the human removes the stray copy; the rerun finishes the rest
    rep2 = undo(env, batch)
    assert rep2.undone == 1 and batch_state(env, batch) == "undone"
    assert (env.root("person") / "a.jpg").read_bytes() == b"aaa"
    assert (env.root("person") / "b.jpg").read_bytes() == b"bbb"


def test_only_undo_module_uses_rmdir():
    pkg = Path(__file__).resolve().parents[1] / "src" / "pmm" / "move"
    for py in pkg.glob("*.py"):
        text = py.read_text(encoding="utf-8")
        assert ("os.rmdir(" in text) == (py.name == "undo.py"), py.name
    text = (pkg / "undo.py").read_text(encoding="utf-8")
    banned = ("os.rename(", "os.replace(", "shutil.", "os.remove(", "os.unlink(", ".unlink(")
    assert [b for b in banned if b in text] == []
    assert len(re.findall(r"os\.rmdir\(", text)) == 1


def _flaky_stat(monkeypatch, errors: dict[str, OSError]):
    real_stat = os.stat

    def flaky(path, *args, **kw):
        if str(path) in errors:
            raise errors[str(path)]
        return real_stat(path, *args, **kw)

    monkeypatch.setattr("pmm.move.undo.os.stat", flaky)


def test_dst_filenotfound_with_unreachable_parent_stops_not_dst_missing(env: Env, monkeypatch):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    dst = dup_dir(env, "person") / "a" / "x.jpg"
    gone = [dst, dst.parent, dup_dir(env, "person"), env.root("person")]  # whole path up to the anchor
    _flaky_stat(monkeypatch, {str(x): FileNotFoundError(3, "path") for x in gone})
    rep = undo(env, batch)
    monkeypatch.undo()
    assert rep.skipped == [] and rep.undone == 0 and len(rep.errors) == 1
    assert op_states(env, batch) == [("done", None)] and batch_state(env, batch) == "done"
    assert dst.read_bytes() == b"img"


def test_src_dir_filenotfound_with_unreachable_parent_stops(env: Env, monkeypatch):
    f = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    folder = env.root("person") / "a"
    _flaky_stat(monkeypatch, {str(folder): FileNotFoundError(3, "p"), str(folder.parent): FileNotFoundError(3, "p")})
    rep = undo(env, batch)
    monkeypatch.undo()
    assert rep.skipped == [] and len(rep.errors) == 1
    assert op_states(env, batch) == [("done", None)] and batch_state(env, batch) == "done"


def test_sidecar_stays_paired_with_media_when_original_name_taken(env: Env):
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    env.run(batch)
    (env.root("person") / "a/x.mp4").write_bytes(b"newcomer")
    rep = undo(env, batch)
    assert rep.undone == 2 and rep.skipped == []
    assert sorted(os.listdir(env.root("person") / "a")) == ["x (2).mp4", "x (2).srt", "x.mp4"]
    assert (env.root("person") / "a/x (2).srt").read_bytes() == b"subs"
    assert (env.root("person") / "a/x (2).mp4").read_bytes() == b"video-bytes"


def test_sidecar_name_taken_is_skipped_not_paired_wrongly(env: Env):
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    env.run(batch)
    (env.root("person") / "a/x.mp4").write_bytes(b"newcomer")
    (env.root("person") / "a/x (2).srt").write_bytes(b"other subs")
    rep = undo(env, batch)
    assert rep.undone == 1 and [r for _, r in rep.skipped] == ["sidecar_name_taken"]
    assert (env.root("person") / "a/x (2).srt").read_bytes() == b"other subs"
    assert (dup_dir(env, "person") / "a" / "x.srt").read_bytes() == b"subs"


def test_journal_clears_undo_dst_with_null_and_shares_timestamp(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    first = []

    def mover(src, dst):
        if not first:
            first.append(dst)
            (env.root("person") / "x.jpg").write_bytes(b"racer")
        return move_no_replace(src, dst)

    undo(env, batch, mover)
    lines = [json.loads(x) for x in journal_path(env.settings, batch).read_text(encoding="utf-8").splitlines()]
    assert any("undo_dst" in x and x["undo_dst"] is None for x in lines)
    assert lines[-1]["ts"] == env.ops(batch)[0]["updated_at"]


def test_stale_undo_dst_with_different_content_is_cleared_and_retried(env: Env):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    env.run(batch)
    op = env.ops(batch)[0]
    target = env.root("person") / "x.jpg"
    env.conn.execute("UPDATE move_ops SET undo_dst=? WHERE id=?", (str(target), op["id"]))
    env.conn.commit()
    target.write_bytes(b"somebody else's file")
    rep = undo(env, batch)
    assert rep.ambiguous == [] and rep.undone == 1
    assert target.read_bytes() == b"somebody else's file"
    assert (env.root("person") / "x (2).jpg").read_bytes() == b"img"


def test_undo_keeps_shared_retreat_folder_holding_newer_batch_files(env: Env):
    a = env.add("person", "a/x.jpg", b"xxx")
    b = env.add("person", "a/y.jpg", b"yyy")
    first = env.plan([a])
    env.run(first)
    second = env.plan([b])
    env.run(second)
    rep = undo(env, first)
    assert rep.undone == 1
    assert (dup_dir(env, "person") / "a" / "y.jpg").read_bytes() == b"yyy"
    assert str(dup_dir(env, "person") / "a") not in rep.removed_dirs
    assert batch_state(env, second) == "done"


def test_user_deleted_retreat_subfolder_is_dst_missing_and_rest_restored(env: Env):
    x = env.add("person", "a/x.jpg", b"xxx")
    y = env.add("person", "b/y.jpg", b"yyy")
    batch = env.plan([x, y])
    env.run(batch)
    shutil.rmtree(dup_dir(env, "person") / "b")  # the user deleted the retreated files by hand
    rep = undo(env, batch)
    assert rep.errors == [] and rep.undone == 1
    assert [r for _, r in rep.skipped] == ["dst_missing"]
    assert (env.root("person") / "a/x.jpg").read_bytes() == b"xxx"
    assert batch_state(env, batch) == "partially_undone"


def test_user_deleted_nested_original_folders_is_src_dir_missing(env: Env):
    x = env.add("person", "a/b/x.jpg", b"xxx")
    batch = env.plan([x])
    env.run(batch)
    shutil.rmtree(env.root("person") / "a")
    rep = undo(env, batch)
    assert rep.errors == [] and [r for _, r in rep.skipped] == ["src_dir_missing"]
    assert not (env.root("person") / "a").exists()


def test_unreachable_anchor_stops(env: Env, monkeypatch):
    x = env.add("person", "a/x.jpg", b"xxx")
    batch = env.plan([x])
    env.run(batch)
    root = env.root("person")
    gone = [root, dup_dir(env, "person"), dup_dir(env, "person") / "a", dup_dir(env, "person") / "a" / "x.jpg"]
    _flaky_stat(monkeypatch, {str(g): FileNotFoundError(3, "p") for g in gone})
    rep = undo(env, batch)
    monkeypatch.undo()
    assert rep.skipped == [] and len(rep.errors) == 1
    assert op_states(env, batch) == [("done", None)] and batch_state(env, batch) == "done"


def test_root_no_longer_configured_stops(env: Env):
    x = env.add("person", "a/x.jpg", b"xxx")
    batch = env.plan([x])
    env.run(batch)
    env.settings = replace(env.settings, roots=tuple(r for r in env.settings.roots if r.name != "person"))
    rep = undo(env, batch)
    assert rep.skipped == [] and len(rep.errors) == 1 and "person" in rep.errors[0][1]
    assert op_states(env, batch) == [("done", None)]


def test_sidecar_stays_when_media_is_skipped(env: Env):
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    env.run(batch)
    (dup_dir(env, "person") / "a" / "x.mp4").write_bytes(b"edited in place, different size")
    rep = undo(env, batch)
    assert rep.undone == 0 and sorted(r for _, r in rep.skipped) == ["changed", "parent_changed"]
    assert (dup_dir(env, "person") / "a" / "x.srt").read_bytes() == b"subs"
    assert not (env.root("person") / "a" / "x.srt").exists()


# --- the cleanup of emptied folders (spec 2026-11-23-empty-folders-design) ---

def test_undo_after_cleanup_puts_the_files_back(env: Env):
    from pmm.cleanup import clean

    x = env.add("person", "a/b/x.jpg", b"img")
    batch = env.plan([x])
    env.run(batch)
    a = env.root("person") / "a"
    got = clean(env.conn, env.settings, [(str(a), False)], "2026-11-23T12:00:00")
    assert not a.exists() and len(got["removed"]) == 2
    rep = undo(env, batch)
    assert rep.skipped == [] and rep.undone == 1
    assert (a / "b" / "x.jpg").read_bytes() == b"img"
    assert [r[0] is not None for r in env.conn.execute("SELECT restored_at FROM cleaned_dirs")] == [True, True]


def test_a_folder_removed_by_hand_is_still_skipped(env: Env):
    x = env.add("person", "a/x.jpg", b"img")
    batch = env.plan([x])
    env.run(batch)
    (env.root("person") / "a").rmdir()
    rep = undo(env, batch)
    assert [r for _, r in rep.skipped] == ["src_dir_missing"]


def test_a_partly_recorded_path_creates_nothing(env: Env):
    from pmm.cleanup import recreate_cleaned

    x = env.add("person", "a/b/x.jpg", b"img")
    batch = env.plan([x])
    env.run(batch)
    a = env.root("person") / "a"
    env.conn.execute("INSERT INTO cleaned_dirs(run, root, path) VALUES ('t', 'person', ?)", (str(a / "b"),))
    env.conn.commit()
    shutil.rmtree(a)  # a itself was removed by hand: not recorded
    assert recreate_cleaned(env.conn, str(a / "b")) is False
    assert not a.exists()
    rep = undo(env, batch)
    assert [r for _, r in rep.skipped] == ["src_dir_missing"]


def test_undo_lists_each_folder_once_per_run(env: Env, monkeypatch):
    """On undo, the folder the files go back to is read once, not before every file."""
    from tests.test_move import _count_listdir

    files = [env.add("person", f"back/IMG_{i}.jpg", f"img-{i}".encode()) for i in range(5)]
    batch = env.plan(files)
    assert env.run(batch).done == 5
    seen = _count_listdir(monkeypatch, env.root("person") / "back")
    rep = undo(env, batch)
    assert rep.undone == 5 and len(seen) == 1
    assert all((env.root("person") / "back" / f"IMG_{i}.jpg").read_bytes() == f"img-{i}".encode() for i in range(5))


def test_undo_mover_error_is_tried_again_by_the_next_undo(env: Env):
    """A file another program holds open (sharing violation 32) cannot go back right now. It must stay 'done', so
    the next undo tries it again; it used to be recorded as undo_skipped for good, and the batch could even read
    'undone' with the file still in the retreat folder."""
    a = env.add("person", "a.jpg", b"aaa")
    b = env.add("person", "b.jpg", b"bbb")
    batch = env.plan([a, b])
    env.run(batch)

    def held_b(src, dst):
        if src.endswith("b.jpg"):
            return MoveResult.OTHER, 32
        return move_no_replace(src, dst)

    rep = undo(env, batch, held_b)
    assert rep.undone == 1 and rep.skipped == [] and [r for _, r in rep.errors] == ["error:32"]
    assert (dup_dir(env, "person") / "b.jpg").exists()
    assert batch_state(env, batch) == "partially_undone"
    assert sorted(op_states(env, batch)) == [("done", None), ("undone", None)]

    rep = undo(env, batch)  # the program let go of b.jpg
    assert rep.undone == 1 and rep.errors == []
    assert (env.root("person") / "b.jpg").read_bytes() == b"bbb"
    assert batch_state(env, batch) == "undone"


def test_a_sidecar_waits_for_its_media_that_could_not_go_back_yet(env: Env):
    """The media is held open, so it stays 'done' for the next undo: its sidecar must wait with it, not be
    skipped for good as parent_done (the media would come back later without it)."""
    x = env.add("person", "a/x.mp4", b"video-bytes", kind="video")
    env.add("person", "a/x.srt", b"subs", kind="sidecar", parent=x)
    batch = env.plan([x])
    env.run(batch)

    def held_media(src, dst):
        if src.endswith("x.mp4"):
            return MoveResult.OTHER, 32
        return move_no_replace(src, dst)

    rep = undo(env, batch, held_media)
    assert rep.undone == 0 and rep.skipped == [] and len(rep.errors) == 2
    assert op_states(env, batch) == [("done", None), ("done", None)] and batch_state(env, batch) == "done"
    rep = undo(env, batch)
    assert rep.undone == 2 and batch_state(env, batch) == "undone"
    assert (env.root("person") / "a" / "x.srt").read_bytes() == b"subs"


def test_a_folder_the_batch_makes_is_recorded_before_it_is_made(env: Env, monkeypatch):
    """The run dies right after os.mkdir: the folder must already be in created_dirs, or undo never removes it
    (it used to be recorded only after it was made)."""
    f = env.add("person", "a/b/x.jpg", b"img")
    batch = env.plan([f])
    target = str(dup_dir(env, "person"))
    real = os.mkdir

    class Crash(BaseException):
        pass

    def mkdir_then_die(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if str(path).startswith(target):
            raise Crash

    monkeypatch.setattr(os, "mkdir", mkdir_then_die)
    with pytest.raises(Crash):
        env.run(batch)
    monkeypatch.undo()
    made = [r[0] for r in env.conn.execute("SELECT path FROM created_dirs WHERE batch_id=?", (batch,))]
    assert made and all(os.path.isdir(p) for p in made)


def test_next_undo_retries_what_could_not_go_back(env: Env):
    """An op the undo skipped (its folder was gone) is tried again once the owner has made the folder again; the batch
    reads partially undone until then (it used to read undone, with no way to retry)."""
    x = env.add("person", "a/x.jpg", b"xxx")
    y = env.add("person", "b/y.jpg", b"yyy")
    batch = env.plan([x, y])
    env.run(batch)
    (env.root("person") / "b").rmdir()
    rep = undo(env, batch)
    assert rep.undone == 1 and [r for _, r in rep.skipped] == ["src_dir_missing"]
    assert batch_state(env, batch) == "partially_undone"

    (env.root("person") / "b").mkdir()
    rep = undo(env, batch)
    assert rep.undone == 1 and rep.skipped == []
    assert (env.root("person") / "b/y.jpg").read_bytes() == b"yyy"
    assert [s for s, _ in op_states(env, batch)] == ["undone", "undone"]
    assert batch_state(env, batch) == "undone"


def test_a_retry_that_still_fails_is_skipped_again(env: Env):
    x = env.add("person", "a/x.jpg", b"xxx")
    batch = env.plan([x])
    env.run(batch)
    (dup_dir(env, "person") / "a" / "x.jpg").write_bytes(b"edited")
    undo(env, batch)
    rep = undo(env, batch)
    assert rep.undone == 0 and [r for _, r in rep.skipped] == ["changed"]
    assert op_states(env, batch) == [("undo_skipped", "changed")]
    assert (dup_dir(env, "person") / "a" / "x.jpg").read_bytes() == b"edited"
    assert batch_state(env, batch) == "done"


def test_a_batch_marked_undone_with_files_left_out_can_be_undone_again(env: Env):
    """An undo before 2026-12-08 marked a batch undone even when it left files out: those batches take a retry."""
    from pmm.move.undo import undoable

    x = env.add("person", "a/x.jpg", b"xxx")
    batch = env.plan([x])
    env.run(batch)
    (env.root("person") / "a").rmdir()
    undo(env, batch)
    env.conn.execute("UPDATE batches SET state='undone' WHERE id=?", (batch,))
    env.conn.commit()
    assert undoable(env.conn, batch, "undone")
    (env.root("person") / "a").mkdir()
    assert undo(env, batch).undone == 1
    assert (env.root("person") / "a/x.jpg").read_bytes() == b"xxx"
    assert batch_state(env, batch) == "undone"
    assert not undoable(env.conn, batch, "undone")  # everything is back: nothing more to undo
    with pytest.raises(ValueError):
        undo(env, batch)


def test_a_newer_batch_holding_only_what_it_could_not_put_back_does_not_block(env: Env):
    """The file is not where the older batch left it, so the older undo only skips it; were it counted, one file the
    owner edited would hold every older batch for good."""
    f = env.add("person", "x.jpg", b"img")
    first = env.plan([f])
    env.run(first)
    env.conn.execute("UPDATE files SET rel_path=? WHERE id=?", ("_重複退避/x.jpg", f))  # as in the test above
    src = str(env.root("person") / "_重複退避" / "x.jpg")
    moved = str(env.root("person") / "_フレーム切り抜き退避" / "_重複退避" / "x.jpg")
    fp = env.conn.execute("SELECT fp FROM files WHERE id=?", (f,)).fetchone()[0]
    second = env.conn.execute(
        "INSERT INTO batches(kind, created_at, state) VALUES ('framegrab_retreat','2026-11-07T00:00:00','planned')"
    ).lastrowid
    env.conn.execute("INSERT INTO move_ops(batch_id, seq, file_id, src, dst, fp, state) VALUES (?,1,?,?,?,?,'planned')",
                     (second, f, src, moved, fp))
    env.conn.commit()
    env.run(second)
    assert undo_blockers(env.conn, first) == [second]
    Path(moved).write_bytes(b"edited")
    undo(env, second)
    assert op_states(env, second) == [("undo_skipped", "changed")]
    assert undo_blockers(env.conn, first) == []
    rep = undo(env, first)
    assert [r for _, r in rep.skipped] == ["dst_missing"]
    assert Path(moved).read_bytes() == b"edited"
