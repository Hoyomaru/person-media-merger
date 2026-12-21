"""migrate (design doc 2.6): a made-up v25 DB (from fixtures/schema_v25.sql) with made-up shards and thumbnails under
tmp_path. Never a real DB or data_dir."""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from conftest import Lines, run_worker
from pmm_worker import config, db, migrate, scan
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled, ExitCode, WorkerError

FIXTURE = Path(__file__).parent / "fixtures" / "schema_v25.sql"
DINO_DIM, FACE_DIM, SIGLIP_DIM = 3, 4, 2
DINO_ROWS, FACE_ROWS = 7, 3
# made-up model files (a few bytes each): migrate links models/ like thumbs/
MODELS = ("models/insightface/models/buffalo_l/det_10g.onnx", "models/dinov2-small/model.onnx")


def shard_bytes(sid: int, rows: int, dim: int) -> bytes:
    return bytes((sid * 31 + i) % 256 for i in range(rows * dim * 2))


def put(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_old(tmp_path: Path) -> tuple[Path, Path]:
    """An old data_dir with pmm.sqlite (v25), feature shards, thumbnails and model files.

    files 1-8 (3 is a sidecar whose parent is a later id; 4 is gone), frames and faces on dino shard 1 and face
    shard 2, a siglip shard 3 (not carried over), and three frame grab matches: image 6 retreated, image 7 retreated
    and brought back, image 8's match dismissed."""
    old_data = tmp_path / "old"
    old_db = old_data / "pmm.sqlite"
    old_data.mkdir()
    conn = sqlite3.connect(old_db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(FIXTURE.read_text(encoding="utf-8"))
    fp = scan.fp_settings_json(settings("人物"))
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)", [("schema_version", "25"), (scan.FP_SETTINGS_KEY, fp)]
    )
    files = [
        (1, "人物", "女優\\花子\\写真1.jpg", "image", None, 1, "q"),
        (2, "人物", "女優\\花子\\動画.mp4", "video", None, 1, None),
        (3, "Pre", "b.xmp", "sidecar", 5, 1, None),
        (4, "Pre", "a.jpg\x00gone:9", "image", None, 0, None),
        (5, "Pre", "b.mp4", "video", None, 1, None),
        (6, "Pre", "grab1.jpg", "image", None, 1, None),
        (7, "Pre", "grab2.jpg", "image", None, 1, None),
        (8, "Pre", "grab3 😀.jpg", "image", None, 1, None),
    ]
    conn.executemany(
        "INSERT INTO files (id, root, rel_path, kind, parent_id, present, detail_q, size, analysis_state)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 100, 'done')",
        files,
    )
    media = [f[0] for f in files if f[3] != "sidecar"]
    conn.executemany(
        "INSERT INTO frames (id, file_id, idx, pts, phash, dino_shard, dino_row) VALUES (?, ?, 0, 0.0, 7, 1, ?)",
        [(10 + fid, fid, row) for row, fid in enumerate(media)],
    )
    conn.executemany(
        "INSERT INTO faces (id, file_id, frame_id, det_score, emb_shard, emb_row) VALUES (?, ?, ?, 0.9, ?, ?)",
        [(100, 1, 11, 2, 0), (101, 2, 12, 2, 1), (102, 4, 14, 2, 2), (103, 5, 15, None, None)],
    )
    conn.executemany(
        "INSERT INTO feature_shards (id, kind, path, dim, committed_rows) VALUES (?, ?, ?, ?, ?)",
        [
            (1, "dino", "00001.f16", DINO_DIM, DINO_ROWS),
            (2, "face", "00002.f16", FACE_DIM, FACE_ROWS),
            (3, "siglip", "00003.f16", SIGLIP_DIM, 2),
        ],
    )
    # dino has two garbage rows past committed_rows (an analysis that crashed): they are not copied
    put(old_data / "features" / "dino" / "00001.f16", shard_bytes(1, DINO_ROWS + 2, DINO_DIM))
    put(old_data / "features" / "face" / "00002.f16", shard_bytes(2, FACE_ROWS, FACE_DIM))
    put(old_data / "features" / "siglip" / "00003.f16", shard_bytes(3, 2, SIGLIP_DIM))
    conn.executemany(
        "INSERT INTO dup_groups (id, kind, status) VALUES (?, 'framegrab', ?)",
        [(1, "decided"), (2, "decided"), (3, "dismissed")],
    )
    conn.executemany(
        "INSERT INTO framegrab_matches (id, image_id, video_id, pts, ncc, not_grab, frame_thumb, group_id)"
        " VALUES (?, ?, 5, 1.5, 0.9, 0, ?, ?)",
        [(m, 5 + m, f"thumbs/framegrab/{m}.jpg", m) for m in (1, 2, 3)],
    )
    conn.executemany(
        "INSERT INTO batches (id, kind, state) VALUES (?, 'framegrab_retreat', ?)", [(1, "done"), (2, "undone")]
    )
    conn.executemany(
        "INSERT INTO move_ops (batch_id, seq, file_id, state) VALUES (?, 1, ?, ?)", [(1, 6, "done"), (2, 7, "undone")]
    )
    conn.executemany(
        "INSERT INTO framegrab_checked (image_id, fp, checked_at, matched) VALUES (?, 'b2:x', 't', 1)",
        [(6,), (7,), (8,)],
    )
    conn.execute(
        "INSERT INTO people_decisions (kind, a_root, a_dir, verdict, decided_at) VALUES ('pair', '人物', 'x', 'same', 't')"
    )
    conn.commit()
    conn.close()
    for rel in ("thumbs/0/1.jpg", "thumbs/0/2.jpg", "thumbs/framegrab/2.jpg", *MODELS):
        put(old_data / rel, rel.encode())
    return old_db, old_data


