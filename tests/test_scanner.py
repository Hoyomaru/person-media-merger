from __future__ import annotations

import os
import sqlite3

import pytest

from pmm.config import Root, default_settings
from pmm.db import open_db
from pmm.scan.scanner import scan_roots


@pytest.fixture
def conn(tmp_path):
    c = open_db(tmp_path / "data" / "pmm.sqlite")
    yield c
    c.close()


def make_root(tmp_path):
    d = tmp_path / "root"
    d.mkdir()
    return d


def put(root, rel, data=b"x", mtime_ns=None):
    p = os.path.join(str(root), rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    if mtime_ns is not None:
        os.utime(p, ns=(mtime_ns, mtime_ns))
    return p


def settings_for(root):
    return default_settings([Root("R", str(root), "unsorted")])


def rows(conn):
    return {r["rel_path"]: r for r in conn.execute("SELECT * FROM files")}


def test_scan_classifies_media_sidecar_other(tmp_path, conn):
    root = make_root(tmp_path)
    for rel in ("a.mp4", "a.srt", "b.txt", "c.jpg"):
        put(root, rel, b"data-" + rel.encode())
    rep = scan_roots(conn, settings_for(root))
    r = rows(conn)
    assert (r["a.mp4"]["kind"], r["c.jpg"]["kind"], r["b.txt"]["kind"]) == ("video", "image", "other")
    assert r["a.srt"]["kind"] == "sidecar" and r["a.srt"]["parent_id"] == r["a.mp4"]["id"]
    assert r["a.mp4"]["fp"] and r["c.jpg"]["fp"] is None and r["a.srt"]["fp"] is None
    assert r["a.mp4"]["root"] == "R"
    assert rep.new == 4 and rep.other_files == [os.path.join(str(root), "b.txt")]


def test_sidecar_prefers_video_and_ignores_case_and_other_folders(tmp_path, conn):
    root = make_root(tmp_path)
    sub_x = os.path.join("sub", "x.txt")
    for rel in ("x.jpg", "X.MP4", "x.json", sub_x, os.path.join("sub", "y.mp4")):
        put(root, rel)
    scan_roots(conn, settings_for(root))
    r = rows(conn)
    assert r["x.json"]["parent_id"] == r["X.MP4"]["id"]
    assert r[sub_x]["kind"] == "other"


def test_scan_excludes_retreat_and_special_dirs(tmp_path, conn):
    root = make_root(tmp_path)
    for d in ("_重複退避", "_フレーム切り抜き退避", ".zfs", "#recycle", "$RECYCLE.BIN",
              os.path.join("sub", "_重複退避")):
        put(root, os.path.join(d, "x.jpg"))
    keep = os.path.join("keep", "k.jpg")
    put(root, keep)
    scan_roots(conn, settings_for(root))
    assert list(rows(conn)) == [keep]


def test_rescan_detects_change_and_missing(tmp_path, conn):
    root = make_root(tmp_path)
    s = settings_for(root)
    put(root, "a.mp4", b"A" * 100, mtime_ns=10**18)
    put(root, "b.jpg", b"B", mtime_ns=10**18)
    put(root, "gone.jpg", b"G", mtime_ns=10**18)
    scan_roots(conn, s)
    fp1 = rows(conn)["a.mp4"]["fp"]
    conn.execute("UPDATE files SET full_hash='h', analysis_state='done' WHERE rel_path='b.jpg'")
    conn.commit()

    rep = scan_roots(conn, s)
    assert (rep.new, rep.changed, rep.unchanged, rep.missing) == (0, 0, 3, 0)
    assert rows(conn)["b.jpg"]["full_hash"] == "h" and rows(conn)["b.jpg"]["analysis_state"] == "done"

    put(root, "a.mp4", b"A" * 99 + b"Z", mtime_ns=10**18 + 10_000)
    put(root, "b.jpg", b"BB", mtime_ns=10**18)
    os.remove(os.path.join(str(root), "gone.jpg"))
    rep = scan_roots(conn, s)
    assert (rep.changed, rep.unchanged, rep.missing) == (2, 0, 1)
    r = rows(conn)
    assert r["a.mp4"]["fp"] != fp1
    assert r["b.jpg"]["full_hash"] is None and r["b.jpg"]["analysis_state"] == "pending"
    assert r["gone.jpg"]["present"] == 0 and len(r) == 3

    put(root, "gone.jpg", b"G", mtime_ns=10**18)
    rep = scan_roots(conn, s)
    assert rep.unchanged == 3 and rep.missing == 0
    assert rows(conn)["gone.jpg"]["present"] == 1
    assert isinstance(conn, sqlite3.Connection)


def test_unreadable_root_does_not_mark_rows_missing(tmp_path, conn):
    root = make_root(tmp_path)
    put(root, "a.jpg")
    s = settings_for(root)
    scan_roots(conn, s)
    gone = default_settings([Root("R", str(tmp_path / "nope" / "deeper"), "unsorted")])
    rep = scan_roots(conn, gone)
    assert rep.errors and rep.missing == 0
    assert rows(conn)["a.jpg"]["present"] == 1
    assert rep.unreachable == ["R"]


def test_a_root_not_made_yet_on_a_share_that_answers_is_not_unreachable(tmp_path, conn):
    """[people] target_dir before the first move: its folder is not there yet, the share is."""
    rep = scan_roots(conn, default_settings([Root("R", str(tmp_path / "not-yet"), "person")]))
    assert rep.unreachable == []


def test_unreadable_subfolder_is_an_error_but_not_an_unreachable_root(tmp_path, conn, monkeypatch):
    root = make_root(tmp_path)
    put(root, "a.jpg")
    put(root, os.path.join("sub", "b.jpg"))
    import pmm.scan.scanner as sc

    real = os.scandir

    def flaky(path):
        if str(path).endswith("sub"):
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(sc.os, "scandir", flaky)
    rep = scan_roots(conn, settings_for(root))
    assert rep.errors and rep.unreachable == []


def _cli_config(tmp_path, *roots):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"data_dir = '{tmp_path / 'data'}'\n" + "".join(
        f"[[roots]]\nname = \"{n}\"\npath = '{p}'\nkind = \"unsorted\"\n" for n, p in roots), encoding="utf-8")
    return cfg


