"""Spec 2026-11-23-lookup-move 5.1: face crops cut from the local thumbnails, shared by the review app and the lookup
window. Never reads the media."""
from __future__ import annotations

import sqlite3

import cv2
import numpy as np
import pytest

from pmm.analysis.thumbs import write_thumb
from pmm.people.face_crop import face_jpeg
from tests.people_fixtures import PeopleEnv


@pytest.fixture
def env(tmp_path):
    e = PeopleEnv(tmp_path)
    yield e
    e.face_store.close()


def one_face(env) -> tuple[int, int]:
    fid = env.add_media("person", "x\\a.jpg", faces=[env.vec(1)])
    (env.root("person") / "x").mkdir(exist_ok=True)
    face = env.conn.execute("SELECT id FROM faces WHERE file_id=?", (fid,)).fetchone()[0]
    return fid, face


def plain(env) -> sqlite3.Connection:
    """The lookup window's kind of connection: no row factory."""
    return sqlite3.connect(env.settings.data_dir / "pmm.sqlite")


def test_crop_is_a_jpeg_of_the_size(env):
    fid, face = one_face(env)
    env.conn.execute("UPDATE files SET width=1000, height=750 WHERE id=?", (fid,))
    env.conn.commit()
    img = np.full((150, 200, 3), 40, np.uint8)
    img[1:23, 1:23] = 250  # the face box (10..110 at 1000 px wide) lands at about 2..22 in a 200 px thumbnail
    write_thumb(env.settings.data_dir, fid, cv2.imencode(".jpg", img)[1].tobytes())
    conn = plain(env)
    try:
        data = face_jpeg(conn, env.settings.data_dir, face, size=64)
    finally:
        conn.close()
    crop = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert crop.shape[:2] == (64, 64) and crop[32, 32].mean() > 200


def test_missing_thumb_is_grey(env):
    _, face = one_face(env)
    crop = cv2.imdecode(np.frombuffer(face_jpeg(env.conn, env.settings.data_dir, face, size=56), np.uint8),
                        cv2.IMREAD_COLOR)
    assert crop.shape[:2] == (56, 56) and abs(int(crop[28, 28].mean()) - 70) < 5


def test_unknown_face_is_none(env):
    assert face_jpeg(env.conn, env.settings.data_dir, 999999) is None


# ---- the owner's decision (2026-11-23): the lookup window cuts its faces from the original files, sharper


def from_original(env, face, size=56):
    from pmm.people.face_crop import crop_original, face_source

    src = face_source(env.conn, env.settings, face)
    return None if src is None else crop_original(src, size)


def decoded(data):
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def bright_box_image(w: int, h: int) -> np.ndarray:
    img = np.full((h, w, 3), 30, np.uint8)
    img[10:110, 10:110] = 240  # the face box of PeopleEnv.add_face (10..110)
    return img


def test_original_crop_needs_no_thumbnail(env):
    fid, face = one_face(env)
    env.conn.execute("UPDATE files SET width=1000, height=750 WHERE id=?", (fid,))
    env.conn.commit()
    cv2.imwrite(str(env.root("person") / "x" / "a.jpg"), bright_box_image(1000, 750))
    crop = decoded(from_original(env, face))
    assert crop.shape[:2] == (56, 56) and crop[28, 28].mean() > 200


def test_original_crop_follows_the_exif_orientation(env):
    from PIL import Image

    fid, face = one_face(env)
    env.conn.execute("UPDATE files SET width=750, height=1000 WHERE id=?", (fid,))  # as the analysis saw it, upright
    env.conn.commit()
    upright = Image.fromarray(bright_box_image(750, 1000))
    exif = Image.Exif()
    exif[0x0112] = 6  # stored turned: shown after a quarter turn clockwise
    upright.transpose(Image.Transpose.ROTATE_90).save(env.root("person") / "x" / "a.jpg", exif=exif)
    crop = decoded(from_original(env, face))
    assert crop[28, 28].mean() > 200


def test_missing_original_gives_none(env):
    _, face = one_face(env)
    assert from_original(env, face) is None  # the window then keeps the thumbnail crop


def test_video_face_from_its_frame(env):
    from tests.fixtures.make_media import make_video

    fid, face = one_face(env)
    path = env.root("person") / "x" / "v.mp4"
    make_video(path, 3, size=(320, 240), gop=30)
    env.conn.execute("UPDATE files SET kind='video', rel_path='x\\v.mp4', width=320, height=240 WHERE id=?", (fid,))
    env.conn.execute("UPDATE frames SET pts=1.0 WHERE id=(SELECT frame_id FROM faces WHERE id=?)", (face,))
    env.conn.commit()
    crop = decoded(from_original(env, face))
    assert crop.shape[:2] == (56, 56) and crop.std() > 5  # a real picture, not the grey square
    env.conn.execute("UPDATE frames SET pts=1.5 WHERE id=(SELECT frame_id FROM faces WHERE id=?)", (face,))
    env.conn.commit()
    assert from_original(env, face) is None  # no keyframe at that time: not a guess


def test_shown_face_stands_in_for_a_video_face_outside_the_sheet(env):  # 2026-11-29: the by-person page was grey
    from pmm.people.face_crop import shown_face

    fid = env.add_media("person", "x\v.mp4", kind="video", faces=[])
    for i in range(20):  # the sheet holds frames 0, 2, 5, 7, 10, 12, 14, 17, 19
        env.conn.execute("INSERT INTO frames(file_id, idx, pts) VALUES (?,?,?)", (fid, i, float(i)))
    env.conn.commit()
    off = env.add_face(fid, env.vec(1), idx=1)
    other = env.add_face(fid, env.vec(2), idx=2)
    assert shown_face(env.conn, env.face_store, off) is None  # only someone else on the sheet: no stand-in
    same = env.add_face(fid, env.vec(1), idx=5)
    assert shown_face(env.conn, env.face_store, off) == same
    assert shown_face(env.conn, env.face_store, other) == other  # on the sheet already
    _, image_face = one_face(env)
    assert shown_face(env.conn, env.face_store, image_face) == image_face
    assert shown_face(env.conn, None, off) is None  # no store: nothing to compare with
