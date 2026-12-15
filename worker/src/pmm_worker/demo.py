"""`demo --to <empty folder>` (M1 plan 1.17): a made-up data_dir and made-up roots, for the new app's screens.

Everything is drawn here: no real settings, database or media is read. To make sure a real data_dir can never be
written to, the destination must be an existing, empty folder. It gets:

    <to>\\data\\    the data_dir: pmm.sqlite, pmm.toml (roots point at <to>\\nas), thumbs\\
    <to>\\nas\\     the stand-in for the share: a person root (categories two levels deep), a Pre root and a genre root

The files are written first and then scanned with the worker's own scan, so `files` and `folders` are exactly what a
scan makes (scanning the demo again changes nothing). On top of that it writes what analysis and matching would
(M2): sizes, frames, faces, thumbnails, persons, folder roles and statistics, and the candidates (`match_candidates`)
of the files to sort. The faces have no feature vectors (M1 has no matching); each made-up person has a face colour
of its own, so a crop shows whose face it is.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from pmm_worker import config, db, scan
from pmm_worker.cancel import CancelWatch
from pmm_worker.errors import Cancelled, ExitCode, WorkerError
from pmm_worker.fs.fingerprint import image_fp_from_bytes
from pmm_worker.protocol import Emitter, now_ts

# the roots, as (name, kind): the folder of each is <to>\nas\<name>
PERSON_ROOT = "人物別"
PRE_ROOT = "Pre"
GENRE_ROOT = "ジャンル別"
ROOTS = ((PERSON_ROOT, "person"), (PRE_ROOT, "unsorted"), (GENRE_ROOT, "genre"))

# the made-up persons: (name, folder in the person root, face colour as BGR)
PERSONS = (
    ("山田花子", "アイドル\\グループA\\山田花子", (60, 80, 220)),
    ("佐藤美咲", "アイドル\\グループA\\佐藤美咲", (200, 120, 40)),
    ("田中ゆい", "アイドル\\ソロ\\田中ゆい", (60, 180, 60)),
    ("鈴木あや", "俳優\\鈴木あや", (170, 60, 170)),
    ("高橋りな", "俳優\\高橋りな", (40, 170, 220)),
)
CATEGORIES = ("", "アイドル", "アイドル\\グループA", "アイドル\\ソロ", "俳優")
CONTENT = ("アイドル\\グループA\\山田花子\\2023",)
GROUP = "集合写真"
SORT = "振り分け待ち"
# the Pre folder whose files have three persons as candidates (M1 plan 5, step 3)
PRE_THREE = "2024-05 撮影"

THUMB_LONG_SIDE = 256  # the old pmm's analysis/thumbs.py
CELL_WIDTH = 160
GRID_COLS = 3
GRID_CELLS = 9
JPEG_QUALITY = 90
VIDEO_FPS = 10
VIDEO_SECONDS = 9  # one scene a second; the frames table has one frame per scene (frame_interval_s 1)
VIDEO_SIZE = (640, 360)
VIDEO_FACE_FRAME = 4


@dataclass
class Item:
    """One file to make. `faces` are indexes into PERSONS (for a video: on frame VIDEO_FACE_FRAME)."""

    root: str
    rel: str
    faces: tuple[int, ...] = ()
    portrait: bool = False
    copy_of: str | None = None  # (root-less rel in the person root) the same bytes as that file
    candidates: tuple[tuple[int, float], ...] = ()  # (person, score) best first; written for files to sort
    raw: bytes | None = None  # a file that is not a picture (a sidecar, a junk file)
    # filled in while writing
    width: int = 0
    height: int = 0
    data: bytes = b""
    file_id: int = 0
    face_boxes: list[tuple[int, tuple[float, float, float, float]]] = field(default_factory=list)
    face_ids: list[tuple[int, int]] = field(default_factory=list)  # (person, faces.id)

    @property
    def kind(self) -> str:
        if self.raw is not None:
            return "other"
        return "video" if self.rel.lower().endswith(".mp4") else "image"


def _items() -> list[Item]:
    """The demo's files. Scores are made up, at or above [lookup] mid (0.6) like real candidates."""
    p = PERSON_ROOT
    items: list[Item] = []
    for i, (_name, folder, _colour) in enumerate(PERSONS):
        for n in range(1, 4 + (i == 0)):
            items.append(Item(p, f"{folder}\\IMG_{i + 1}{n:03d}.jpg", (i,), portrait=n == 2))
    yamada = PERSONS[0][1]
    items += [
        Item(p, f"{yamada}\\IMG_1001.xmp", raw=b"<x:xmpmeta xmlns:x='adobe:ns:meta/'/>\n"),
        Item(p, f"{yamada}\\2023\\IMG_1101.jpg", (0,)),
        Item(p, f"{yamada}\\2023\\IMG_1102.jpg", (0,), portrait=True),
        Item(p, f"{yamada}\\2023\\clip_0412.mp4", (0,)),
        Item(p, f"{PERSONS[3][1]}\\風景_0001.jpg"),  # a photo without a face
        Item(p, f"{GROUP}\\集合_0001.jpg", (0, 1, 2)),
        Item(p, f"{GROUP}\\集合_0002.jpg", (1, 2)),
        Item(p, f"{SORT}\\IMG_9001.jpg", (3,), candidates=((3, 0.84), (4, 0.63))),
        Item(p, f"{SORT}\\IMG_9002.jpg", (4,), candidates=((4, 0.79), (3, 0.61))),
        Item(p, f"{SORT}\\IMG_9003.jpg", (3,), candidates=((3, 0.71),)),
    ]
    three = ((0, 0.83), (1, 0.66), (2, 0.62))
    pre_three = [
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0101.jpg", (0,), candidates=three),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0102.jpg", (0,), portrait=True, candidates=((0, 0.77), (2, 0.64))),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0103.jpg", (1,), candidates=((1, 0.81), (0, 0.65), (2, 0.6))),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0104.jpg", (1,), candidates=((1, 0.74),)),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0105.jpg", (2,), candidates=((2, 0.86), (1, 0.62))),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0106.jpg", (2,), candidates=((2, 0.69), (0, 0.61))),
        Item(PRE_ROOT, f"{PRE_THREE}\\MOV_0107.mp4", (0,), candidates=((0, 0.72), (1, 0.6))),
        Item(PRE_ROOT, f"{PRE_THREE}\\Thumbs.db", raw=b"made-up junk file\n"),
    ]
    items += pre_three
    items += [
        # the same bytes as a photo in 山田花子's folder: a candidate by content, score 1
        Item(PRE_ROOT, "スマホ\\IMG_1001 のコピー.jpg", (0,), copy_of=f"{yamada}\\IMG_1001.jpg"),
        Item(PRE_ROOT, "スマホ\\IMG_5001.jpg", (3,), candidates=((3, 0.65),)),
        Item(PRE_ROOT, "スマホ\\IMG_5002.jpg"),  # no face: no candidates
        Item(GENRE_ROOT, "風景\\海_0001.jpg"),
    ]
    return items


