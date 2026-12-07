"""pmm tags: features of the thumbnails and of the representative faces, then the tags of every unit.

Steps 1-3 (scene features, look features) commit as they go, so stopping loses nothing and the next run goes on
from there. Step 4 (unit_tags) is worked out first and written in one transaction, so a stop leaves the tags of
the previous run. Only counts and times are reported: never a file or folder name.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable

import cv2
import numpy as np

from pmm.analysis.pipeline import DecodeJob, decode_image
from pmm.analysis.store import FeatureStore
from pmm.analysis.thumbs import thumb_path
from pmm.config import Settings
from pmm.media.frames import iter_keyframes
from pmm.move.journal import now_iso
from pmm.tags.hidden import hidden_of
from pmm.tags.judge import file_scene_hits, look_tags, scene_tags
from pmm.tags.model import TagModel
from pmm.tags.units import Unit, tag_units
from pmm.tags.vocab import Tag, Vocab, load_vocab

BATCH = 64  # images per model call and per commit
CHUNK = 4096  # feature rows per probability calculation
GRID = 3


def _read_file(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def abs_path(settings: Settings, root_name: str, rel: str) -> str | None:
    root = next((r for r in settings.roots if r.name == root_name), None)
    return os.path.normpath(os.path.join(root.path, rel)) if root else None


@dataclass
class TagsReport:
    scene_new: int = 0
    look_new: int = 0
    look_failed: int = 0
    units: int = 0
    seconds: float = 0.0


# ------------------------------------------------------------------ small pieces

def crop_look(rgb: np.ndarray, bbox: tuple[float, float, float, float]) -> np.ndarray:
    """The face and the upper body as a square: the box centre is the horizontal centre, the width is 2.5 times
    the box width, the top is half a box height above the box, the bottom three box heights below it. The
    square holds that rectangle; outside the image the edge colour is repeated."""
    x1, y1, x2, y2 = (float(v) for v in bbox)
    w, h = max(x2 - x1, 1.0), max(y2 - y1, 1.0)
    left, right = (x1 + x2) / 2 - 1.25 * w, (x1 + x2) / 2 + 1.25 * w
    top, bottom = y1 - 0.5 * h, y2 + 3.0 * h
    side = max(2, int(round(max(right - left, bottom - top))))
    x0 = int(round((left + right) / 2 - side / 2))
    y0 = int(round((top + bottom) / 2 - side / 2))
    ih, iw = rgb.shape[:2]
    pad_l, pad_t = max(0, -x0), max(0, -y0)
    pad_r, pad_b = max(0, x0 + side - iw), max(0, y0 + side - ih)
    if pad_l or pad_t or pad_r or pad_b:
        rgb = cv2.copyMakeBorder(rgb, pad_t, pad_b, pad_l, pad_r, cv2.BORDER_REPLICATE)
    x0, y0 = x0 + pad_l, y0 + pad_t
    return np.ascontiguousarray(rgb[y0:y0 + side, x0:x0 + side])


def _thumb_rgb(path: Path) -> np.ndarray | None:
    try:
        bgr = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    except OSError:
        return None
    return None if bgr is None else cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)


def _grid_cells(rgb: np.ndarray) -> list[np.ndarray]:
    h, w = rgb.shape[:2]
    hs, ws = [round(i * h / GRID) for i in range(GRID + 1)], [round(i * w / GRID) for i in range(GRID + 1)]
    return [rgb[hs[r]:hs[r + 1], ws[c]:ws[c + 1]] for r in range(GRID) for c in range(GRID)]


def _threshold_of(settings: Settings) -> Callable[[Tag], float]:
    return lambda t: t.threshold if t.threshold is not None else settings.tags.threshold


def _text_feats(model: TagModel, tags: list[Tag]) -> np.ndarray:
    """One feature per tag: the mean of its prompts' features (L2-normalised again)."""
    out = np.zeros((len(tags), model.dim), dtype=np.float32)
    if not tags:
        return out
    prompts = [p for t in tags for p in t.prompts]
    emb = model.embed_texts(prompts)
    k = 0
    for i, t in enumerate(tags):
        v = emb[k:k + len(t.prompts)].mean(axis=0)
        k += len(t.prompts)
        out[i] = v / max(float(np.linalg.norm(v)), 1e-12)
    return out


