"""`demo --to <empty folder>` (M1 plan 1.17): a made-up data_dir and made-up roots, for the new app's screens.

Everything is drawn here: no real settings, database or media is read. To make sure a real data_dir can never be
written to, the destination must be an existing, empty folder. It gets:

    <to>\\data\\    the data_dir: pmm.sqlite, pmm.toml (roots point at <to>\\nas), thumbs\\
    <to>\\nas\\     the stand-in for the share: a person root (categories two levels deep), a Pre root and a genre root

The files are written first and then scanned with the worker's own scan, so `files` and `folders` are exactly what a
scan makes (scanning the demo again changes nothing). On top of that it writes what analysis would (the pictures have
no real faces, so `analyze` is not run): sizes, frames, thumbnails, and faces with made-up KPRPE vectors, each
person's near its own direction. Each made-up person also has a face colour of its own, so a crop shows whose face it
is. It also writes what `framegrab` would find (it needs DINOv3): two images cut out of a video in the genre root, one
larger than the frame (M4 4.8). Then the real code makes the rest, as the app's "do everything" would (M2 plan 3): `folder-stats` estimates the
roles (two rows are the owner's: OWNER_ROLES), the persons are made for the person folders (the app's person sync,
done here in Python), and `match-people` makes the candidates of the files to sort (`match_candidates`), the pairs
that may be one person (`person_pairs`) and the files that do not look like their person (`member_outliers`): M3 3.12.

The database says it is a demo's (META_KEY), so `serve` finds the drawn faces without the models (demo_faces; M4 4.12).
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from pmm_worker import config, db, folder_stats, match_people, scan
from pmm_worker.analysis.store import FeatureStore
from pmm_worker.cancel import CancelWatch
from pmm_worker.dims import KPRPE_DIM as FACE_DIM
from pmm_worker.errors import Cancelled, ExitCode, WorkerError
from pmm_worker.framegrab import run as framegrab_run
from pmm_worker.fs.fingerprint import image_fp_from_bytes
from pmm_worker.protocol import Emitter, now_ts

META_KEY = "demo"  # in `meta`: only here is it written

FACE_KIND = "face_kprpe"  # the vectors a new database is for (meta.face_model)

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
    # for the merge candidates: one person in two folders under two names, and one who looks a little like 高橋りな
    ("小林まい", "アイドル\\ソロ\\小林まい", (150, 200, 30)),
    ("小林舞", "俳優\\小林舞", (150, 200, 30)),
    ("高橋りお", "俳優\\高橋りお", (90, 110, 150)),
)
SAME = (5, 6)  # the same person
ALIKE = (4, 7, 0.45)  # two persons this alike: over [people] review_threshold (0.35), under propose_threshold (0.5)
N_SORTED = 5  # the first persons: those the files to sort are of
STRANGER = len(PERSONS)  # a face of nobody in the person root
STRANGER_COLOUR = (120, 120, 120)
CATEGORIES = ("", "アイドル", "アイドル\\グループA", "アイドル\\ソロ", "俳優")
CONTENT = ("アイドル\\グループA\\山田花子\\2023",)
# the owner's rows: ソロ holds one person only (an estimate would take it for that person's folder), and the sort
# folder is one the owner has checked, so its files get candidates
SOLO = "アイドル\\ソロ"
# a folder of several people and one of scattered faces: the estimate takes every folder in a person root that is not
# a category for a person named by it (as the old pmm did), so the owner has set these two (#26)
GROUP = "集合写真"
MIXED = "撮影会 2024"
SORT = "振り分け待ち"
OWNER_ROLES = ((SOLO, "category"), (SORT, "sort"), (GROUP, "group"), (MIXED, "sort"))
# the Pre folder whose files have three persons as candidates (M1 plan 5, step 3)
PRE_THREE = "2024-05 撮影"
# the video the frame grabs are cut out of, in the genre root (no file to sort, so no candidates change)
GRAB_VIDEO = "風景\\海_0002.mp4"

THUMB_LONG_SIDE = 256  # the old pmm's analysis/thumbs.py
CELL_WIDTH = 160
GRID_COLS = 3
GRID_CELLS = 9
JPEG_QUALITY = 90
VIDEO_FPS = 10
VIDEO_SECONDS = 9  # one scene a second; the frames table has one frame per scene (frame_interval_s 1)
VIDEO_SIZE = (640, 360)
VIDEO_FACE_FRAME = 4
VECTOR_SEED = 2024  # the made-up persons' face directions
VECTOR_NOISE = 0.25  # length of the noise on each face (two faces of one person about 0.9 alike)


@dataclass
class Item:
    """One file to make. `faces` are indexes into PERSONS (for a video: on frame VIDEO_FACE_FRAME)."""

    root: str
    rel: str
    faces: tuple[int, ...] = ()
    portrait: bool = False
    copy_of: str | None = None  # (root-less rel in the person root) the same bytes as that file
    # how much the first face looks like each person, as (person, weight): roughly the likeness match-people finds.
    # Empty: the face is its person's (about 0.9 alike to the person's other faces)
    looks: tuple[tuple[int, float], ...] = ()
    raw: bytes | None = None  # a file that is not a picture (a sidecar, a junk file)
    # (rel of a video in the same root, written before it; second): the image is that scene of the video, `grown`
    # times its size (above 1: larger than the frame, so probably not a frame grab)
    frame_of: tuple[str, int] | None = None
    grown: float = 1.0
    # filled in while writing
    width: int = 0
    height: int = 0
    data: bytes = b""
    file_id: int = 0
    face_boxes: list[tuple[int, tuple[float, float, float, float]]] = field(default_factory=list)
    face_ids: list[tuple[int, int]] = field(default_factory=list)  # (person, faces.id)
    face_vecs: list[np.ndarray] = field(default_factory=list)  # one per face box

    @property
    def kind(self) -> str:
        if self.raw is not None:
            return "other"
        return "video" if self.rel.lower().endswith(".mp4") else "image"


def _items() -> list[Item]:
    """The demo's files. The `looks` of the files to sort give second persons at about [lookup] mid (0.6)."""
    p = PERSON_ROOT
    items: list[Item] = []
    for i, (_name, folder, _colour) in enumerate(PERSONS):
        # 佐藤美咲 has one more, so 山田花子 does not hold most of グループA's faces (that would be checked)
        for n in range(1, 4 + (i in (0, 1))):
            items.append(Item(p, f"{folder}\\IMG_{i + 1}{n:03d}.jpg", (i,), portrait=n == 2))
    yamada = PERSONS[0][1]
    items += [
        Item(p, f"{yamada}\\IMG_1001.xmp", raw=b"<x:xmpmeta xmlns:x='adobe:ns:meta/'/>\n"),
        Item(p, f"{yamada}\\2023\\IMG_1101.jpg", (0,)),
        Item(p, f"{yamada}\\2023\\IMG_1102.jpg", (0,), portrait=True),
        Item(p, f"{yamada}\\2023\\clip_0412.mp4", (0,)),
        Item(p, f"{PERSONS[3][1]}\\風景_0001.jpg"),  # a photo without a face
        # two of three people in each photo, and a fourth photo of two others: no one holds most of it
        Item(p, f"{GROUP}\\集合_0001.jpg", (0, 1)),
        Item(p, f"{GROUP}\\集合_0002.jpg", (1, 2)),
        Item(p, f"{GROUP}\\集合_0003.jpg", (2, 0)),
        Item(p, f"{GROUP}\\集合_0004.jpg", (3, 4)),
    ]
    items += [
        # the outliers: 高橋りお in 佐藤美咲's folder, nobody known in 山田花子's, and 鈴木あや made up like 高橋りお.
        # 高橋りお is in no file to sort, so the candidates of those stay as their `looks` say
        Item(p, f"{PERSONS[1][1]}\\IMG_2901.jpg", (7,)),
        Item(p, f"{yamada}\\2023\\IMG_1901.jpg", (STRANGER,), looks=((0, 0.1),)),
        Item(p, f"{PERSONS[3][1]}\\IMG_4901.jpg", (3,), looks=((7, 0.75), (3, 0.2))),
    ]
    items += [Item(p, f"{MIXED}\\DSC_{k + 1:04d}.jpg", (k,)) for k in range(N_SORTED)]
    items += [
        Item(p, f"{SORT}\\IMG_9001.jpg", (3,), looks=((3, 0.8), (4, 0.66))),
        Item(p, f"{SORT}\\IMG_9002.jpg", (4,), looks=((4, 0.78), (3, 0.66))),
        Item(p, f"{SORT}\\IMG_9003.jpg", (3,), looks=((3, 0.85),)),
    ]
    pre_three = [
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0101.jpg", (0,), looks=((0, 0.78), (1, 0.69))),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0102.jpg", (0,), portrait=True, looks=((0, 0.76), (2, 0.66))),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0103.jpg", (1,), looks=((1, 0.8), (0, 0.66))),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0104.jpg", (1,), looks=((1, 0.9),)),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0105.jpg", (2,), looks=((2, 0.86),)),
        Item(PRE_ROOT, f"{PRE_THREE}\\DSC_0106.jpg", (2,), looks=((2, 0.72), (0, 0.66))),
        Item(PRE_ROOT, f"{PRE_THREE}\\MOV_0107.mp4", (0,), looks=((0, 0.9),)),
        Item(PRE_ROOT, f"{PRE_THREE}\\Thumbs.db", raw=b"made-up junk file\n"),
    ]
    items += pre_three
    items += [
        # the same bytes as a photo in 山田花子's folder: a candidate by content, score 1
        Item(PRE_ROOT, "スマホ\\IMG_1001 のコピー.jpg", (0,), copy_of=f"{yamada}\\IMG_1001.jpg"),
        Item(PRE_ROOT, "スマホ\\IMG_5001.jpg", (3,), looks=((3, 0.66),)),
        Item(PRE_ROOT, "スマホ\\IMG_5002.jpg"),  # no face: no candidates
        Item(GENRE_ROOT, "風景\\海_0001.jpg"),
    ]
    items += [
        # the frame grabs (M4 plan 4.8): one cut out of a video as it is, and one larger than the frame
        Item(GENRE_ROOT, GRAB_VIDEO),
        Item(GENRE_ROOT, "風景\\海_0002 のコマ.jpg", frame_of=(GRAB_VIDEO, 3)),
        Item(GENRE_ROOT, "風景\\海_0003.jpg", frame_of=(GRAB_VIDEO, 6), grown=2.0),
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
        colour = STRANGER_COLOUR if person == STRANGER else PERSONS[person][2]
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
    # as the frames written say: a video's face is on one scene of a second
    lines += ["[analysis]", "frame_interval_s = 1.0", ""]
    for name, kind in ROOTS:
        lines += [
            "[[roots]]",
            f"name = {json.dumps(name, ensure_ascii=False)}",
            f"path = {json.dumps(str(nas / name), ensure_ascii=False)}",
            f'kind = "{kind}"',
            "",
        ]
    return "\n".join(lines)


class _Vectors:
    """The made-up face vectors: each person a random direction (random directions in 512 dimensions are nearly
    orthogonal), each face its person's direction with noise. Seeded, so every demo is the same."""

    def __init__(self) -> None:
        self.rng = np.random.default_rng(VECTOR_SEED)
        dirs = self.rng.standard_normal((len(PERSONS), FACE_DIM))
        self.dirs = dirs / np.linalg.norm(dirs, axis=1, keepdims=True)
        self.dirs[SAME[1]] = self.dirs[SAME[0]]
        a, b, like = ALIKE
        self.dirs[b] = self._unit(like * self.dirs[a] + np.sqrt(1 - like**2) * self.dirs[b])

    def _unit(self, v: np.ndarray) -> np.ndarray:
        return v / np.linalg.norm(v)

    def face(self, person: int, looks: tuple[tuple[int, float], ...] = ()) -> np.ndarray:
        if looks:
            # each person's share, the rest a stranger's; the noise lowers every likeness a little, so scale up
            scale = 1 + VECTOR_NOISE**2
            base = sum(w * scale * self.dirs[p] for p, w in looks)
            rest = max(0.0, 1.0 - sum((w * scale) ** 2 for _p, w in looks))
            base = base + np.sqrt(rest) * self._unit(self.rng.standard_normal(FACE_DIM))
        else:
            base = self.dirs[person]
        noise = self._unit(self.rng.standard_normal(FACE_DIM)) * VECTOR_NOISE
        return self._unit(base + noise).astype(np.float32)


def _write_files(
    items: list[Item], nas: Path, data_dir: Path, emit: Emitter, cancel: CancelWatch
) -> dict[tuple[str, str], Any]:
    """Writes the media and keeps, per item, what the database rows need. Thumbnails need the file ids, so the
    pictures are kept until then: returns {(root, rel): picture or list of video scenes}."""
    pictures: dict[tuple[str, str], Any] = {}
    by_rel = {(it.root, it.rel): it for it in items}
    vectors = _Vectors()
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
            it.face_vecs = src.face_vecs  # the same bytes analyse to the same faces
            path.write_bytes(it.data)
            pictures[(it.root, it.rel)] = pictures[(src.root, src.rel)]
            emit.progress("files", done, len(items), force=done == len(items))
            continue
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
        elif it.frame_of is not None:
            video, second = it.frame_of
            scene_img = pictures[(it.root, video)][second]
            it.width, it.height = round(VIDEO_SIZE[0] * it.grown), round(VIDEO_SIZE[1] * it.grown)
            img = _resize(scene_img, it.width, it.height) if it.grown != 1.0 else scene_img
            it.data = _jpeg(img)
            path.write_bytes(it.data)
            pictures[(it.root, it.rel)] = img
        else:
            it.width, it.height = (600, 800) if it.portrait else (800, 600)
            img, it.face_boxes = _scene(it.rel, it.width, it.height, it.faces)
            it.data = _jpeg(img)
            path.write_bytes(it.data)
            pictures[(it.root, it.rel)] = img
        it.face_vecs = [vectors.face(p, it.looks if k == 0 else ()) for k, (p, _box) in enumerate(it.face_boxes)]
        emit.progress("files", done, len(items), force=done == len(items))
    (data_dir / "thumbs").mkdir()
    return pictures


def _write_thumb(data_dir: Path, file_id: int, jpeg: bytes) -> None:
    path = data_dir / "thumbs" / str(file_id // 1000) / f"{file_id}.jpg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(jpeg)


def _analysis(
    conn: sqlite3.Connection,
    items: list[Item],
    pictures: dict[tuple[str, str], Any],
    data_dir: Path,
    store: FeatureStore,
) -> None:
    """What `analyze` would write: sizes, fingerprints, frames, faces with their feature vectors, and thumbnails
    (the caller commits the store's rows in its transaction)."""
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
        if not it.face_boxes:
            continue
        locs = store.append(np.stack(it.face_vecs))
        for (person, (x1, y1, x2, y2)), (shard, row) in zip(it.face_boxes, locs, strict=True):
            face_id = conn.execute(
                "INSERT INTO faces (file_id, frame_id, x1, y1, x2, y2, det_score, face_px, blur, yaw, pitch, roll)"
                " VALUES (?, ?, ?, ?, ?, ?, 0.9, ?, 120.0, 0.0, 0.0, 0.0)",
                (it.file_id, face_frame, x1, y1, x2, y2, min(x2 - x1, y2 - y1)),
            ).lastrowid
            conn.execute(
                "INSERT INTO face_vecs (face_id, kind, shard, row) VALUES (?, ?, ?, ?)",
                (face_id, FACE_KIND, shard, row),
            )
            it.face_ids.append((person, face_id))


def _frame_grabs(
    conn: sqlite3.Connection, items: list[Item], pictures: dict[tuple[str, str], Any], data_dir: Path
) -> int:
    """What `framegrab` would find of the images cut out of a video (`Item.frame_of`; it needs DINOv3, so it is not
    run): a match with the matched frame's thumbnail, stored as the real run stores it. Returns how many."""
    ids = {(it.root, it.rel): it.file_id for it in items}
    n = 0
    for it in items:
        if it.frame_of is None:
            continue
        video, second = it.frame_of
        res = {
            "image_id": it.file_id,
            "video_id": ids[(it.root, video)],
            "pts": float(second),
            "coarse_sim": 0.93,
            "ncc": 0.98 if it.grown == 1.0 else 0.91,
            "inliers": 85 if it.grown == 1.0 else 30,
            "scale": it.grown,
            "not_grab": it.grown > 1.0,
            "thumb": _image_thumb(pictures[(it.root, video)][second]),
        }
        framegrab_run.store_match(conn, data_dir, res, image_fp_from_bytes(it.data))
        n += 1
    return n


def _owner_roles(conn: sqlite3.Connection) -> None:
    """The rows the owner decided (OWNER_ROLES), as if decided on the folder-roles screen."""
    for rel, role in OWNER_ROLES:
        conn.execute(
            "UPDATE folders SET role=?, role_source='owner', needs_check=0 WHERE root=? AND rel_dir=?",
            (role, PERSON_ROOT, rel),
        )


def _sync_persons(conn: sqlite3.Connection) -> int:
    """What the app does after folder-stats (pmm-domain::persons::sync_persons, design doc 2.4), for the demo only:
    a person for each person folder without one, named after the folder and with the folder as its primary one. The
    demo also gives each person a cover face, the first of its folder's top faces. Returns how many it made."""
    at = now_ts()
    rows = conn.execute(
        "SELECT id, rel_dir, top_face_ids FROM folders"
        " WHERE role = 'person' AND person_id IS NULL AND present = 1 ORDER BY root, rel_dir"
    ).fetchall()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for folder_id, rel_dir, top_faces in rows:
            faces = json.loads(top_faces or "[]")
            person_id = conn.execute(
                "INSERT INTO persons (name, cover_face_id, created_at) VALUES (?, ?, ?)",
                (rel_dir.rpartition("\\")[2] or PERSON_ROOT, faces[0] if faces else None, at),
            ).lastrowid
            conn.execute("UPDATE folders SET person_id=?, is_primary=1 WHERE id=?", (person_id, folder_id))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return len(rows)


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
    emit.phase("db", "解析（作り物）", None)
    with FeatureStore(conn, data_dir / "features" / FACE_KIND, FACE_KIND, FACE_DIM) as store:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _analysis(conn, items, pictures, data_dir, store)
            store.commit()
            conn.execute("INSERT INTO meta (key, value) VALUES (?, '1')", (META_KEY,))
            _owner_roles(conn)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    n_grabs = _frame_grabs(conn, items, pictures, data_dir)
    # from here on the real code, as the app's "do everything" runs it (design doc 5.4)
    folder_stats.folder_stats(conn, settings, data_dir, emit, cancel)
    n_persons = _sync_persons(conn)
    what = set(match_people.WHAT)
    match_run = db.start_run(conn, "match-people", {"what": ",".join(match_people.WHAT), "by": "demo"})
    try:
        matched = match_people.match_people(
            conn, settings, data_dir, emit, cancel, match_run, what, use_gpu=False
        ).summary()
    except BaseException as e:
        db.finish_run(conn, match_run, "cancelled" if isinstance(e, Cancelled) else "failed", None)
        raise
    db.finish_run(conn, match_run, "done", matched)
    (folders,) = conn.execute("SELECT COUNT(*) FROM folders").fetchone()
    (candidates,) = conn.execute("SELECT COUNT(*) FROM match_candidates").fetchone()
    (pairs,) = conn.execute("SELECT COUNT(*) FROM person_pairs").fetchone()
    (outliers,) = conn.execute("SELECT COUNT(*) FROM member_outliers").fetchone()
    return {
        "run_id": run_id,
        "data_dir": str(data_dir),
        "roots": {name: str(nas / name) for name, _kind in ROOTS},
        "files": report.new,
        "folders": folders,
        "persons": n_persons,
        "candidates": candidates,
        "pairs": pairs,
        "outliers": outliers,
        "frame_grabs": n_grabs,
    }
