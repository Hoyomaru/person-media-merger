from __future__ import annotations

import os
from pathlib import Path

from pmm.cli import main
from pmm.move.resolve import resolve_op
from tests.test_move import Env, dup_dir, env  # noqa: F401  (env is a fixture)


def _running_ops(env: Env, n: int):
    files = [env.add("person", f"f{i}.jpg", f"data{i}".encode()) for i in range(n)]
    batch = env.plan(files)
    dup_dir(env, "person").mkdir(exist_ok=True)
    for o in env.ops(batch):
        dst = str(dup_dir(env, "person") / os.path.basename(o["src"]))
        env.conn.execute("UPDATE move_ops SET state='running', dst=? WHERE id=?", (dst, o["id"]))
    env.conn.commit()
    return batch, env.ops(batch)


def _states(env: Env, batch: int) -> list[str]:
    return [o["state"] for o in env.ops(batch)]


def test_share_drop_while_recovering_leaves_the_op_running_not_ambiguous(env: Env, tmp_path: Path):
    batch, ops = _running_ops(env, 2)
    gone = tmp_path / "person_gone"
    os.rename(env.root("person"), gone)  # the whole share stops answering: src AND dst look missing
    rep = env.run(batch)
    assert rep.ambiguous == [] and [i for i, _ in rep.errors] == [ops[0]["id"]]
    assert _states(env, batch) == ["running", "running"]
    assert env.conn.execute("SELECT db_backup FROM batches WHERE id=?", (batch,)).fetchone()[0] is None
    os.rename(gone, env.root("person"))  # share is back: re-judged on the next run
    rep = env.run(batch)
    assert rep.errors == [] and rep.done == 2
    assert _states(env, batch) == ["done", "done"]
    assert (dup_dir(env, "person") / "f0.jpg").read_bytes() == b"data0"


def test_share_drop_right_after_a_failing_mover_leaves_the_op_running(env: Env, tmp_path: Path):
    f = env.add("person", "x.jpg", b"img")
    batch = env.plan([f])
    gone = tmp_path / "person_gone"

    def dropping_mover(src, dst):
        os.rename(env.root("person"), gone)
        raise OSError(5, "I/O error")

    rep = env.run(batch, dropping_mover)
    assert rep.ambiguous == [] and len(rep.errors) == 1
    assert _states(env, batch) == ["running"]
    os.rename(gone, env.root("person"))
    rep = env.run(batch)
    assert rep.done == 1 and _states(env, batch) == ["done"]


def test_recover_rejudges_ambiguous_ops(env: Env):
    batch, ops = _running_ops(env, 2)
    env.conn.execute("UPDATE move_ops SET state='ambiguous' WHERE id=?", (ops[0]["id"],))
    env.conn.commit()  # src exists, dst absent: the transient state has cleared
    rep = env.run(batch)
    assert rep.ambiguous == [] and rep.done == 2
    assert _states(env, batch) == ["done", "done"]


def test_really_contradictory_disk_is_still_ambiguous(env: Env):
    batch, ops = _running_ops(env, 1)
    Path(ops[0]["dst"]).write_bytes(b"data0")  # both exist, the disk answers
    rep = env.run(batch)
    assert rep.ambiguous == [ops[0]["id"]] and _states(env, batch) == ["ambiguous"]


def _ambiguous_both_exist(env: Env):
    batch, ops = _running_ops(env, 1)
    Path(ops[0]["dst"]).write_bytes(b"data0")
    env.run(batch)
    return batch, env.ops(batch)[0]


def test_resolve_as_planned_refuses_when_both_exist_and_names_both_paths(env: Env):
    batch, op = _ambiguous_both_exist(env)
    res = resolve_op(env.conn, env.settings, op["id"], "planned")
    assert not res.ok
    text = "\n".join(res.lines)
    assert op["src"] in text and op["dst"] in text
    assert _states(env, batch) == ["ambiguous"]
    assert Path(op["src"]).exists() and Path(op["dst"]).exists()  # nothing deleted