def _kind_tags(vocab: Vocab, kind: str) -> list[Tag]:
    return [t for t in vocab.tags if t.kind == kind]


def _rows(store: FeatureStore, locs: list[tuple[int, int]], dim: int) -> np.ndarray:
    """Features of (shard, row) pairs, in that order."""
    out = np.zeros((len(locs), dim), dtype=np.float32)
    by_shard: dict[int, list[int]] = {}
    for i, (shard, _) in enumerate(locs):
        by_shard.setdefault(shard, []).append(i)
    for shard, idx in by_shard.items():
        vecs, found = store.rows(shard, [locs[i][1] for i in idx])
        if not found.all():
            raise RuntimeError("a saved tag feature is missing from its shard")
        out[idx] = vecs
    return out


# ------------------------------------------------------------------ step 2: scene features

def _scene_features(conn: sqlite3.Connection, settings: Settings, model: TagModel, store: FeatureStore,
                    prog=None) -> int:
    todo = conn.execute(
        "SELECT f.id, f.kind, f.fp FROM files f WHERE f.kind IN ('image','video') AND f.analysis_state='done'"
        " AND NOT EXISTS (SELECT 1 FROM tag_scene_feats t WHERE t.file_id=f.id AND t.fp IS f.fp) ORDER BY f.id").fetchall()
    done = 0
    batch: list[tuple[int, int, str | None, np.ndarray]] = []

    def flush() -> None:
        nonlocal done
        if not batch:
            return
        try:
            feats = model.embed_images([b[3] for b in batch])
            locs = store.append(np.asarray(feats, dtype=np.float32))
            for fid in {b[0] for b in batch}:
                conn.execute("DELETE FROM tag_scene_feats WHERE file_id=?", (fid,))
            conn.executemany("INSERT INTO tag_scene_feats(file_id, cell, fp, shard, row) VALUES (?,?,?,?,?)",
                             [(b[0], b[1], b[2], s, r) for b, (s, r) in zip(batch, locs, strict=True)])
            store.commit()
            conn.commit()
        except BaseException:
            conn.rollback()
            store.discard()
            raise
        done += len({b[0] for b in batch})
        batch.clear()

    if prog is not None:
        prog.phase("場面の特徴", len(todo))
    for r in todo:
        if prog is not None:
            prog.advance()
        rgb = _thumb_rgb(thumb_path(settings.data_dir, r["id"]))
        if rgb is None:
            continue  # no thumbnail (yet): later
        if r["kind"] == "image":
            batch.append((r["id"], -1, r["fp"], rgb))
        else:
            batch += [(r["id"], i, r["fp"], c) for i, c in enumerate(_grid_cells(rgb))]
        if len(batch) >= BATCH:
            flush()
    flush()
    return done


# ------------------------------------------------------------------ step 3: look features

