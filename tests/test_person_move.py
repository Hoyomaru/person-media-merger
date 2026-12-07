from __future__ import annotations

import os
from pathlib import Path

import pytest

from pmm.fs.fingerprint import full_hash
from pmm.move.executor import execute_batch
from pmm.move.person_plan import plan_person_move
from pmm.move.resolve import resolve_op
from pmm.move.undo import undo_batch
from pmm.scan.scanner import scan_roots
from pmm.structure.members import refresh
from pmm.structure.persons import assign_keys, set_memo
from pmm.structure.tree import create
from tests.structure_fixtures import NOW, StructureEnv
from tests.test_move import FakeSnapshot


@pytest.fixture
def env(tmp_path):
    e = StructureEnv(tmp_path)
    yield e
    e.face_store.close()


def realize(env, file_ids):
    """Write real bytes for the given rows, so the executor can move and fingerprint them."""
    roots = {r.name: r.path for r in env.settings.roots}
    for fid in file_ids:
        root, rel = env.conn.execute("SELECT root, rel_path FROM files WHERE id=?", (fid,)).fetchone()
        p = Path(roots[root]) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(f"data-{fid}".encode())
        env.conn.execute("UPDATE files SET fp=?, size=? WHERE id=?", (full_hash(str(p)), p.stat().st_size, fid))
    env.conn.commit()


def ready(env):
    ids = env.folder("person", "A", [1] * 4)
    realize(env, ids)
    env.build()
    cat = create(env.conn, "A", None)
    (pid,) = assign_keys(env.conn, [("person", "A")], cat, NOW)
    set_memo(env.conn, pid, "佐藤")
    refresh(env.conn, env.face_store, env.settings)
    return ids, cat, pid


def row(env, fid):
    return tuple(env.conn.execute("SELECT root, rel_path FROM files WHERE id=?", (fid,)).fetchone())


def test_done_moves_file_row(env):
    ids, cat, pid = ready(env)
    bid = plan_person_move(env.conn, env.settings, [cat])
    rep = execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert rep.done == 4
    assert row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))
    assert (env.target / "A" / "P00001_佐藤" / "f0.jpg").is_file()
    assert env.conn.execute("SELECT path FROM placed WHERE person_id=?", (pid,)).fetchone()[0] == \
        str(env.target / "A" / "P00001_佐藤")
    assert ("人物", os.path.join("A", "P00001_佐藤")) in {
        (r[0], r[1]) for r in env.conn.execute("SELECT root, rel_dir FROM person_folders WHERE person_id=?", (pid,))}


def test_moved_files_keep_their_person_after_refresh(env):  # lumps plan 1-1, Review Focus 2
    from pmm.lumps.assemble import lump_of

    ids, cat, pid = ready(env)
    bid = plan_person_move(env.conn, env.settings, [cat])
    assert execute_batch(env.conn, env.settings, bid, FakeSnapshot()).done == 4
    refresh(env.conn, env.face_store, env.settings)
    # the new structure is a person root too (config adds it): a moved file is in its new folder's lump, whose
    # folder belongs to the same fixed person
    for f in ids:
        lump = lump_of(env.conn, f)
        assert (lump["root"], lump["rel_dir"], lump["why"]) == ("人物", os.path.join("A", "P00001_佐藤"), "folder")
    got = {r[0] for r in env.conn.execute("SELECT file_id FROM person_files WHERE person_id=?", (pid,))}
    assert set(ids) <= got


def test_file_in_a_placed_combo_folder_keeps_its_combo(env):  # final review, Important 2
    import ntpath

    from pmm.structure.members import _combo
    from pmm.structure.persons import fix

    env.folder("person", "A", [1] * 4)
    env.folder("person", "B", [2] * 4)
    env.build()
    pa, pb = fix(env.conn, ("person", "A"), NOW), fix(env.conn, ("person", "B"), NOW)
    cid = _combo(env.conn, [pa, pb])
    bid = env.conn.execute("INSERT INTO batches(kind, state) VALUES ('person_move', 'done')").lastrowid
    rel = ntpath.join("A", "P00001_P00002")
    env.conn.execute("INSERT INTO placed(person_id, combo_id, path, batch_id) VALUES (NULL, ?, ?, ?)",
                     (cid, ntpath.normpath(ntpath.join(str(env.target), rel)), bid))
    fid = env.conn.execute("INSERT INTO files(root, rel_path, kind, size, present, analysis_state)"
                           " VALUES ('人物', ?, 'image', 1, 1, 'done')", (ntpath.join(rel, "two.jpg"),)).lastrowid
    env.conn.commit()
    refresh(env.conn, env.face_store, env.settings)
    row = env.conn.execute("SELECT combo_id, reason FROM person_files WHERE file_id=?", (fid,)).fetchone()
    assert tuple(row) == (cid, "combo")


