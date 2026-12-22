"""scan (design doc 4.3): the old pmm's scanner tests, carried over, plus the `folders` rows of person roots.
Only made-up folders under tmp_path."""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from conftest import Lines, run_worker
from pmm_worker import config, db, locks, scan
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled, ExitCode, WorkerError
from pmm_worker.fs.fingerprint import full_hash


@pytest.fixture
def conn(data_dir: Path):
    c = db.open_db(data_dir)
    yield c
    c.close()


def make_root(tmp_path: Path, name: str = "root") -> Path:
    d = tmp_path / name
    d.mkdir()
    return d


def put(root: Path, rel: str, data: bytes = b"x", mtime_ns: int | None = None) -> str:
    p = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    if mtime_ns is not None:
        os.utime(p, ns=(mtime_ns, mtime_ns))
    return p


def settings_of(*roots: tuple[str, Path | str, str], **sections: dict[str, Any]) -> config.Settings:
    raw: dict[str, Any] = {"roots": [{"name": n, "path": str(p), "kind": k} for n, p, k in roots], **sections}
    return config.load(raw)


def settings_for(root: Path, kind: str = "unsorted") -> config.Settings:
    return settings_of(("R", root, kind))


def do_scan(conn: sqlite3.Connection, settings: config.Settings, out: Lines, **kw: Any) -> scan.ScanReport:
    rep = scan.scan_roots(conn, settings, out.emit, CancelWatch(), **kw)
    assert not conn.in_transaction
    return rep


