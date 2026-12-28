"""The fine step of the frame-grab search (pmm_worker/framegrab/fine.py), carried over from the old pmm's
tests/test_framegrab_fine.py: made-up videos and frames cut from them, never real media."""

import io
from pathlib import Path

import cv2
import numpy as np
import pytest
from make_media import make_video
from PIL import Image
from pmm_worker.config import Framegrab
from pmm_worker.framegrab import fine
from pmm_worker.framegrab.fine import Candidate, FineResult, Picture, check_image, match_candidate
from pmm_worker.media.frames import decode_window

FPS = 30
# stated here rather than taken from the defaults, so a change of the defaults does not change these tests
CFG = Framegrab(
    coarse_top_k=5,
    coarse_min_sim=0.5,
    fine_min_inliers=30,
    fine_min_ncc=0.9,
    not_grab_scale=1.25,
    gpu_search=False,
)


@pytest.fixture(scope="module")
def vid(tmp_path_factory) -> str:
    return str(
        make_video(tmp_path_factory.mktemp("fgvid") / "a.mp4", 20, fps=FPS, size=(640, 360), pattern="mandelbrot")
    )


@pytest.fixture(scope="module")
def other_vid(tmp_path_factory) -> str:
    return str(
        make_video(tmp_path_factory.mktemp("fgvid2") / "b.mp4", 20, fps=FPS, size=(640, 360), pattern="testsrc2")
    )


@pytest.fixture(scope="module")
def frame(vid) -> np.ndarray:
    pts, rgb = min(decode_window(vid, 7.0, 7.6), key=lambda x: abs(x[0] - 7.3))
    assert abs(pts - 7.3) < 1 / FPS
    return rgb


def jpeg_roundtrip(rgb: np.ndarray, q: int = 40) -> np.ndarray:
    buf = io.BytesIO()
    Image.fromarray(rgb).save(buf, "JPEG", quality=q)
    return np.asarray(Image.open(io.BytesIO(buf.getvalue())).convert("RGB"))


def make_grab(frame: np.ndarray) -> np.ndarray:
    """The frame shrunk, cut at the sides, letterboxed and saved as a poor JPEG: a typical frame grab."""
    h, w = frame.shape[:2]
    small = cv2.resize(frame, (round(w * 0.6), round(h * 0.6)), interpolation=cv2.INTER_AREA)
    sw = small.shape[1]
    cut = round(sw * 0.05)
    cropped = small[:, cut : sw - cut]
    bar = np.zeros((40, cropped.shape[1], 3), np.uint8)
    return jpeg_roundtrip(np.concatenate([bar, cropped, bar], axis=0), 40)


# ---------------------------------------------------------------- match_candidate


def test_match_resized_cropped_letterboxed_jpeg(vid, frame):
    r = match_candidate(Picture(make_grab(frame)), vid, 7.0, 3.0, CFG)
    assert isinstance(r, FineResult)
    assert abs(r.pts - 7.3) <= 1 / FPS
    assert not r.not_grab and r.scale < 1.0
    assert r.ncc >= 0.9 and r.inliers >= 30
    assert r.frame_rgb.shape == frame.shape


def test_upscaled_image_flagged_not_grab(vid, frame):
    h, w = frame.shape[:2]
    big = cv2.resize(frame, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)
    r = match_candidate(Picture(big), vid, 7.3, 3.0, CFG)
    assert r is not None and r.not_grab and r.scale > 1.25


def test_scale_is_relative_to_original_resolution(vid, frame):
    """A 4x image is downscaled to <=1280 for matching; the scale must still be judged in original pixels."""
    h, w = frame.shape[:2]
    huge = cv2.resize(frame, (w * 4, h * 4), interpolation=cv2.INTER_CUBIC)  # 2560x1440 -> matched at 1280x720 (2x)
    r = match_candidate(Picture(huge), vid, 7.3, 3.0, CFG)
    assert r is not None and r.not_grab
    assert 3.0 < r.scale < 5.0  # ~4.0, not the ~2.0 seen after the matching downscale