def _look_features(conn: sqlite3.Connection, settings: Settings, model: TagModel, store: FeatureStore,
                   units: list[Unit], read_bytes: Callable[[str], bytes], prog=None) -> tuple[int, int]:
    face_ids = sorted({f for u in units for f in u.rep_faces})
    jobs: dict[int, list[sqlite3.Row]] = {}
    for i in range(0, len(face_ids), 500):
        part = face_ids[i:i + 500]
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            "SELECT fa.id AS face_id, fa.file_id, fa.x1, fa.y1, fa.x2, fa.y2, fr.pts, f.fp, f.root, f.rel_path,"
            " f.kind, f.size, f.mtime_ns, t.fp AS done_fp, t.file_id AS done_file, t.face_id AS done"
            " FROM faces fa JOIN frames fr ON fr.id = fa.frame_id JOIN files f ON f.id = fa.file_id"
            f" LEFT JOIN tag_look_feats t ON t.face_id = fa.id WHERE fa.id IN ({marks}) ORDER BY fa.id", part):
            if r["done"] is not None and r["done_fp"] == r["fp"] and r["done_file"] == r["file_id"]:
                continue  # already looked at (or failed) for this very file
            jobs.setdefault(r["file_id"], []).append(r)

    new = failed = skipped = 0
    ok: list[tuple[int, int, str | None, np.ndarray]] = []
    bad: list[tuple[int, int, str | None, str]] = []

    def flush() -> None:
        nonlocal new, failed
        if not ok and not bad:
            return
        try:
            if ok:
                locs = store.append(np.asarray(model.embed_images([o[3] for o in ok]), dtype=np.float32))
                conn.executemany(
                    "INSERT OR REPLACE INTO tag_look_feats(face_id, file_id, fp, shard, row, failed) VALUES (?,?,?,?,?,NULL)",
                    [(o[0], o[1], o[2], s, r) for o, (s, r) in zip(ok, locs, strict=True)])
                store.commit()
            conn.executemany(
                "INSERT OR REPLACE INTO tag_look_feats(face_id, file_id, fp, shard, row, failed) VALUES (?,?,?,NULL,NULL,?)",
                bad)
            conn.commit()
        except BaseException:
            conn.rollback()
            store.discard()
            raise
        new += len(ok)
        failed += len(bad)
        ok.clear()
        bad.clear()

    if prog is not None:
        prog.phase("見た目の特徴", len(jobs))
    for file_id, rows in jobs.items():
        if prog is not None:
            prog.advance()
        head = rows[0]
        path = abs_path(settings, head["root"], head["rel_path"])
        fail = None
        if path is None:
            fail = "transient"  # not stored: a root that is not mounted may be back next time
        else:
            try:
                st = os.stat(path)
            except OSError:
                fail = "transient"  # missing or unreachable (NAS off): counted, retried next run
            else:
                if st.st_size != head["size"] or st.st_mtime_ns != head["mtime_ns"]:
                    fail = "changed"
        crops: dict[int, np.ndarray] = {}
        if fail is None:
            try:
                crops = _crops_of_file(path, head["kind"], rows, read_bytes)
            except OSError:
                fail = "transient"  # a read that failed on the way: not the file's fault, try again next run
            except Exception:  # noqa: BLE001 - a content problem: remembered as "decode" until the fingerprint changes
                fail = "decode"
        for r in rows:
            if fail == "transient":
                skipped += 1
            elif fail is not None:
                bad.append((r["face_id"], file_id, r["fp"], fail))
            elif r["face_id"] in crops:
                ok.append((r["face_id"], file_id, r["fp"], crops[r["face_id"]]))
            else:
                bad.append((r["face_id"], file_id, r["fp"], "decode"))
        if len(ok) >= BATCH:
            flush()
    flush()
    return new, failed + skipped


def _crops_of_file(path: str, kind: str, rows: list[sqlite3.Row], read_bytes: Callable[[str], bytes]) -> dict[int, np.ndarray]:
    out: dict[int, np.ndarray] = {}
    if kind == "image":
        dec = decode_image(DecodeJob("image", path, read_bytes(path), 0.0, 0))
        if dec.status != "ok" or not dec.frames:
            raise ValueError("decode")
        fr = dec.frames[0]
        for r in rows:
            bbox = tuple(float(r[k]) / fr.scale for k in ("x1", "y1", "x2", "y2"))
            out[r["face_id"]] = crop_look(fr.rgb, bbox)
        return out
    times = sorted({float(r["pts"] or 0.0) for r in rows})
    frames = list(iter_keyframes(path, times))
    if not frames:
        raise ValueError("decode")
    for r in rows:
        t = float(r["pts"] or 0.0)
        _, rgb = min(frames, key=lambda f: abs(f[0] - t))
        out[r["face_id"]] = crop_look(rgb, tuple(float(r[k]) for k in ("x1", "y1", "x2", "y2")))
    return out


# ------------------------------------------------------------------ probabilities