def rows(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return {r["rel_path"]: r for r in cur.execute("SELECT * FROM files")}


def folders(conn: sqlite3.Connection, root: str = "R") -> dict[str, tuple[int, int]]:
    """rel_dir -> (id, present)"""
    return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT rel_dir, id, present FROM folders WHERE root=?", (root,))}


def test_scan_classifies_media_sidecar_other(tmp_path, conn, out):
    root = make_root(tmp_path)
    for rel in ("a.mp4", "a.srt", "b.txt", "c.jpg"):
        put(root, rel, b"data-" + rel.encode())
    rep = do_scan(conn, settings_for(root), out)
    r = rows(conn)
    assert (r["a.mp4"]["kind"], r["c.jpg"]["kind"], r["b.txt"]["kind"]) == ("video", "image", "other")
    assert r["a.srt"]["kind"] == "sidecar" and r["a.srt"]["parent_id"] == r["a.mp4"]["id"]
    assert r["a.mp4"]["fp"] and r["c.jpg"]["fp"] is None and r["a.srt"]["fp"] is None
    assert r["a.mp4"]["root"] == "R"
    assert rep.new == 4


def test_sidecar_prefers_video_and_ignores_case_and_other_folders(tmp_path, conn, out):
    root = make_root(tmp_path)
    sub_x = os.path.join("sub", "x.txt")
    for rel in ("x.jpg", "X.MP4", "x.json", sub_x, os.path.join("sub", "y.mp4")):
        put(root, rel)
    do_scan(conn, settings_for(root), out)
    r = rows(conn)
    assert r["x.json"]["parent_id"] == r["X.MP4"]["id"]
    assert r[sub_x]["kind"] == "other"


def test_sidecars_with_the_whole_name_or_a_language(tmp_path, conn, out):
    root = make_root(tmp_path)
    parents = {
        "x.jpg.xmp": "x.jpg",  # not the video of the same stem
        "X.MP4.json": "x.mp4",
        "x.xmp": "x.mp4",
        "z.ja.srt": "z.mkv",
        "z.zh-Hans.ass": "z.mkv",
        "z.en.forced.srt": "z.mkv",
        "w.part2.srt": None,  # not a language: another video's
        "z.ja.txt": None,  # not a subtitle
        "none.jpg.xmp": None,
        "v.ja.srt": "v.ja.mp4",  # its own video, not v.mp4
    }
    for rel in ("x.jpg", "x.mp4", "z.mkv", "w.mp4", "v.mp4", "v.ja.mp4", *parents):
        put(root, rel, b"data-" + rel.encode())
    # recorded as `other` by an earlier version: joined by the next scan
    conn.execute("INSERT INTO files (root, rel_path, kind) VALUES ('R', 'x.jpg.xmp', 'other')")
    exts = [".srt", ".ass", ".xmp", ".json", ".txt"]
    do_scan(conn, settings_of(("R", root, "unsorted"), media={"sidecar_exts": exts}), out)
    r = rows(conn)
    ids = {row["id"]: rel for rel, row in r.items()}
    assert {rel: ids.get(r[rel]["parent_id"]) for rel in parents} == parents
    assert all(r[rel]["kind"] == ("sidecar" if p else "other") for rel, p in parents.items())


def test_scan_excludes_retreat_and_special_dirs(tmp_path, conn, out):
    root = make_root(tmp_path)
    for d in (
        "_重複退避",
        "_フレーム切り抜き退避",
        "_ごみファイル退避",
        "_切り抜き",
        ".zfs",
        "#recycle",
        "$RECYCLE.BIN",
        os.path.join("sub", "_重複退避"),
    ):
        put(root, os.path.join(d, "x.jpg"))
    keep = os.path.join("keep", "k.jpg")
    put(root, keep)
    # a retreat folder renamed in [move] is still never scanned
    s = settings_of(("R", root, "person"), move={"retreat_framegrab_dirname": "_切り抜き"})
    do_scan(conn, s, out)
    assert list(rows(conn)) == [keep]
    assert sorted(folders(conn)) == ["", "keep", "sub"]


def test_rescan_detects_change_and_missing(tmp_path, conn, out):
    root = make_root(tmp_path)
    s = settings_for(root)
    put(root, "a.mp4", b"A" * 100, mtime_ns=10**18)
    put(root, "b.jpg", b"B", mtime_ns=10**18)
    put(root, "gone.jpg", b"G", mtime_ns=10**18)
    do_scan(conn, s, out)
    fp1 = rows(conn)["a.mp4"]["fp"]
    conn.execute("UPDATE files SET full_hash='h', analysis_state='done' WHERE rel_path='b.jpg'")

    rep = do_scan(conn, s, out)
    assert (rep.new, rep.changed, rep.unchanged, rep.missing) == (0, 0, 3, 0)
    assert rows(conn)["b.jpg"]["full_hash"] == "h" and rows(conn)["b.jpg"]["analysis_state"] == "done"

    put(root, "a.mp4", b"A" * 99 + b"Z", mtime_ns=10**18 + 10_000)
    put(root, "b.jpg", b"BB", mtime_ns=10**18)
    os.remove(os.path.join(str(root), "gone.jpg"))
    rep = do_scan(conn, s, out)
    assert (rep.changed, rep.unchanged, rep.missing) == (2, 0, 1)
    r = rows(conn)
    assert r["a.mp4"]["fp"] != fp1
    assert r["b.jpg"]["full_hash"] is None and r["b.jpg"]["analysis_state"] == "pending"
    assert r["gone.jpg"]["present"] == 0 and len(r) == 3

    put(root, "gone.jpg", b"G", mtime_ns=10**18)
    rep = do_scan(conn, s, out)
    assert rep.unchanged == 3 and rep.missing == 0
    assert rows(conn)["gone.jpg"]["present"] == 1


def test_unreadable_root_does_not_mark_rows_missing(tmp_path, conn, out):
    root = make_root(tmp_path)
    put(root, "a.jpg")
    do_scan(conn, settings_for(root, "person"), out)
    rep = do_scan(conn, settings_for(tmp_path / "nope" / "deeper", "person"), out)
    assert rep.errors and rep.missing == 0 and rep.folders_gone == 0
    assert rows(conn)["a.jpg"]["present"] == 1
    assert folders(conn)[""][1] == 1
    assert rep.unreachable == ["R"]
    assert [x["path"] for x in out.items("error")] == [str(tmp_path / "nope" / "deeper")]


def test_a_root_not_made_yet_on_a_share_that_answers_is_not_unreachable(tmp_path, conn, out):
    rep = do_scan(conn, settings_for(tmp_path / "not-yet", "person"), out)
    assert rep.unreachable == [] and folders(conn) == {}


def test_unreadable_subfolder_is_an_error_but_not_an_unreachable_root(tmp_path, conn, out, monkeypatch):
    root = make_root(tmp_path)
    put(root, "a.jpg")
    put(root, os.path.join("sub", "deep", "b.jpg"))
    s = settings_for(root, "person")
    do_scan(conn, s, out)
    real = os.scandir

    def flaky(path):
        if str(path).endswith("sub"):
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(scan.os, "scandir", flaky)
    rep = do_scan(conn, s, out)
    assert rep.errors == 1 and rep.unreachable == []
    # what is under the folder that could not be listed is not claimed gone
    assert rep.missing == 0 and rep.folders_gone == 0
    assert folders(conn)[os.path.join("sub", "deep")][1] == 1
    assert [x["path"] for x in out.items("warn")] == [os.path.join(str(root), "sub")]


def test_video_read_error_does_not_abort(tmp_path, conn, out, monkeypatch):
    root = make_root(tmp_path)
    put(root, "a.mp4")
    put(root, "b.mp4")
    real = scan.video_fp

    def flaky(path, *a):
        if path.endswith("a.mp4"):
            raise PermissionError("denied")
        return real(path, *a)

    monkeypatch.setattr(scan, "video_fp", flaky)
    rep = do_scan(conn, settings_for(root), out)
    r = rows(conn)
    assert r["a.mp4"]["fp"] is None and r["b.mp4"]["fp"] and rep.errors == 1
    # the read error is tried again next time
    monkeypatch.setattr(scan, "video_fp", real)
    rep = do_scan(conn, settings_for(root), out)
    assert rep.changed == 1 and rows(conn)["a.mp4"]["fp"]


def test_changed_file_resets_stale_probe_data(tmp_path, conn, out):
    root = make_root(tmp_path)
    put(root, "a.mp4", b"one", mtime_ns=1_000_000_000)
    s = settings_for(root)
    do_scan(conn, s, out)
    conn.execute(
        "UPDATE files SET codec='h264', duration=10.0, width=640, height=360,"
        " frame_interval_s=5.0, keyframe_interval_s=2.0, analysis_state='done'"
    )
    put(root, "a.mp4", b"two-longer", mtime_ns=2_000_000_000)
    rep = do_scan(conn, s, out)
    r = rows(conn)["a.mp4"]
    assert rep.changed == 1
    assert r["analysis_state"] == "pending"
    for col in ("codec", "duration", "width", "height", "frame_interval_s", "keyframe_interval_s"):
        assert r[col] is None, col


def test_name_spelled_with_other_case_keeps_its_row(tmp_path, conn, out):
    root = make_root(tmp_path)
    put(root, os.path.join("A", "Pic.jpg"), b"abc", mtime_ns=1_000_000_000)
    st = settings_for(root)
    do_scan(conn, st, out)
    fid = rows(conn)[os.path.join("A", "Pic.jpg")]["id"]
    os.rename(os.path.join(root, "A", "Pic.jpg"), os.path.join(root, "A", "x.tmp"))
    os.rename(os.path.join(root, "A", "x.tmp"), os.path.join(root, "A", "PIC.JPG"))
    rep = do_scan(conn, st, out)
    r = rows(conn)
    assert list(r) == [os.path.join("A", "PIC.JPG")]
    assert r[os.path.join("A", "PIC.JPG")]["id"] == fid and r[os.path.join("A", "PIC.JPG")]["present"] == 1
    assert (rep.new, rep.missing, rep.renamed) == (0, 0, 1)


# --- files moved in Explorer keep their row ---


def two_roots(tmp_path: Path) -> tuple[Path, Path, config.Settings]:
    r = make_root(tmp_path, "R")
    p = make_root(tmp_path, "P")
    return r, p, settings_of(("R", r, "person"), ("P", p, "unsorted"))


def by_place(conn: sqlite3.Connection) -> dict[tuple[str, str], sqlite3.Row]:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return {(row["root"], row["rel_path"]): row for row in cur.execute("SELECT * FROM files")}


def move(src_root: Path, src_rel: str, dst_root: Path, dst_rel: str) -> None:
    dst = os.path.join(str(dst_root), dst_rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.replace(os.path.join(str(src_root), src_rel), dst)


def test_moved_video_keeps_row_and_sidecar_follows(tmp_path, conn, out):
    r, p, s = two_roots(tmp_path)
    put(p, os.path.join("a", "v.mp4"), b"V" * 5000, mtime_ns=10**18)
    put(p, os.path.join("a", "v.srt"), b"sub")
    do_scan(conn, s, out)
    vid = by_place(conn)[("P", os.path.join("a", "v.mp4"))]["id"]
    conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (vid,))
    move(p, os.path.join("a", "v.mp4"), r, os.path.join("x", "v.mp4"))
    move(p, os.path.join("a", "v.srt"), r, os.path.join("x", "v.srt"))
    rep = do_scan(conn, s, out)
    assert (rep.moved, rep.new, rep.missing) == (1, 1, 1)  # the sidecar is new and its old row missing
    rows_ = by_place(conn)
    v = rows_[("R", os.path.join("x", "v.mp4"))]
    assert v["id"] == vid and v["present"] == 1 and v["analysis_state"] == "done"
    assert sum(1 for k in rows_ if k[1].endswith("v.mp4")) == 1
    assert rows_[("R", os.path.join("x", "v.srt"))]["parent_id"] == vid


def test_moved_image_with_hash_joins_even_if_renamed(tmp_path, conn, out):
    r, p, s = two_roots(tmp_path)
    path = put(p, "a.jpg", b"img-bytes", mtime_ns=10**18)
    do_scan(conn, s, out)
    fid = by_place(conn)[("P", "a.jpg")]["id"]
    conn.execute("UPDATE files SET full_hash=? WHERE id=?", (full_hash(path), fid))
    move(p, "a.jpg", r, os.path.join("x", "renamed.jpg"))
    rep = do_scan(conn, s, out)
    assert (rep.moved, rep.new, rep.missing) == (1, 0, 0)
    assert by_place(conn)[("R", os.path.join("x", "renamed.jpg"))]["id"] == fid
    assert len(by_place(conn)) == 1


def test_image_without_hash_needs_same_name_and_mtime(tmp_path, conn, out):
    r, p, s = two_roots(tmp_path)
    put(p, "a.jpg", b"aaa", mtime_ns=10**18)
    put(p, "b.jpg", b"bbbb", mtime_ns=10**18)
    do_scan(conn, s, out)
    ids = {k[1]: v["id"] for k, v in by_place(conn).items()}
    move(p, "a.jpg", r, os.path.join("x", "a.jpg"))
    move(p, "b.jpg", r, os.path.join("x", "b2.jpg"))
    rep = do_scan(conn, s, out)
    assert (rep.moved, rep.new, rep.missing) == (1, 1, 1)
    rows_ = by_place(conn)
    assert rows_[("R", os.path.join("x", "a.jpg"))]["id"] == ids["a.jpg"]
    assert rows_[("R", os.path.join("x", "b2.jpg"))]["id"] != ids["b.jpg"]
    assert rows_[("P", "b.jpg")]["present"] == 0


def test_a_file_moved_before_a_stopped_scan_is_joined_by_the_next(tmp_path, conn, out, monkeypatch):
    r, p, s = two_roots(tmp_path)
    put(p, "v.mp4", b"V" * 5000, mtime_ns=10**18)
    put(p, os.path.join("a", "i.jpg"), b"img", mtime_ns=10**18)
    put(p, "same.jpg", b"first", mtime_ns=10**18)
    do_scan(conn, s, out)
    ids = {k[1]: v["id"] for k, v in by_place(conn).items()}
    conn.execute("INSERT INTO persons (id, name, created_at) VALUES (1, 'A', 't')")
    conn.execute(
        "INSERT INTO verdicts (kind, a_person, file_id, decided_at) VALUES ('member', 1, ?, 't')", (ids["v.mp4"],)
    )
    move(p, "v.mp4", r, os.path.join("x", "v.mp4"))
    move(p, os.path.join("a", "i.jpg"), r, os.path.join("x", "i.jpg"))
    # another file now stands where the moved one was: its row is marked gone
    move(p, "same.jpg", r, os.path.join("x", "same.jpg"))
    real = scan._join_moves

    def stopped(*args):
        raise Cancelled

    monkeypatch.setattr(scan, "_join_moves", stopped)
    with pytest.raises(Cancelled):
        do_scan(conn, s, out)
    monkeypatch.setattr(scan, "_join_moves", real)
    assert not conn.in_transaction
    put(p, "same.jpg", b"another one", mtime_ns=2 * 10**18)
    rep = do_scan(conn, s, out)
    rows_ = by_place(conn)
    at = {k: v["id"] for k, v in rows_.items() if v["present"]}
    for name, was in (("v.mp4", "v.mp4"), ("i.jpg", os.path.join("a", "i.jpg")), ("same.jpg", "same.jpg")):
        assert at[("R", os.path.join("x", name))] == ids[was], name
    assert at[("P", "same.jpg")] not in ids.values()
    assert rep.moved == 3
    assert min(rep.new, rep.missing) >= 0
    # nothing more to join
    again = do_scan(conn, s, out)
    assert (again.moved, again.new, again.missing, again.changed) == (0, 0, 0, 0)


def test_what_is_not_an_unfinished_move_stays_apart(tmp_path, conn, out):
    """A retreated file's row is kept for the undo, and a row with anything of its own is no leftover."""
    r, p, s = two_roots(tmp_path)
    for name in ("retreated.mp4", "judged.mp4", "analysed.mp4"):
        put(p, name, name.encode() * 500, mtime_ns=10**18)
    do_scan(conn, s, out)
    old = {k[1]: v["id"] for k, v in by_place(conn).items()}
    conn.execute("UPDATE files SET present=0")
    conn.execute(
        "INSERT INTO move_log (batch, seq, action, file_id, src, dst, state, created_at, updated_at)"
        " VALUES (1, 1, 'retreat', ?, 'a', 'b', 'done', 't', 't')",
        (old["retreated.mp4"],),
    )
    for name in old:
        move(p, name, r, name)
    scan.scan_roots(conn, s, out.emit, CancelWatch(), [root for root in s.roots if root.name == "P"])
    # as a stopped scan would have left them, then used
    for name in old:
        fp = conn.execute("SELECT fp FROM files WHERE id=?", (old[name],)).fetchone()[0]
        path = os.path.join(str(r), name)
        conn.execute(
            "INSERT INTO files (root, rel_path, kind, size, mtime_ns, fp) VALUES ('R', ?, 'video', ?, ?, ?)",
            (name, os.path.getsize(path), 10**18, fp),
        )
    new = {k[1]: v["id"] for k, v in by_place(conn).items() if k[0] == "R"}
    conn.execute("INSERT INTO verdicts (kind, file_id, decided_at) VALUES ('skip', ?, 't')", (new["judged.mp4"],))
    conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (new["analysed.mp4"],))
    rep = do_scan(conn, s, out)
    assert rep.moved == 0
    assert {k[1]: v["id"] for k, v in by_place(conn).items() if k[0] == "R"} == new