def test_resolve_as_done_when_dst_has_the_file(env: Env):
    batch, ops = _running_ops(env, 1)
    os.rename(ops[0]["src"], ops[0]["dst"])
    env.conn.execute("UPDATE move_ops SET state='ambiguous' WHERE id=?", (ops[0]["id"],))
    env.conn.commit()
    res = resolve_op(env.conn, env.settings, ops[0]["id"], "done")
    assert res.ok, res.lines
    row = env.ops(batch)[0]
    assert (row["state"], row["reason"]) == ("done", "resolved_by_user")
    journal = (env.settings.data_dir / "journal" / f"batch-{batch}.jsonl").read_text(encoding="utf-8")
    assert "resolved_by_user" in journal


def test_resolve_as_done_refused_when_dst_fp_differs_or_missing(env: Env):
    batch, ops = _running_ops(env, 2)
    os.remove(ops[0]["src"])
    Path(ops[0]["dst"]).write_bytes(b"different")
    os.remove(ops[1]["src"])  # neither exists
    env.conn.execute("UPDATE move_ops SET state='ambiguous'")
    env.conn.commit()
    for o in ops:
        assert not resolve_op(env.conn, env.settings, o["id"], "done").ok
    assert _states(env, batch) == ["ambiguous", "ambiguous"]


def test_resolve_as_planned_when_only_src_exists(env: Env):
    batch, ops = _running_ops(env, 1)
    env.conn.execute("UPDATE move_ops SET state='ambiguous'")
    env.conn.commit()
    res = resolve_op(env.conn, env.settings, ops[0]["id"], "planned")
    assert res.ok, res.lines
    row = env.ops(batch)[0]
    assert (row["state"], row["reason"]) == ("planned", "resolved_by_user")
    assert env.run(batch).done == 1  # and the batch can go on


def test_resolve_refuses_ops_that_are_not_ambiguous_and_unreachable_disk(env: Env, tmp_path: Path):
    batch, ops = _running_ops(env, 1)
    assert not resolve_op(env.conn, env.settings, ops[0]["id"], "planned").ok  # running, not ambiguous
    env.conn.execute("UPDATE move_ops SET state='ambiguous'")
    env.conn.commit()
    os.rename(env.root("person"), tmp_path / "away")
    res = resolve_op(env.conn, env.settings, ops[0]["id"], "planned")
    assert not res.ok and _states(env, batch) == ["ambiguous"]


def test_cli_resolve_op(env: Env, tmp_path: Path, capsys):
    batch, ops = _running_ops(env, 1)
    env.conn.execute("UPDATE move_ops SET state='ambiguous'")
    env.conn.commit()
    roots = "".join(f'[[roots]]\nname = "{r.name}"\npath = \'{r.path}\'\nkind = "{r.kind}"\n' for r in env.settings.roots)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"data_dir = '{env.settings.data_dir}'\n{roots}", encoding="utf-8")
    assert main(["resolve-op", "--config", str(cfg), "--op", str(ops[0]["id"]), "--as", "planned"]) == 0
    assert "resolved_by_user" in capsys.readouterr().out
    assert _states(env, batch) == ["planned"]
    assert main(["resolve-op", "--config", str(cfg), "--op", str(ops[0]["id"]), "--as", "done"]) == 1


def test_a_file_gone_from_both_places_can_be_settled_and_the_batch_goes_on(env: Env):
    """Neither src nor dst has the file (removed by hand after a crash): the op used to stay ambiguous for good,
    as 'done' needs dst and 'planned' needs src, and the batch's other ops could never run. Settled as missing it
    is skipped (moves and deletes nothing) and the batch goes on."""
    batch, ops = _running_ops(env, 2)
    os.remove(ops[0]["src"])  # neither place has it
    env.conn.execute("UPDATE move_ops SET state='ambiguous' WHERE id=?", (ops[0]["id"],))
    env.conn.execute("UPDATE move_ops SET state='planned' WHERE id=?", (ops[1]["id"],))
    env.conn.commit()
    res = resolve_op(env.conn, env.settings, ops[0]["id"], "missing")
    assert res.ok, res.lines
    row = env.ops(batch)[0]
    assert (row["state"], row["reason"]) == ("skipped", "missing_resolved_by_user")
    assert env.run(batch).done == 1  # the other op moves


def test_resolve_as_missing_refused_while_either_place_has_the_file(env: Env):
    batch, ops = _running_ops(env, 1)
    env.conn.execute("UPDATE move_ops SET state='ambiguous'")
    env.conn.commit()
    res = resolve_op(env.conn, env.settings, ops[0]["id"], "missing")  # src is still there
    assert not res.ok and _states(env, batch) == ["ambiguous"]