def test_scale_with_prescaled_image(vid, frame):
    h, w = frame.shape[:2]
    huge = cv2.resize(frame, (w * 4, h * 4), interpolation=cv2.INTER_CUBIC)
    small = cv2.resize(huge, (w * 2, h * 2), interpolation=cv2.INTER_AREA)
    r = match_candidate(Picture(small, image_scale=2.0), vid, 7.3, 3.0, CFG)
    assert r is not None and r.not_grab and 3.0 < r.scale < 5.0


def test_different_video_no_match(other_vid, frame):
    assert match_candidate(Picture(make_grab(frame)), other_vid, 7.3, 3.0, CFG) is None


def test_degenerate_inputs_give_no_match(vid):
    flat = np.full((200, 300, 3), 128, np.uint8)
    assert match_candidate(Picture(flat), vid, 7.3, 1.0, CFG) is None


def test_the_thresholds_come_from_the_settings(vid, frame):
    strict = Framegrab(
        coarse_top_k=5,
        coarse_min_sim=0.5,
        fine_min_inliers=30,
        fine_min_ncc=0.9999,
        not_grab_scale=1.25,
        gpu_search=False,
    )
    assert match_candidate(Picture(make_grab(frame)), vid, 7.3, 3.0, strict) is None
    loose = Framegrab(
        coarse_top_k=5, coarse_min_sim=0.5, fine_min_inliers=30, fine_min_ncc=0.9, not_grab_scale=0.1, gpu_search=False
    )
    r = match_candidate(Picture(make_grab(frame)), vid, 7.3, 3.0, loose)
    assert r is not None and r.not_grab


def test_window_only_decodes_near_pts(vid, frame, monkeypatch):
    seen: list[float] = []
    real = fine.decode_window

    def spy(path, start, end):
        for pts, rgb in real(path, start, end):
            seen.append(pts)
            yield pts, rgb

    monkeypatch.setattr(fine, "decode_window", spy)
    assert match_candidate(Picture(make_grab(frame)), vid, 7.3, 2.0, CFG) is not None
    assert seen and all(5.3 - 1e-6 <= p <= 9.3 + 1e-6 for p in seen)


def test_the_images_own_features_are_made_once_for_all_its_videos(tmp_path, vid, other_vid, frame, monkeypatch):
    path = tmp_path / "grab.jpg"
    Image.fromarray(make_grab(frame)).save(path, quality=95)
    seen = []
    real = fine._features
    monkeypatch.setattr(fine, "_features", lambda g: (seen.append(g.shape), real(g))[1])
    cands = [Candidate(i, v, 7.3, 1.0, 0.9) for i, v in enumerate((other_vid, vid, other_vid))]
    got = check_image((1, str(path), cands, CFG))
    assert (got["status"], got["video_id"]) == ("match", 1)
    # the grab is narrower than a frame of either video: its shape is its own
    whole = Picture(np.asarray(Image.open(path).convert("RGB"))).gray.shape
    assert whole != frame.shape[:2] and seen.count(whole) == 2  # at full size, and (it is small) the same to refine


def test_refinement_runs_at_reduced_size(vid, frame, monkeypatch):
    sizes = []
    real = fine._features
    monkeypatch.setattr(fine, "_features", lambda g: (sizes.append(max(g.shape[:2])), real(g))[1])
    r = match_candidate(Picture(make_grab(frame)), vid, 7.3, 3.0, CFG)
    assert r is not None and abs(r.pts - 7.3) <= 1 / FPS
    # image + 3 top frames + the winner at full size; the ~31 neighbours are matched at <= REFINE_SIDE
    assert sum(1 for z in sizes if z > fine.REFINE_SIDE) <= 1 + fine.TOP_FRAMES + 1
    assert sum(1 for z in sizes if z <= fine.REFINE_SIDE) >= 1