def test_two_copies_are_not_joined(tmp_path, conn, out):
    r, p, s = two_roots(tmp_path)
    put(p, "v.mp4", b"V" * 5000, mtime_ns=10**18)
    do_scan(conn, s, out)
    put(r, os.path.join("x", "v.mp4"), b"V" * 5000, mtime_ns=10**18)
    put(r, os.path.join("y", "v.mp4"), b"V" * 5000, mtime_ns=10**18)
    os.remove(os.path.join(str(p), "v.mp4"))
    rep = do_scan(conn, s, out)
    assert (rep.moved, rep.new, rep.missing) == (0, 2, 1)


def test_join_moves_stale_row_out_of_the_way(tmp_path, conn, out):
    r, p, s = two_roots(tmp_path)
    put(p, "v.mp4", b"V" * 5000, mtime_ns=10**18)
    put(r, os.path.join("x", "v.mp4"), b"old other", mtime_ns=10**18)
    do_scan(conn, s, out)
    os.remove(os.path.join(str(r), "x", "v.mp4"))
    do_scan(conn, s, out)  # the old file at x\v.mp4 is now a missing row there
    vid = by_place(conn)[("P", "v.mp4")]["id"]
    move(p, "v.mp4", r, os.path.join("x", "v.mp4"))
    rep = do_scan(conn, s, out)
    assert rep.moved == 1
    rows_ = by_place(conn)
    assert rows_[("R", os.path.join("x", "v.mp4"))]["id"] == vid
    assert any(scan.GONE in k[1] for k in rows_)