def test_undo_restores_file_row(env):
    ids, cat, pid = ready(env)
    bid = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    undo_batch(env.conn, env.settings, bid)
    assert row(env, ids[0]) == ("person", "A\\f0.jpg")
    assert env.conn.execute("SELECT COUNT(*) FROM placed").fetchone()[0] == 0
    assert ("人物", os.path.join("A", "P00001_佐藤")) not in {
        (r[0], r[1]) for r in env.conn.execute("SELECT root, rel_dir FROM person_folders")}


def test_recover_and_resolve_relocate(env):
    ids, cat, pid = ready(env)
    bid = plan_person_move(env.conn, env.settings, [cat])

    def mover_then_crash(src, dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.rename(src, dst)
        raise KeyboardInterrupt  # the file moved but the run stopped before recording it

    with pytest.raises(KeyboardInterrupt):
        execute_batch(env.conn, env.settings, bid, FakeSnapshot(), mover_then_crash)
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())  # resumes: the running op is found done
    assert all(row(env, f)[0] == "人物" for f in ids)


def test_resolve_op_relocates(env):
    ids, cat, pid = ready(env)
    bid = plan_person_move(env.conn, env.settings, [cat])
    op = env.conn.execute("SELECT id, src, dst FROM move_ops WHERE batch_id=? ORDER BY seq LIMIT 1", (bid,)).fetchone()
    os.makedirs(os.path.dirname(op[2]), exist_ok=True)
    os.rename(op[1], op[2])
    env.conn.execute("UPDATE batches SET state='running' WHERE id=?", (bid,))
    env.conn.execute("UPDATE move_ops SET state='ambiguous' WHERE id=?", (op[0],))
    env.conn.commit()
    resolve_op(env.conn, env.settings, op[0], "done")
    fid = env.conn.execute("SELECT file_id FROM move_ops WHERE id=?", (op[0],)).fetchone()[0]
    assert row(env, fid)[0] == "人物"


def test_scan_after_move_no_duplicates(env):
    ids, cat, pid = ready(env)
    bid = plan_person_move(env.conn, env.settings, [cat])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    before = env.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    scan_roots(env.conn, env.settings)
    assert env.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == before
    assert all(env.conn.execute("SELECT present FROM files WHERE id=?", (f,)).fetchone()[0] == 1 for f in ids)


def test_dup_retreat_unchanged(env):
    ids, cat, pid = ready(env)
    bid = env.plan([ids[0]])
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert row(env, ids[0]) == ("person", "A\\f0.jpg")


def test_stale_row_at_destination_does_not_block(env):
    ids, cat, pid = ready(env)
    # a row the scan left behind (file gone) at the very place the move picks
    env.conn.execute("INSERT INTO files(root, rel_path, kind, present) VALUES ('人物', ?, 'image', 0)",
                     (os.path.join("A", "P00001_佐藤", "f0.jpg"),))
    env.conn.commit()
    bid = plan_person_move(env.conn, env.settings, [cat])
    rep = execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert rep.done == 4 and row(env, ids[0]) == ("人物", os.path.join("A", "P00001_佐藤", "f0.jpg"))
    undo_batch(env.conn, env.settings, bid)
    assert row(env, ids[0]) == ("person", "A\\f0.jpg")


def test_single_people_folder_is_not_placed(env):
    env.folder("person", "A", [1] * 4)
    s = env.folder("person", "S", [7])
    realize(env, s)
    env.build()
    bid = plan_person_move(env.conn, env.settings, None, single=True)
    from pmm.structure.members import refresh
    refresh(env.conn, env.face_store, env.settings)  # the one-file person now has a person_files row
    execute_batch(env.conn, env.settings, bid, FakeSnapshot())
    assert row(env, s[0])[1].endswith("f0.jpg") and "未分類" in row(env, s[0])[1]
    assert env.conn.execute("SELECT COUNT(*) FROM placed").fetchone()[0] == 0
    assert env.conn.execute("SELECT COUNT(*) FROM person_folders WHERE rel_dir LIKE '%未分類%'").fetchone()[0] == 0