def snapshot(d: Path) -> dict[str, tuple[bytes, int]]:
    """Every file under d with its bytes and mtime: the old data_dir must be the same after a migration."""
    return {str(p.relative_to(d)): (p.read_bytes(), p.stat().st_mtime_ns) for p in d.rglob("*") if p.is_file()}


@pytest.fixture
def old(tmp_path: Path) -> tuple[Path, Path]:
    return make_old(tmp_path)


@pytest.fixture
def new_data(tmp_path: Path) -> Path:
    d = tmp_path / "new"
    d.mkdir()
    return d


def settings(*root_names: str, **analysis: Any) -> config.Settings:
    raw: dict[str, Any] = {
        "roots": [{"name": n, "path": f"X:\\{i}", "kind": "unsorted"} for i, n in enumerate(root_names)]
    }
    if analysis:
        raw["analysis"] = analysis
    return config.load(raw)


def run(old: tuple[Path, Path], new_data: Path, out: Lines, *, s: config.Settings | None = None, **kw: Any) -> dict:
    old_db, old_data = old
    summary = migrate.migrate(
        old_db, old_data, new_data, s or settings("人物", "Pre"), out.emit, kw.pop("cancel", CancelWatch()), {}, **kw
    )
    out.emit.result(summary)  # the summary must be a valid result line
    return summary


def open_new(new_data: Path) -> sqlite3.Connection:
    return db.open_db(new_data)