def test_a_file_where_a_retreated_one_stood_gets_its_own_row(tmp_path, conn, out):
    """The old scanner looked at move_ops for this; now the gone row (present=0) is enough."""
    root = make_root(tmp_path)
    s = settings_for(root, "person")
    put(root, os.path.join("p", "a.jpg"), b"first", mtime_ns=10**18)
    do_scan(conn, s, out)
    old = rows(conn)[os.path.join("p", "a.jpg")]["id"]
    os.remove(os.path.join(str(root), "p", "a.jpg"))  # retreated (moved out of the roots)
    do_scan(conn, s, out)
    put(root, os.path.join("p", "a.jpg"), b"second!", mtime_ns=2 * 10**18)
    rep = do_scan(conn, s, out)
    r = by_place(conn)
    assert rep.new == 1 and r[("R", os.path.join("p", "a.jpg"))]["id"] != old
    assert r[("R", os.path.join("p", "a.jpg") + f"{scan.GONE}{old}")]["present"] == 0


# --- folders of person roots ---

# a made-up person root with two levels of category folders, people at different depths
TREE = [
    os.path.join("ジャンルA", "下位1", "人物あ", "a1.jpg"),
    os.path.join("ジャンルA", "下位1", "人物あ", "旅行", "a2.jpg"),
    os.path.join("ジャンルA", "下位2", "人物い", "i1.mp4"),
    os.path.join("ジャンルA", "人物う", "u1.jpg"),
    os.path.join("ジャンルB", "人物え", "e1.jpg"),
    os.path.join("ジャンルB", "_重複退避", "x.jpg"),
]
TREE_DIRS = {
    "",
    "ジャンルA",
    os.path.join("ジャンルA", "下位1"),
    os.path.join("ジャンルA", "下位1", "人物あ"),
    os.path.join("ジャンルA", "下位1", "人物あ", "旅行"),
    os.path.join("ジャンルA", "下位2"),
    os.path.join("ジャンルA", "下位2", "人物い"),
    os.path.join("ジャンルA", "人物う"),
    "ジャンルB",
    os.path.join("ジャンルB", "人物え"),
}