def test_cli_scan_fails_when_a_root_cannot_be_reached(tmp_path, capsys):
    from pmm.cli import main

    root = make_root(tmp_path)
    put(root, "a.jpg")
    cfg = _cli_config(tmp_path, ("R", root), ("Gone", tmp_path / "nope" / "deeper"))
    assert main(["scan", "--config", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "new=1" in out  # the reachable root is still read
    assert "届きません" in out and "Gone" in out


def test_cli_scan_warns_about_unreadable_folders_but_goes_on(tmp_path, capsys, monkeypatch):
    import pmm.scan.scanner as sc
    from pmm.cli import main

    root = make_root(tmp_path)
    put(root, os.path.join("sub", "b.jpg"))
    real = os.scandir
    monkeypatch.setattr(sc.os, "scandir", lambda p: (_ for _ in ()).throw(PermissionError("denied"))
                        if str(p).endswith("sub") else real(p))
    assert main(["scan", "--config", str(_cli_config(tmp_path, ("R", root)))]) == 0
    assert "読めなかった場所が 1 件" in capsys.readouterr().out


def test_video_read_error_does_not_abort(tmp_path, conn, monkeypatch):
    root = make_root(tmp_path)
    put(root, "a.mp4")
    put(root, "b.mp4")
    import pmm.scan.scanner as sc

    real = sc.video_fp

    def flaky(path, *a):
        if path.endswith("a.mp4"):
            raise PermissionError("denied")
        return real(path, *a)

    monkeypatch.setattr(sc, "video_fp", flaky)
    rep = scan_roots(conn, settings_for(root))
    r = rows(conn)
    assert r["a.mp4"]["fp"] is None and r["b.mp4"]["fp"] and len(rep.errors) == 1


def test_cli_scan(tmp_path, capsys):
    from pathlib import Path

    from pmm.cli import main

    root = make_root(tmp_path)
    put(root, "a.jpg")
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f'data_dir = \'{tmp_path / "data"}\'\n[[roots]]\nname = "R"\npath = \'{root}\'\nkind = "unsorted"\n',
        encoding="utf-8",
    )
    assert main(["scan", "--config", str(cfg)]) == 0
    assert "new=1" in capsys.readouterr().out
    assert Path(tmp_path / "data" / "pmm.sqlite").exists()


def test_changed_file_resets_stale_probe_data(tmp_path, conn):
    root = make_root(tmp_path)
    put(root, "a.mp4", b"one", mtime_ns=1_000_000_000)
    s = settings_for(root)
    scan_roots(conn, s)
    conn.execute(
        "UPDATE files SET codec='h264', duration=10.0, width=640, height=360,"
        " frame_interval_s=5.0, keyframe_interval_s=2.0, analysis_state='done'"
    )
    conn.commit()
    put(root, "a.mp4", b"two-longer", mtime_ns=2_000_000_000)
    rep = scan_roots(conn, s)
    r = rows(conn)["a.mp4"]
    assert rep.changed == 1
    assert r["analysis_state"] == "pending"
    for col in ("codec", "duration", "width", "height", "frame_interval_s", "keyframe_interval_s"):
        assert r[col] is None, col


def test_name_spelled_with_other_case_keeps_its_row(tmp_path, conn):
    root = make_root(tmp_path)
    put(root, "A/Pic.jpg", b"abc", mtime_ns=1_000_000_000)
    st = settings_for(root)
    scan_roots(conn, st)
    fid = rows(conn)[os.path.join("A", "Pic.jpg")]["id"]
    os.rename(os.path.join(root, "A", "Pic.jpg"), os.path.join(root, "A", "x.tmp"))
    os.rename(os.path.join(root, "A", "x.tmp"), os.path.join(root, "A", "PIC.JPG"))
    rep = scan_roots(conn, st)
    r = rows(conn)
    assert list(r) == [os.path.join("A", "PIC.JPG")]
    assert r[os.path.join("A", "PIC.JPG")]["id"] == fid and r[os.path.join("A", "PIC.JPG")]["present"] == 1
    assert (rep.new, rep.missing, rep.renamed) == (0, 0, 1)


# --- files moved in Explorer keep their row (B1) ---

def two_roots(tmp_path):
    r = tmp_path / "R"
    p = tmp_path / "P"
    r.mkdir()
    p.mkdir()
    return r, p, default_settings([Root("R", str(r), "person"), Root("P", str(p), "unsorted")])


def by_place(conn):
    return {(row["root"], row["rel_path"]): row for row in conn.execute("SELECT * FROM files")}


def move(src_root, src_rel, dst_root, dst_rel):
    dst = os.path.join(str(dst_root), dst_rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    os.replace(os.path.join(str(src_root), src_rel), dst)


def test_moved_video_keeps_row_and_sidecar_follows(tmp_path, conn):
    r, p, s = two_roots(tmp_path)
    put(p, os.path.join("a", "v.mp4"), b"V" * 5000, mtime_ns=10**18)
    put(p, os.path.join("a", "v.srt"), b"sub")
    scan_roots(conn, s)
    vid = by_place(conn)[("P", os.path.join("a", "v.mp4"))]["id"]
    conn.execute("UPDATE files SET analysis_state='done' WHERE id=?", (vid,))
    conn.commit()
    move(p, os.path.join("a", "v.mp4"), r, os.path.join("x", "v.mp4"))
    move(p, os.path.join("a", "v.srt"), r, os.path.join("x", "v.srt"))
    rep = scan_roots(conn, s)
    assert (rep.moved, rep.new, rep.missing) == (1, 1, 1)  # the sidecar is new and its old row missing
    rows_ = by_place(conn)
    v = rows_[("R", os.path.join("x", "v.mp4"))]
    assert v["id"] == vid and v["present"] == 1 and v["analysis_state"] == "done"
    assert sum(1 for k in rows_ if k[1].endswith("v.mp4")) == 1
    assert rows_[("R", os.path.join("x", "v.srt"))]["parent_id"] == vid


def test_moved_image_with_hash_joins_even_if_renamed(tmp_path, conn):
    from pmm.fs.fingerprint import full_hash

    r, p, s = two_roots(tmp_path)
    path = put(p, "a.jpg", b"img-bytes", mtime_ns=10**18)
    scan_roots(conn, s)
    fid = by_place(conn)[("P", "a.jpg")]["id"]
    conn.execute("UPDATE files SET full_hash=? WHERE id=?", (full_hash(path), fid))
    conn.commit()
    move(p, "a.jpg", r, os.path.join("x", "renamed.jpg"))
    rep = scan_roots(conn, s)
    assert (rep.moved, rep.new, rep.missing) == (1, 0, 0)
    assert by_place(conn)[("R", os.path.join("x", "renamed.jpg"))]["id"] == fid
    assert len(by_place(conn)) == 1


def test_image_without_hash_needs_same_name_and_mtime(tmp_path, conn):
    r, p, s = two_roots(tmp_path)
    put(p, "a.jpg", b"aaa", mtime_ns=10**18)
    put(p, "b.jpg", b"bbbb", mtime_ns=10**18)
    scan_roots(conn, s)
    ids = {k[1]: v["id"] for k, v in by_place(conn).items()}
    move(p, "a.jpg", r, os.path.join("x", "a.jpg"))
    move(p, "b.jpg", r, os.path.join("x", "b2.jpg"))
    rep = scan_roots(conn, s)
    assert (rep.moved, rep.new, rep.missing) == (1, 1, 1)
    rows_ = by_place(conn)
    assert rows_[("R", os.path.join("x", "a.jpg"))]["id"] == ids["a.jpg"]
    assert rows_[("R", os.path.join("x", "b2.jpg"))]["id"] != ids["b.jpg"]
    assert rows_[("P", "b.jpg")]["present"] == 0


def test_two_copies_are_not_joined(tmp_path, conn):
    r, p, s = two_roots(tmp_path)
    put(p, "v.mp4", b"V" * 5000, mtime_ns=10**18)
    scan_roots(conn, s)
    put(r, os.path.join("x", "v.mp4"), b"V" * 5000, mtime_ns=10**18)
    put(r, os.path.join("y", "v.mp4"), b"V" * 5000, mtime_ns=10**18)
    os.remove(os.path.join(str(p), "v.mp4"))
    rep = scan_roots(conn, s)
    assert (rep.moved, rep.new, rep.missing) == (0, 2, 1)


def test_join_moves_stale_row_out_of_the_way(tmp_path, conn):
    from pmm.move.relocate import GONE

    r, p, s = two_roots(tmp_path)
    put(p, "v.mp4", b"V" * 5000, mtime_ns=10**18)
    put(r, os.path.join("x", "v.mp4"), b"old other", mtime_ns=10**18)
    scan_roots(conn, s)
    os.remove(os.path.join(str(r), "x", "v.mp4"))
    scan_roots(conn, s)  # the old file at x\v.mp4 is now a missing row there
    vid = by_place(conn)[("P", "v.mp4")]["id"]
    move(p, "v.mp4", r, os.path.join("x", "v.mp4"))
    rep = scan_roots(conn, s)
    assert rep.moved == 1
    rows_ = by_place(conn)
    assert rows_[("R", os.path.join("x", "v.mp4"))]["id"] == vid
    assert any(GONE in k[1] for k in rows_)