def test_video_frames_are_downscaled_and_scale_folded_in(tmp_path, monkeypatch):
    big = make_video(tmp_path / "big.mp4", 3, fps=10, size=(1920, 1080), pattern="mandelbrot")
    f1 = min(decode_window(str(big), 1.0, 1.3), key=lambda x: abs(x[0] - 1.0))[1]
    seen = []
    real = fine._features
    monkeypatch.setattr(fine, "_features", lambda g: (seen.append(max(g.shape[:2])), real(g))[1])
    small = cv2.resize(f1, (960, 540), interpolation=cv2.INTER_AREA)
    r = match_candidate(Picture(small), str(big), 1.0, 0.5, CFG)
    assert r is not None and max(seen) <= 1280
    assert 0.4 < r.scale < 0.6 and not r.not_grab  # 960/1920 although the video was matched at 1280 wide


# ---------------------------------------------------------------- check_image


def _save(path: Path, rgb: np.ndarray) -> str:
    Image.fromarray(rgb).save(path, quality=90)
    return str(path)


def test_a_frame_grab_is_matched_to_its_video(tmp_path, vid, other_vid, frame):
    grab = _save(tmp_path / "grab.jpg", make_grab(frame))
    cands = [Candidate(7, other_vid, 7.0, 3.0, 0.8), Candidate(5, vid, 7.0, 3.0, 0.7)]
    res = check_image((3, grab, cands, CFG))
    assert res["status"] == "match" and res["image_id"] == 3
    assert res["video_id"] == 5 and res["coarse_sim"] == pytest.approx(0.7)
    assert abs(res["pts"] - 7.3) <= 1 / FPS and res["ncc"] >= 0.9 and res["inliers"] >= 30
    assert res["not_grab"] is False and res["scale"] < 1.0
    assert res["video_size"] == (640, 360) and res["image_size"] == Image.open(grab).size
    thumb = Image.open(io.BytesIO(res["thumb"]))
    assert thumb.format == "JPEG" and max(thumb.size) == 256


def test_an_image_from_another_video_is_no_match(tmp_path, other_vid, frame):
    grab = _save(tmp_path / "grab.jpg", make_grab(frame))
    res = check_image((3, grab, [Candidate(7, other_vid, 7.0, 3.0, 0.8)], CFG))
    assert res["status"] == "nomatch" and res["reason"] == ""


def test_an_image_that_cannot_be_read_is_an_error(tmp_path, vid):
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"not an image")
    cands = [Candidate(5, vid, 7.0, 3.0, 0.7)]
    assert check_image((3, str(bad), cands, CFG))["status"] == "error"
    gone = check_image((4, str(tmp_path / "gone.jpg"), cands, CFG))
    assert gone["status"] == "error" and gone["reason"].startswith("read failed")


def test_a_video_that_cannot_be_read_leaves_the_image_open(tmp_path, other_vid, frame):
    """No candidate held up, but one could not be read: an error (tried again), not a checked image."""
    grab = _save(tmp_path / "grab.jpg", make_grab(frame))
    cands = [Candidate(7, other_vid, 7.0, 3.0, 0.8), Candidate(8, str(tmp_path / "gone.mp4"), 7.0, 3.0, 0.6)]
    res = check_image((3, grab, cands, CFG))
    assert res["status"] == "error" and res["reason"]


def test_a_video_that_cannot_be_read_does_not_hide_a_match(tmp_path, vid, frame):
    grab = _save(tmp_path / "grab.jpg", make_grab(frame))
    cands = [Candidate(8, str(tmp_path / "gone.mp4"), 7.0, 3.0, 0.9), Candidate(5, vid, 7.0, 3.0, 0.7)]
    res = check_image((3, grab, cands, CFG))
    assert res["status"] == "match" and res["video_id"] == 5