def person_tree(tmp_path: Path) -> tuple[Path, Path, config.Settings]:
    person = make_root(tmp_path, "人物別")
    pre = make_root(tmp_path, "Pre")
    for rel in TREE:
        put(person, rel, rel.encode())
    put(pre, os.path.join("まとめ", "p.jpg"))
    os.makedirs(os.path.join(person, "空のフォルダ"))
    return person, pre, settings_of(("人物", person, "person"), ("Pre", pre, "unsorted"))


def test_every_folder_of_a_person_root_gets_a_row(tmp_path, conn, out):
    _person, _pre, s = person_tree(tmp_path)
    rep = do_scan(conn, s, out)
    got = folders(conn, "人物")
    assert set(got) == TREE_DIRS | {"空のフォルダ"}
    assert all(present == 1 for _, present in got.values())
    assert rep.folders_new == len(TREE_DIRS) + 1 and rep.folders_gone == 0
    assert folders(conn, "Pre") == {}  # only person roots
    # new rows start unset and estimated, for folder-stats
    assert conn.execute("SELECT DISTINCT role, role_source FROM folders").fetchall() == [("unset", "estimated")]
    # a second scan changes nothing
    rep = do_scan(conn, s, out)
    assert (rep.folders_new, rep.folders_gone) == (0, 0) and folders(conn, "人物") == got