def _scene_probs(conn: sqlite3.Connection, model: TagModel, store: FeatureStore, txt: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(file id of each feature row, probability of each scene word for it), over every file with features."""
    rows = conn.execute("SELECT file_id, shard, row FROM tag_scene_feats ORDER BY file_id, cell").fetchall()
    fid = np.array([r[0] for r in rows], dtype=np.int64)
    probs = np.zeros((len(rows), len(txt)), dtype=np.float32)
    if len(rows) and len(txt):
        for i in range(0, len(rows), CHUNK):
            part = rows[i:i + CHUNK]
            probs[i:i + len(part)] = model.prob(_rows(store, [(r[1], r[2]) for r in part], model.dim), txt)
    return fid, probs


def _look_probs(conn: sqlite3.Connection, model: TagModel, store: FeatureStore, txt: np.ndarray,
                faces: set[int]) -> dict[int, np.ndarray]:
    """face id -> probability of each look word, for the faces with a feature that matches the file now."""
    out: dict[int, np.ndarray] = {}
    if not faces or not len(txt):
        return out
    ids = sorted(faces)
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ",".join("?" * len(part))
        rows = conn.execute(
            "SELECT t.face_id, t.shard, t.row FROM tag_look_feats t JOIN faces fa ON fa.id = t.face_id"
            f" JOIN files f ON f.id = fa.file_id WHERE t.failed IS NULL AND t.fp IS f.fp AND t.file_id = fa.file_id AND t.face_id IN ({marks})",
            part).fetchall()
        if rows:
            p = model.prob(_rows(store, [(r[1], r[2]) for r in rows], model.dim), txt)
            out.update({r[0]: p[k] for k, r in enumerate(rows)})
    return out


def _unit_scene_hits(unit: Unit, fid: np.ndarray, probs: np.ndarray, thr: np.ndarray, min_cells: int,
                     by_file: dict[int, np.ndarray]) -> np.ndarray:
    idx = [by_file[f] for f in unit.files if f in by_file]
    if not idx:
        return np.zeros((0, probs.shape[1]), dtype=bool)
    rows = np.concatenate(idx)
    cells = np.concatenate([np.full(len(ix), n, dtype=np.int64) for n, ix in enumerate(idx)])
    return file_scene_hits(probs[rows], cells, thr, min_cells)


def _file_index(fid: np.ndarray) -> dict[int, np.ndarray]:
    out: dict[int, list[int]] = {}
    for i, f in enumerate(fid.tolist()):
        out.setdefault(f, []).append(i)
    return {f: np.array(v, dtype=np.int64) for f, v in out.items()}


# ------------------------------------------------------------------ the run

def run_tags(conn: sqlite3.Connection, settings: Settings, model: TagModel, *,
             read_bytes: Callable[[str], bytes] = _read_file, note: Callable[[str], None] = print,
             now: Callable[[], str] = now_iso, prog=None) -> TagsReport:
    """`prog`, if given, is a pmm.progress.Progress told the three steps."""
    t0 = time.monotonic()
    vocab = load_vocab(settings.tags.vocab_file)
    look_vocab, scene_vocab = _kind_tags(vocab, "look"), _kind_tags(vocab, "scene")
    thr_of = _threshold_of(settings)
    report = TagsReport()
    feats_dir = Path(settings.data_dir) / "features" / "siglip"
    with FeatureStore(conn, feats_dir, "siglip", model.dim) as store:  # the lock: the search screen keeps off the GPU
        units = tag_units(conn, settings)
        report.units = len(units)
        report.scene_new = _scene_features(conn, settings, model, store, prog)
        note(f"場面の特徴: 新しく {report.scene_new} 件")
        report.look_new, report.look_failed = _look_features(conn, settings, model, store, units, read_bytes, prog)
        note(f"見た目の特徴: 新しく {report.look_new} 件、読めなかった {report.look_failed} 件")

        look_txt, scene_txt = _text_feats(model, look_vocab), _text_feats(model, scene_vocab)
        fid, sprobs = _scene_probs(conn, model, store, scene_txt)
        by_file = _file_index(fid)
        scene_thr = np.array([thr_of(t) for t in scene_vocab], dtype=np.float64)
        lprobs = _look_probs(conn, model, store, look_txt, {f for u in units for f in u.rep_faces})

        rows: list[tuple] = []
        counts = {"look": 0, "scene": 0}
        if prog is not None:
            prog.phase("判定", len(units))
        for u in units:
            if prog is not None:
                prog.advance()
            hidden = hidden_of(conn, u.folders)
            found: list[tuple[Tag, float]] = []
            reps = [lprobs[f] for f in u.rep_faces if f in lprobs]
            if reps and look_vocab:
                found += look_tags(np.stack(reps), vocab, thr_of, settings.tags.look_common)
            hits = _unit_scene_hits(u, fid, sprobs, scene_thr, settings.tags.scene_video_cells, by_file)
            if hits.shape[0] and scene_vocab:
                found += scene_tags(hits, vocab, settings.tags.scene_min_share)
            where = (u.person_id, "", "") if u.person_id is not None else (None, u.key[0], u.key[1])
            for tag, value in found:
                if tag.id in hidden:
                    continue
                counts[tag.kind] += 1
                rows.append((*where, tag.id, tag.kind, float(value), int(tag.in_name), tag.name))
        try:
            conn.execute("DELETE FROM unit_tags")
            conn.executemany("INSERT INTO unit_tags(person_id, root, rel_dir, tag_id, kind, value, in_name, name)"
                             " VALUES (?,?,?,?,?,?,?,?)", rows)
            conn.execute("INSERT INTO tag_runs(created_at, model, vocab_fp, stats_json) VALUES (?,?,?,?)",
                         (now(), settings.tags.model, vocab.fingerprint(), json.dumps(
                             {"units": len(units), "scene_new": report.scene_new, "look_new": report.look_new,
                              "look_failed": report.look_failed, "tags": counts})))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    if prog is not None:
        prog.end_phase()
    report.seconds = time.monotonic() - t0
    note(f"タグ: 人物 {report.units} 件、付いたタグ {len(rows)} 件（{report.seconds:.1f} 秒）")
    return report


def tag_stats(conn: sqlite3.Connection, settings: Settings, model: TagModel) -> list[dict]:
    """Per word: how many files (scene: files over the threshold; look: representative faces over it) and how
    many units would carry it, and p50 / p90 / p99 of its probability. Writes nothing."""
    vocab = load_vocab(settings.tags.vocab_file)
    look_vocab, scene_vocab = _kind_tags(vocab, "look"), _kind_tags(vocab, "scene")
    thr_of = _threshold_of(settings)
    feats_dir = Path(settings.data_dir) / "features" / "siglip"
    units = tag_units(conn, settings)
    store = FeatureStore(conn, feats_dir, "siglip", model.dim, read_only=True)
    fid, sprobs = _scene_probs(conn, model, store, _text_feats(model, scene_vocab))
    by_file = _file_index(fid)
    scene_thr = np.array([thr_of(t) for t in scene_vocab], dtype=np.float64)
    lprobs = _look_probs(conn, model, store, _text_feats(model, look_vocab), {f for u in units for f in u.rep_faces})
    out: list[dict] = []

    def pct(a: np.ndarray) -> dict:
        if a.size == 0:
            return {"p50": 0.0, "p90": 0.0, "p99": 0.0}
        return {f"p{q}": float(np.percentile(a, q)) for q in (50, 90, 99)}

    face_mat = np.stack(list(lprobs.values())) if lprobs else np.zeros((0, len(look_vocab)), dtype=np.float32)
    unit_look = [look_tags(np.stack([lprobs[f] for f in u.rep_faces if f in lprobs]), vocab, thr_of,
                           settings.tags.look_common) if any(f in lprobs for f in u.rep_faces) else [] for u in units]
    for j, t in enumerate(look_vocab):
        col = face_mat[:, j]
        out.append({"name": t.name, "kind": "look", "files": int((col >= thr_of(t)).sum()),
                    "units": sum(any(x.id == t.id for x, _ in found) for found in unit_look), **pct(col)})
    unit_hits = [_unit_scene_hits(u, fid, sprobs, scene_thr, settings.tags.scene_video_cells, by_file) for u in units]
    unit_scene = [scene_tags(h, vocab, settings.tags.scene_min_share) if h.shape[0] else [] for h in unit_hits]
    for j, t in enumerate(scene_vocab):
        col = sprobs[:, j] if sprobs.size else np.zeros(0)
        files = sum(int(h[:, j].sum()) for h in unit_hits if h.shape[0])
        out.append({"name": t.name, "kind": "scene", "files": files,
                    "units": sum(any(x.id == t.id for x, _ in found) for found in unit_scene), **pct(col)})
    return out