def test_migrate_carries_over_the_analysis_and_nothing_else(old, new_data, out):
    before = snapshot(old[1])
    summary = run(old, new_data, out)

    counts = {"files": 8, "frames": 7, "faces": 4, "feature_shards": 2, "framegrab_matches": 2, "framegrab_checked": 3}
    assert summary["counts"] == counts
    assert summary["framegrab_skipped"] == 1
    assert summary["shards"] == {"files": 2, "bytes": (DINO_ROWS * DINO_DIM + FACE_ROWS * FACE_DIM) * 2}
    assert summary["thumbs"] == {"linked": 3, "copied": 0}
    assert summary["models"] == {"linked": 2, "copied": 0}
    assert summary["vectors_checked"] == 3
    assert summary["fp_settings_copied"] is True
    assert summary["unknown_roots"] == [] and summary["fp_settings_differ"] is False
    assert out.items() == []
    assert sorted(os.listdir(new_data)) == ["features", "models", "pmm.sqlite", "thumbs"]  # no .partial, no -wal

    conn = open_new(new_data)
    try:
        for table, n in counts.items():
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == n
        cols = [r[1] for r in conn.execute("PRAGMA table_info(files)")]
        assert "detail_q" not in cols
        # checked with the old pmm's DINOv2: framegrab checks them again with DINOv3
        assert conn.execute("SELECT DISTINCT kind FROM framegrab_checked").fetchall() == [("dino",)]
        rows = dict(conn.execute("SELECT id, rel_path FROM files"))
        assert rows[4] == "a.jpg\x00gone:9" and rows[8] == "grab3 😀.jpg"
        assert conn.execute("SELECT parent_id FROM files WHERE id = 3").fetchone()[0] == 5
        assert conn.execute("SELECT id, kind, path, committed_rows FROM feature_shards ORDER BY id").fetchall() == [
            (1, "dino", "00001.f16", DINO_ROWS),
            (2, "face", "00002.f16", FACE_ROWS),
        ]
        # image 6 was retreated: its match is gone; 7 was brought back and 8 dismissed: both open again
        assert conn.execute(
            "SELECT id, image_id, status, decided_at FROM framegrab_matches ORDER BY id"
        ).fetchall() == [
            (2, 7, "open", None),
            (3, 8, "open", None),
        ]
        for table in ("persons", "folders", "verdicts", "move_log"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        assert meta["schema_version"] == db.SCHEMA_VERSION
        assert meta["face_model"] == "buffalo_l"  # the old pmm's vectors
        assert meta[scan.FP_SETTINGS_KEY] == scan.fp_settings_json(settings("人物"))
        source = json.loads(meta[migrate.MIGRATED_KEY])
        assert source["counts"] == counts and source["framegrab_skipped"] == 1
        assert source["from"] == str(old[0]) and source["size"] == old[0].stat().st_size
        run_row = conn.execute("SELECT id, command, status, summary_json FROM worker_runs").fetchall()
        assert [(r[0], r[1], r[2]) for r in run_row] == [(summary["run_id"], "migrate", "done")]
        assert json.loads(run_row[0][3])["counts"] == counts
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()

    # the shards: exactly the committed rows (the garbage past them is not copied); siglip stays behind
    feats = new_data / "features"
    assert (feats / "dino" / "00001.f16").read_bytes() == shard_bytes(1, DINO_ROWS, DINO_DIM)
    assert (feats / "face" / "00002.f16").read_bytes() == shard_bytes(2, FACE_ROWS, FACE_DIM)
    assert not (feats / "siglip").exists()
    for rel in ("thumbs/0/1.jpg", "thumbs/0/2.jpg", "thumbs/framegrab/2.jpg", *MODELS):
        assert (new_data / rel).samefile(old[1] / rel)
    assert snapshot(old[1]) == before  # nothing in the old data_dir changed (and nothing was added)

    phases = [x["id"] for x in out.lines if x["t"] == "phase"]
    assert phases == ["check", "rows", "shards", "thumbs", "models", "verify"]


def test_dry_run_counts_and_makes_nothing(old, new_data, out):
    before = snapshot(old[1])
    summary = run(old, new_data, out, dry_run=True)
    assert summary["dry_run"] is True
    assert summary["counts"]["files"] == 8 and summary["counts"]["framegrab_matches"] == 2
    assert summary["framegrab_skipped"] == 1
    assert summary["shards"]["files"] == 2
    assert "run_id" not in summary
    assert os.listdir(new_data) == []
    assert snapshot(old[1]) == before


def test_warns_about_roots_and_fingerprint_settings_the_new_config_does_not_match(old, new_data, out):
    summary = run(old, new_data, out, s=settings("人物", video_fp_chunk_bytes=4096), dry_run=True)
    assert summary["unknown_roots"] == ["Pre"]
    assert summary["fp_settings_differ"] is True
    assert len(out.items("warn")) == 2


def test_old_db_without_fingerprint_settings_copies_none(old, new_data, out):
    conn = sqlite3.connect(old[0])
    conn.execute("DELETE FROM meta WHERE key = ?", (scan.FP_SETTINGS_KEY,))
    conn.commit()
    conn.close()
    summary = run(old, new_data, out)
    assert summary["fp_settings_copied"] is False
    conn = open_new(new_data)
    assert conn.execute("SELECT 1 FROM meta WHERE key = ?", (scan.FP_SETTINGS_KEY,)).fetchone() is None
    conn.close()


def test_a_shard_without_rows_needs_no_file(old, new_data, out):
    conn = sqlite3.connect(old[0])
    conn.execute("INSERT INTO feature_shards (id, kind, path, dim, committed_rows) VALUES (4, 'face', '', 4, 0)")
    conn.commit()
    conn.close()
    summary = run(old, new_data, out)
    assert summary["shards"]["files"] == 3
    assert (new_data / "features" / "face" / "00004.f16").read_bytes() == b""


def expect_error(old, new_data, out, code: ExitCode, **kw: Any) -> WorkerError:
    with pytest.raises(WorkerError) as e:
        run(old, new_data, out, **kw)
    assert e.value.code == code, e.value.detail
    return e.value


@pytest.mark.parametrize("leftover", ["pmm.sqlite", "pmm.sqlite.partial", "features", "thumbs", "models"])
def test_stops_on_an_earlier_db_or_leftovers(old, new_data, out, leftover):
    (new_data / leftover).write_bytes(b"keep me") if "." in leftover else (new_data / leftover).mkdir()
    expect_error(old, new_data, out, ExitCode.BAD_ARGS)
    if leftover == "pmm.sqlite":
        assert (new_data / leftover).read_bytes() == b"keep me"
    assert sorted(os.listdir(new_data)) == [leftover]


def test_stops_when_the_new_data_dir_overlaps_the_old_one(old, out):
    inside = old[1] / "new"
    inside.mkdir()
    expect_error(old, inside, out, ExitCode.BAD_ARGS)
    expect_error(old, old[1], out, ExitCode.BAD_ARGS)


def test_stops_on_another_schema_version(old, new_data, out):
    conn = sqlite3.connect(old[0])
    conn.execute("UPDATE meta SET value = '24' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    expect_error(old, new_data, out, ExitCode.SCHEMA_MISMATCH)
    assert os.listdir(new_data) == []


def test_stops_on_a_short_shard_file_before_making_anything(old, new_data, out):
    face = old[1] / "features" / "face" / "00002.f16"
    face.write_bytes(face.read_bytes()[:-1])
    expect_error(old, new_data, out, ExitCode.FAILED)
    assert os.listdir(new_data) == []


def test_stops_while_the_old_db_has_wal_content(old, new_data, out):
    wal = old[0].with_name("pmm.sqlite-wal")
    wal.write_bytes(b"\0" * 32)  # never read: the run stops first
    expect_error(old, new_data, out, ExitCode.BAD_ARGS)
    assert os.listdir(new_data) == []
    wal.write_bytes(b"")  # an empty one is what a closed WAL database may leave
    run(old, new_data, out, dry_run=True)


def test_an_old_db_written_during_the_run_stops_before_the_rename(old, new_data, out, monkeypatch):
    link = migrate._link_tree

    def and_touch(*a):
        os.utime(old[0], ns=(1, 1))  # the old pmm wrote the DB meanwhile
        return link(*a)

    monkeypatch.setattr(migrate, "_link_tree", and_touch)
    expect_error(old, new_data, out, ExitCode.FAILED)
    assert not (new_data / "pmm.sqlite").exists()
    assert (new_data / "pmm.sqlite.partial").exists()


def test_stops_on_too_little_free_space(old, new_data, out, monkeypatch):
    monkeypatch.setattr(migrate, "_free_bytes", lambda _path: 10)
    expect_error(old, new_data, out, ExitCode.BAD_ARGS)
    assert os.listdir(new_data) == []


def break_old(old_db: Path, sql: str) -> None:
    conn = sqlite3.connect(old_db)  # foreign keys are off by default: the old DB can hold a dangling row
    conn.execute(sql)
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    ("sql", "says"),
    [
        ("UPDATE faces SET emb_row = 3 WHERE id = 102", "範囲"),  # past committed_rows
        ("UPDATE frames SET dino_shard = 3 WHERE id = 11", "範囲"),  # a siglip shard: not carried over
        ("UPDATE faces SET file_id = 99 WHERE id = 100", "外部キー"),  # a file that is not there
    ],
)
def test_checks_stop_before_the_db_gets_its_name(old, new_data, out, sql, says):
    break_old(old[0], sql)
    assert says in expect_error(old, new_data, out, ExitCode.FAILED).message
    assert not (new_data / "pmm.sqlite").exists()
    conn = sqlite3.connect(new_data / "pmm.sqlite.partial")
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0  # rolled back
    conn.close()


def test_thumbnails_are_copied_when_they_cannot_be_linked(old, new_data, out, monkeypatch):
    def no_link(src, dst):
        raise OSError(17, "not the same device")

    monkeypatch.setattr(os, "link", no_link)
    summary = run(old, new_data, out)
    assert summary["thumbs"] == {"linked": 0, "copied": 3}
    assert summary["models"] == {"linked": 0, "copied": 2}
    copy, orig = new_data / "thumbs" / "0" / "1.jpg", old[1] / "thumbs" / "0" / "1.jpg"
    assert copy.read_bytes() == orig.read_bytes() and not copy.samefile(orig)


def test_models_stay_where_the_new_settings_put_them(old, new_data, out):
    # [analysis] models_dir is set: the models are read from there, so models/ is not carried over (design doc 12, Q12)
    summary = run(old, new_data, out, s=settings("人物", "Pre", models_dir="D:\\models"))
    assert summary["models"] is None
    assert not (new_data / "models").exists()
    assert [x["id"] for x in out.lines if x["t"] == "phase"] == ["check", "rows", "shards", "thumbs", "verify"]


class CancelAfter(CancelWatch):
    def __init__(self, n: int):
        super().__init__()
        self._left = n

    def check(self) -> None:
        self._left -= 1
        if self._left < 0:
            raise Cancelled()


def test_cancel_leaves_only_the_partial_db(old, new_data, out):
    with pytest.raises(Cancelled):
        run(old, new_data, out, cancel=CancelAfter(3))
    assert not (new_data / "pmm.sqlite").exists()
    assert (new_data / "pmm.sqlite.partial").exists()


def test_cli_migrate_then_refuses_to_run_again(protocol, old, new_data, tmp_path):
    old_db, old_data = old
    cfg = tmp_path / "pmm.toml"
    cfg.write_text('[[roots]]\nname = "人物"\npath = "X:\\\\p"\nkind = "person"\n', encoding="utf-8")
    args = ("migrate", "--from", old_db, "--from-data", old_data, "--to-data", new_data, "--config", cfg)
    code, lines, err = run_worker(protocol, *args, "--dry-run")
    assert code == 0, err
    assert lines[0]["t"] == "hello" and lines[0]["run_id"] is None
    assert lines[-2]["t"] == "result" and lines[-2]["dry_run"] is True
    assert not (new_data / "pmm.sqlite").exists()

    code, lines, err = run_worker(protocol, *args)
    assert code == 0, err
    result = next(x for x in lines if x["t"] == "result")
    assert result["run_id"] == 1 and result["counts"]["files"] == 8
    assert [x["t"] for x in lines][-1] == "bye"

    code, lines, _ = run_worker(protocol, *args)
    assert code == ExitCode.BAD_ARGS
    assert lines[-2]["t"] == "error" and lines[-2]["kind"] == "config"

    # the new data_dir is an ordinary one now
    code, lines, err = run_worker(protocol, "ping", "--data-dir", new_data)
    assert code == 0, err