def test_a_folder_gone_keeps_its_row_with_present_0(tmp_path, conn, out):
    person, _pre, s = person_tree(tmp_path)
    do_scan(conn, s, out)
    before = folders(conn, "人物")
    sub = os.path.join("ジャンルA", "下位1")
    conn.execute(
        "UPDATE folders SET role='person', role_source='owner' WHERE rel_dir=?", (os.path.join(sub, "人物あ"),)
    )
    os.rename(os.path.join(person, sub), os.path.join(tmp_path, "outside"))  # moved out of the root
    rep = do_scan(conn, s, out)
    got = folders(conn, "人物")
    gone = {sub, os.path.join(sub, "人物あ"), os.path.join(sub, "人物あ", "旅行")}
    assert rep.folders_gone == 3 and rep.folders_new == 0
    assert {d for d, (_, present) in got.items() if not present} == gone
    assert got.keys() == before.keys()
    # back again: the same rows, with the owner's role
    os.rename(os.path.join(tmp_path, "outside"), os.path.join(person, sub))
    rep = do_scan(conn, s, out)
    assert (rep.folders_new, rep.folders_gone) == (0, 0)
    assert folders(conn, "人物") == before
    assert conn.execute(
        "SELECT role, role_source FROM folders WHERE rel_dir=?", (os.path.join(sub, "人物あ"),)
    ).fetchone() == ("person", "owner")