def _seed(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=4).digest(), "little")


def _scene(key: str, width: int, height: int, faces: tuple[int, ...]) -> tuple[np.ndarray, list[tuple[int, tuple]]]:
    """A made-up picture (BGR): a gradient background of its own colour, and a face per person in `faces` drawn in
    that person's colour. Returns the picture and the faces' boxes (x1, y1, x2, y2) in its pixels."""
    seed = _seed(key)
    hsv = np.zeros((height, width, 3), np.uint8)
    hsv[..., 0] = seed % 180
    hsv[..., 1] = np.linspace(50, 160, width, dtype=np.uint8)[None, :]
    hsv[..., 2] = np.linspace(230, 110, height, dtype=np.uint8)[:, None]
    img = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    boxes: list[tuple[int, tuple]] = []
    n = len(faces)
    for k, person in enumerate(faces):
        colour = PERSONS[person][2]
        r = int(min(width / (2.6 * n + 0.4), height / 3.2) * (0.8 + 0.2 * ((seed >> (k + 3)) % 2)))
        cx = int(width * (k + 1) / (n + 1))
        cy = int(height * 0.42)
        # hair (the person's colour), the face, eyes and a mouth
        cv2.ellipse(img, (cx, cy - r // 5), (int(r * 1.15), int(r * 1.3)), 0, 0, 360, colour, -1, cv2.LINE_AA)
        cv2.ellipse(img, (cx, cy + r // 8), (int(r * 0.82), r), 0, 0, 360, (170, 200, 235), -1, cv2.LINE_AA)
        for dx in (-1, 1):
            cv2.circle(img, (cx + dx * int(r * 0.33), cy - r // 10), max(2, r // 9), (40, 40, 40), -1, cv2.LINE_AA)
        cv2.ellipse(img, (cx, cy + int(r * 0.45)), (r // 3, r // 7), 0, 0, 180, colour, max(2, r // 14), cv2.LINE_AA)
        boxes.append((person, (cx - r * 0.82, cy + r / 8 - r, cx + r * 0.82, cy + r / 8 + r)))
    return img, boxes


def _jpeg(img: np.ndarray) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
    if not ok:
        raise RuntimeError("JPEG encoding failed")
    return buf.tobytes()


def _resize(img: np.ndarray, width: int, height: int) -> np.ndarray:
    return cv2.resize(img, (max(1, width), max(1, height)), interpolation=cv2.INTER_AREA)


def _image_thumb(img: np.ndarray) -> bytes:
    """Long side 256 (the old pmm's image_thumb_jpeg)."""
    h, w = img.shape[:2]
    scale = min(1.0, THUMB_LONG_SIDE / max(h, w))
    return _jpeg(_resize(img, round(w * scale), round(h * scale)))


def _video_sheet(frames: list[np.ndarray]) -> bytes:
    """3x3 contact sheet, cells 160 wide (the old pmm's video_grid_jpeg)."""
    h0, w0 = frames[0].shape[:2]
    cell_h = max(1, round(CELL_WIDTH * h0 / w0))
    picks = np.round(np.linspace(0, len(frames) - 1, GRID_CELLS)).astype(int)
    cells = [_resize(frames[i], CELL_WIDTH, cell_h) for i in picks]
    rows = [np.concatenate(cells[r * GRID_COLS : (r + 1) * GRID_COLS], axis=1) for r in range(GRID_CELLS // GRID_COLS)]
    return _jpeg(np.concatenate(rows, axis=0))


def _write_video(path: Path, scenes: list[np.ndarray]) -> None:
    """A short real video (mp4v): VIDEO_FPS frames of each scene. OpenCV cannot open every non-ASCII path, so it is
    written to a temporary file first."""
    fd, tmp = tempfile.mkstemp(suffix=".mp4", prefix="pmm-demo-")
    os.close(fd)
    try:
        writer = cv2.VideoWriter(tmp, cv2.VideoWriter.fourcc(*"mp4v"), VIDEO_FPS, VIDEO_SIZE)
        if not writer.isOpened():
            raise RuntimeError("OpenCV could not write an mp4v video")
        for scene_img in scenes:
            for _ in range(VIDEO_FPS):
                writer.write(scene_img)
        writer.release()
        shutil.copyfile(tmp, path)
    finally:
        os.remove(tmp)


def _check_empty(to: Path) -> None:
    if any(to.iterdir()):
        raise WorkerError(
            ExitCode.BAD_ARGS,
            "config",
            "デモの行き先は空のフォルダにしてください（ほかのデータに書かないように止めました）",
            f"{to} is not empty",
        )


def _settings_toml(data_dir: Path, nas: Path) -> str:
    # json.dumps gives a valid TOML basic string (with \\ and \uXXXX escapes)
    lines = ["# made by `pmm-worker demo`: made-up data only", f"data_dir = {json.dumps(str(data_dir))}", ""]
    for name, kind in ROOTS:
        lines += [
            "[[roots]]",
            f"name = {json.dumps(name, ensure_ascii=False)}",
            f"path = {json.dumps(str(nas / name), ensure_ascii=False)}",
            f'kind = "{kind}"',
            "",
        ]
    return "\n".join(lines)


def _write_files(
    items: list[Item], nas: Path, data_dir: Path, emit: Emitter, cancel: CancelWatch
) -> dict[tuple[str, str], Any]:
    """Writes the media and keeps, per item, what the database rows need. Thumbnails need the file ids, so the
    pictures are kept until then: returns {(root, rel): picture or list of video scenes}."""
    pictures: dict[tuple[str, str], Any] = {}
    by_rel = {(it.root, it.rel): it for it in items}
    emit.phase("files", "デモのファイル", len(items))
    for done, it in enumerate(items, 1):
        cancel.check()
        path = nas / it.root / it.rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if it.raw is not None:
            path.write_bytes(it.raw)
        elif it.copy_of is not None:
            src = by_rel[(PERSON_ROOT, it.copy_of)]
            it.data, it.width, it.height, it.face_boxes = src.data, src.width, src.height, src.face_boxes
            path.write_bytes(it.data)
            pictures[(it.root, it.rel)] = pictures[(src.root, src.rel)]
        elif it.kind == "video":
            it.width, it.height = VIDEO_SIZE
            scenes = []
            for s in range(VIDEO_SECONDS):
                faces = it.faces if s == VIDEO_FACE_FRAME else ()
                img, boxes = _scene(f"{it.rel}#{s}", it.width, it.height, faces)
                scenes.append(img)
                if boxes:
                    it.face_boxes = boxes
            _write_video(path, scenes)
            pictures[(it.root, it.rel)] = scenes
        else:
            it.width, it.height = (600, 800) if it.portrait else (800, 600)
            img, it.face_boxes = _scene(it.rel, it.width, it.height, it.faces)
            it.data = _jpeg(img)
            path.write_bytes(it.data)
            pictures[(it.root, it.rel)] = img
        emit.progress("files", done, len(items), force=done == len(items))
    (data_dir / "thumbs").mkdir()
    return pictures


def _write_thumb(data_dir: Path, file_id: int, jpeg: bytes) -> None:
    path = data_dir / "thumbs" / str(file_id // 1000) / f"{file_id}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(jpeg)


def _analysis(
    conn: sqlite3.Connection, items: list[Item], pictures: dict[tuple[str, str], Any], data_dir: Path
) -> None:
    """What `analyze` would write (M2): sizes, fingerprints, frames, faces and thumbnails."""
    at = now_ts()
    for it in items:
        if it.kind == "other":
            continue
        if it.kind == "video":
            duration = float(VIDEO_SECONDS)
            conn.execute(
                "UPDATE files SET width=?, height=?, duration=?, codec='mpeg4', frame_interval_s=1.0,"
                " keyframe_interval_s=1.0, analysis_state='done', analyzed_at=? WHERE id=?",
                (it.width, it.height, duration, at, it.file_id),
            )
            frame_ids = [
                conn.execute(
                    "INSERT INTO frames (file_id, idx, pts) VALUES (?, ?, ?)", (it.file_id, s, float(s))
                ).lastrowid
                for s in range(VIDEO_SECONDS)
            ]
            face_frame = frame_ids[VIDEO_FACE_FRAME]
            _write_thumb(data_dir, it.file_id, _video_sheet(pictures[(it.root, it.rel)]))
        else:
            fp = image_fp_from_bytes(it.data)
            conn.execute(
                "UPDATE files SET width=?, height=?, fp=?, full_hash=?, analysis_state='done', analyzed_at=?"
                " WHERE id=?",
                (it.width, it.height, fp, fp, at, it.file_id),
            )
            face_frame = conn.execute("INSERT INTO frames (file_id, idx) VALUES (?, 0)", (it.file_id,)).lastrowid
            _write_thumb(data_dir, it.file_id, _image_thumb(pictures[(it.root, it.rel)]))
        for person, (x1, y1, x2, y2) in it.face_boxes:
            face_id = conn.execute(
                "INSERT INTO faces (file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll)"
                " VALUES (?, ?, ?, ?, ?, ?, 0.9, ?, 120.0, 0.0, 0.0, 0.0)",
                (it.file_id, face_frame, x1, y1, x2, y2, min(x2 - x1, y2 - y1)),
            ).lastrowid
            it.face_ids.append((person, face_id))


def _under(rel: str, folder: str) -> bool:
    return folder == "" or rel.startswith(folder + "\\")


def _persons_and_folders(conn: sqlite3.Connection, items: list[Item]) -> list[int]:
    """Persons, the person root's folder roles (as folder-stats would estimate them, M2) and their statistics.
    Returns the person ids in the order of PERSONS."""
    at = now_ts()
    person_ids: list[int] = []
    for name, folder, _colour in PERSONS:
        cover = next(
            fid for it in items if it.root == PERSON_ROOT and _under(it.rel, folder) for _p, fid in it.face_ids
        )
        person_ids.append(
            conn.execute(
                "INSERT INTO persons (name, cover_face_id, created_at) VALUES (?, ?, ?)", (name, cover, at)
            ).lastrowid
        )
    roles: dict[str, tuple[str, int | None, int]] = {c: ("category", None, 0) for c in CATEGORIES}
    roles |= {folder: ("person", person_ids[i], 0) for i, (_n, folder, _c) in enumerate(PERSONS)}
    roles |= {c: ("content", None, 0) for c in CONTENT}
    roles[GROUP] = ("group", None, 1)  # several people: group or sort is the owner's to say
    roles[SORT] = ("sort", None, 0)
    rows = conn.execute("SELECT id, rel_dir FROM folders WHERE root = ?", (PERSON_ROOT,)).fetchall()
    media = [it for it in items if it.root == PERSON_ROOT and it.kind != "other"]
    for folder_id, rel_dir in rows:
        role, person_id, needs_check = roles[rel_dir]
        tree = [it for it in media if _under(it.rel, rel_dir)]
        direct = [it for it in tree if it.rel.rpartition("\\")[0] == rel_dir]
        faced = [it for it in tree if it.face_ids]
        shares = Counter(p for it in faced for p in {p for p, _f in it.face_ids})
        top = shares.most_common(3)
        first_face = {}
        for it in faced:
            for p, f in it.face_ids:
                first_face.setdefault(p, f)
        conn.execute(
            "UPDATE folders SET role=?, role_source=?, needs_check=?, person_id=?, is_primary=?, n_direct=?,"
            " n_tree=?, n_faced_tree=?, top_share=?, second_share=?, n_clusters=?, top_face_ids=?, stats_at=?"
            " WHERE id=?",
            (
                role,
                "owner" if role == "sort" else "estimated",
                needs_check,
                person_id,
                int(role == "person"),
                len(direct),
                len(tree),
                len(faced),
                top[0][1] / len(faced) if faced else None,
                top[1][1] / len(faced) if len(top) > 1 else None,
                len(shares),
                json.dumps([first_face[p] for p, _n in top]),
                at,
                folder_id,
            ),
        )
    return person_ids


def _candidates(conn: sqlite3.Connection, items: list[Item], person_ids: list[int], run_id: int) -> int:
    """What `match-people --what pre` would write (M2): the top 3 persons of each file to sort."""
    refs = {
        p: next(f for it in items if it.root == PERSON_ROOT and _under(it.rel, folder) for _q, f in it.face_ids)
        for p, (_n, folder, _c) in enumerate(PERSONS)
    }
    n = 0
    for it in items:
        q_face = it.face_ids[0][1] if it.face_ids else None
        if it.copy_of is not None:
            ranked = [(0, 1.0, "same_content")]  # the content is in 山田花子's folder already
        else:
            ranked = [(p, score, "face") for p, score in it.candidates]
        for rank, (p, score, via) in enumerate(ranked, 1):
            conn.execute(
                "INSERT INTO match_candidates (file_id, rank, person_id, score, via, q_face_id, ref_face_id, run_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (it.file_id, rank, person_ids[p], score, via, q_face, refs[p], run_id),
            )
            n += 1
    return n


def make(to: Path, emit: Emitter, cancel: CancelWatch, args_json: dict[str, Any]) -> dict[str, Any]:
    _check_empty(to)
    to = to.resolve()
    data_dir, nas = to / "data", to / "nas"
    data_dir.mkdir()
    for name, _kind in ROOTS:
        (nas / name).mkdir(parents=True)
    settings_text = _settings_toml(data_dir, nas)
    (data_dir / "pmm.toml").write_text(settings_text, encoding="utf-8")
    settings = config.load(tomllib.loads(settings_text))
    conn = db.create_db(data_dir / db.DB_NAME)
    try:
        run_id = db.start_run(conn, "demo", args_json)
        try:
            summary = _make(conn, settings, data_dir, nas, emit, cancel, run_id)
        except BaseException as e:
            status = "cancelled" if isinstance(e, Cancelled) else "failed"
            db.finish_run(conn, run_id, status, None)
            raise
        db.finish_run(conn, run_id, "done", summary)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return summary
    finally:
        conn.close()


def _make(
    conn: sqlite3.Connection,
    settings: config.Settings,
    data_dir: Path,
    nas: Path,
    emit: Emitter,
    cancel: CancelWatch,
    run_id: int,
) -> dict[str, Any]:
    items = _items()
    pictures = _write_files(items, nas, data_dir, emit, cancel)
    report = scan.scan_roots(conn, settings, emit, cancel)
    ids = {(r, p): i for i, r, p in conn.execute("SELECT id, root, rel_path FROM files")}
    for it in items:
        it.file_id = ids[(it.root, it.rel)]
    emit.phase("db", "解析と候補（作り物）", None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        _analysis(conn, items, pictures, data_dir)
        person_ids = _persons_and_folders(conn, items)
        n_candidates = _candidates(conn, items, person_ids, run_id)
        conn.execute("UPDATE worker_runs SET data_version = 0 WHERE id = ?", (run_id,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    (folders,) = conn.execute("SELECT COUNT(*) FROM folders").fetchone()
    return {
        "run_id": run_id,
        "data_dir": str(data_dir),
        "roots": {name: str(nas / name) for name, _kind in ROOTS},
        "files": report.new,
        "folders": folders,
        "persons": len(person_ids),
        "candidates": n_candidates,
    }