def test_a_folder_spelled_with_other_case_keeps_its_row(tmp_path, conn, out):
    root = make_root(tmp_path)
    put(root, os.path.join("Cat", "Person", "a.jpg"))
    s = settings_for(root, "person")
    do_scan(conn, s, out)
    before = folders(conn)
    os.rename(os.path.join(root, "Cat"), os.path.join(root, "tmp"))
    os.rename(os.path.join(root, "tmp"), os.path.join(root, "CAT"))
    rep = do_scan(conn, s, out)
    got = folders(conn)
    assert set(got) == {"", "CAT", os.path.join("CAT", "Person")}
    assert got["CAT"] == before["Cat"] and got[os.path.join("CAT", "Person")] == before[os.path.join("Cat", "Person")]
    assert (rep.folders_new, rep.folders_gone, rep.renamed) == (0, 0, 1)


def test_roots_option_scans_only_those(tmp_path, conn, out):
    _person, _pre, s = person_tree(tmp_path)
    rep = do_scan(conn, s, out, roots=scan.pick_roots(s, "pre"))
    assert rep.new == 1 and folders(conn, "人物") == {}
    assert [r.name for r in scan.pick_roots(s, "Pre, 人物 ,pre")] == ["Pre", "人物"]
    with pytest.raises(WorkerError) as e:
        scan.pick_roots(s, "Pre,どこか")
    assert e.value.code == ExitCode.BAD_ARGS


def test_other_fingerprint_settings_stop_before_anything_is_read(tmp_path, conn, out):
    root = make_root(tmp_path)
    put(root, "a.mp4", b"V" * 100)
    do_scan(conn, settings_for(root), out)
    put(root, "b.jpg")
    other = settings_of(("R", root, "unsorted"), analysis={"video_fp_chunk_bytes": 1024})
    with pytest.raises(WorkerError) as e:
        do_scan(conn, other, out)
    assert e.value.code == ExitCode.BAD_ARGS and e.value.kind == "config"
    assert list(rows(conn)) == ["a.mp4"]
    stored = conn.execute("SELECT value FROM meta WHERE key=?", (scan.FP_SETTINGS_KEY,)).fetchone()[0]
    assert json.loads(stored) == {"points": [0.0, 0.25, 0.5, 0.75, 1.0], "chunk_bytes": 262144}


class CancelAt(CancelWatch):
    """Cancelled at the n-th check (counting from 1)."""

    def __init__(self, n: int):
        super().__init__()
        self.calls = 0
        self.n = n

    def check(self) -> None:
        self.calls += 1
        if self.calls >= self.n:
            self.cancel()
        super().check()


def test_cancel_stops_at_a_file_boundary_and_keeps_what_was_written(tmp_path, data_dir, conn, out):
    root = make_root(tmp_path)
    for i in range(10):
        put(root, f"{i}.jpg")
    # check 1 is the walk's one folder, checks 2.. are the files: cancelled before the fifth file
    with pytest.raises(Cancelled):
        scan.scan_roots(conn, settings_for(root), out.emit, CancelAt(6))
    assert not conn.in_transaction
    other = db.open_db(data_dir)
    try:
        assert other.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 4
    finally:
        other.close()


def test_writes_are_short_transactions(tmp_path, conn):
    now = [0.0]
    tx = scan._Tx(conn, clock=lambda: now[0])
    tx.execute("INSERT INTO meta (key, value) VALUES ('t1', '1')")
    assert conn.in_transaction
    now[0] = scan.MAX_HOLD_S / 2
    tx.tick()
    assert conn.in_transaction
    now[0] = scan.MAX_HOLD_S
    tx.tick()
    assert not conn.in_transaction


def test_progress_and_phases(tmp_path, conn, out):
    root = make_root(tmp_path)
    put(root, "a.mp4", b"V" * 100)
    put(root, "b.mp4", b"W" * 100)
    put(root, "c.jpg")
    do_scan(conn, settings_for(root), out)
    phases = [(x["id"], x["total"]) for x in out.lines if x["t"] == "phase"]
    assert phases == [("walk", None), ("video_fp", 2)]
    last = [x for x in out.lines if x["t"] == "progress"]
    assert {(x["phase"], x["done"]) for x in last} >= {("walk", 3), ("video_fp", 2)}


# --- the command ---


def write_config(data_dir: Path, *roots: tuple[str, Path, str]) -> None:
    text = "".join(
        f"[[roots]]\nname = {json.dumps(n)}\npath = {json.dumps(str(p))}\nkind = {json.dumps(k)}\n" for n, p, k in roots
    )
    (data_dir / "pmm.toml").write_text(text, encoding="utf-8")


def test_cli_scan(tmp_path, data_dir, protocol):
    person, pre, _ = person_tree(tmp_path)
    write_config(data_dir, ("人物", person, "person"), ("Pre", pre, "unsorted"))
    code, lines, _err = run_worker(protocol, "scan", "--data-dir", data_dir)
    assert code == 0
    result = next(x for x in lines if x["t"] == "result")
    assert result["new"] == len(TREE) and result["unreachable"] == []
    assert result["folders"] == {"new": len(TREE_DIRS) + 1, "gone": 0}
    assert lines[0]["t"] == "hello" and lines[-1] == {**lines[-1], "t": "bye", "status": "done"}
    conn = db.open_db(data_dir)
    try:
        status, summary = conn.execute("SELECT status, summary_json FROM worker_runs").fetchone()
        assert status == "done" and json.loads(summary)["new"] == len(TREE)
    finally:
        conn.close()


def test_cli_scan_unreachable_root_is_reported(tmp_path, data_dir, protocol):
    root = make_root(tmp_path)
    put(root, "a.jpg")
    write_config(data_dir, ("R", root, "unsorted"), ("Gone", tmp_path / "nope" / "deeper", "unsorted"))
    code, lines, _err = run_worker(protocol, "scan", "--data-dir", data_dir)
    assert code == 0
    result = next(x for x in lines if x["t"] == "result")
    assert result["new"] == 1 and result["unreachable"] == ["Gone"]
    assert any(x["t"] == "item" and x["level"] == "error" for x in lines)


@pytest.mark.parametrize(
    "toml",
    [
        "",  # no roots
        '[[roots]]\nname = "R"\npath = "C:\\\\x"\nkind = "other"\n',
        '[[roots]]\nname = "R"\npath = "C:\\\\x"\nkind = "person"\n[analysis]\nvideo_fp_points = []\n',
    ],
)
def test_cli_scan_bad_settings_exit_4(data_dir, protocol, toml):
    (data_dir / "pmm.toml").write_text(toml, encoding="utf-8")
    code, lines, _err = run_worker(protocol, "scan", "--data-dir", data_dir)
    assert code == 4
    assert [x["t"] for x in lines][-2:] == ["error", "bye"] and lines[-2]["kind"] == "config"


def test_cli_scan_unknown_root_exit_4(tmp_path, data_dir, protocol):
    write_config(data_dir, ("R", make_root(tmp_path), "unsorted"))
    code, _lines, _err = run_worker(protocol, "scan", "--data-dir", data_dir, "--roots", "X")
    assert code == 4


def test_cli_scan_takes_the_fs_lock(tmp_path, data_dir, protocol):
    write_config(data_dir, ("R", make_root(tmp_path), "unsorted"))
    with locks.hold(data_dir, "fs"):
        code, _lines, _err = run_worker(protocol, "scan", "--data-dir", data_dir)
    assert code == 6
