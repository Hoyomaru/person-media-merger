"""The fine step of the frame-grab search (the old pmm's framegrab/fine.py): confirm a coarse candidate by its
geometry (local features + similarity transform + NCC).

Only reads the image and the video; writes nothing (the command records the result, framegrab/run.py)."""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from pmm_worker.analysis.pipeline import MAX_SIDE, DecodeJob, decode_image, is_transient
from pmm_worker.analysis.thumbs import image_thumb_jpeg
from pmm_worker.config import Framegrab
from pmm_worker.media.frames import decode_window, remove_letterbox

TOP_FRAMES = 3
RATIO = 0.8
RANSAC_PX = 3.0
SMALL = 64
NCC_SIDE = 512
MIN_OVERLAP = 0.5  # share of the image the transformed video frame must cover
MIN_KEYPOINTS = 8
REFINE_SIDE = 640  # neighbouring frames are feature-matched at this size when settling the exact frame
SCORE_SIDE = 320  # window frames are shrunk to this before the 64x64 scoring
REFINE_S = 0.5  # frames within this many seconds of the best match are re-scored geometrically
_MAX_KEYPOINTS = 3000


@dataclass(frozen=True)
class FineResult:
    pts: float
    ncc: float
    inliers: int
    scale: float  # image pixels (original resolution) per video pixel
    not_grab: bool
    frame_rgb: np.ndarray  # the matched video frame, full and not letterbox-cropped


@dataclass(frozen=True)
class Candidate:
    """One video to check an image against: its path, the coarse frame time and how far around it to look."""

    video_id: int
    path: str
    pts: float
    window_s: float
    sim: float  # the coarse likeness


def _gray(rgb: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY) if rgb.ndim == 3 else rgb


def _ncc(a: np.ndarray, b: np.ndarray) -> float:
    a = a.astype(np.float32).ravel()
    b = b.astype(np.float32).ravel()
    a -= a.mean()
    b -= b.mean()
    den = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(a @ b) / den if den > 1e-6 else 0.0


def _shrink(img: np.ndarray, side: int) -> tuple[np.ndarray, float]:
    """Downscale to long side <= side; returns (image, original px per new px)."""
    long_side = max(img.shape[:2])
    if long_side <= side:
        return img, 1.0
    f = long_side / side
    return cv2.resize(
        img, (max(1, round(img.shape[1] / f)), max(1, round(img.shape[0] / f))), interpolation=cv2.INTER_AREA
    ), f


def _small(gray: np.ndarray) -> np.ndarray:
    return cv2.resize(gray, (SMALL, SMALL), interpolation=cv2.INTER_AREA)


def _features(gray: np.ndarray):
    kp, desc = cv2.SIFT_create(nfeatures=_MAX_KEYPOINTS).detectAndCompute(gray, None)
    return kp, desc


def _transform(img_kp, img_desc, fr_gray: np.ndarray, min_inliers: int) -> tuple[np.ndarray, int] | None:
    """Similarity transform video frame -> image and its inlier count, or None."""
    if img_desc is None or len(img_kp) < MIN_KEYPOINTS:
        return None
    kp, desc = _features(fr_gray)
    if desc is None or len(kp) < MIN_KEYPOINTS:
        return None
    pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(desc, img_desc, k=2)
    good = [p[0] for p in pairs if len(p) == 2 and p[0].distance < RATIO * p[1].distance]
    if len(good) < max(3, min_inliers):
        return None
    src = np.float32([kp[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
    dst = np.float32([img_kp[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
    m, mask = cv2.estimateAffinePartial2D(src, dst, method=cv2.RANSAC, ransacReprojThreshold=RANSAC_PX)
    if m is None or mask is None:
        return None
    inliers = int(mask.sum())
    if inliers < min_inliers:
        return None
    return m, inliers


def _overlap_ncc(img_gray: np.ndarray, fr_gray: np.ndarray, m: np.ndarray) -> float:
    """NCC over the area of the image covered by the transformed frame (long side 512)."""
    ih, iw = img_gray.shape[:2]
    s = min(1.0, NCC_SIDE / max(ih, iw))
    ow, oh = max(1, round(iw * s)), max(1, round(ih * s))
    img_s = cv2.resize(img_gray, (ow, oh), interpolation=cv2.INTER_AREA)
    m_s = m * s
    warped = cv2.warpAffine(fr_gray, m_s, (ow, oh), flags=cv2.INTER_LINEAR)
    cover = cv2.warpAffine(np.full(fr_gray.shape[:2], 255, np.uint8), m_s, (ow, oh), flags=cv2.INTER_NEAREST)
    cover = cv2.erode((cover == 255).astype(np.uint8), np.ones((5, 5), np.uint8)).astype(bool)
    if cover.mean() < MIN_OVERLAP:
        return 0.0
    return _ncc(img_s[cover], warped[cover])


def match_candidate(
    image_rgb: np.ndarray, video_path: str, pts: float, window_s: float, cfg: Framegrab, image_scale: float = 1.0
) -> FineResult | None:
    """Best geometric match of the image among the video frames within pts +- window_s, or None.

    `image_scale` says how many original image pixels one pixel of `image_rgb` stands for (>1 when the caller
    already downscaled it); the returned scale is always in original image pixels per video pixel.
    """
    img, _ = remove_letterbox(image_rgb)
    long_side = max(img.shape[:2])
    pre = 1.0
    if long_side > MAX_SIDE:
        pre = long_side / MAX_SIDE  # original-ish pixels per matching pixel
        img = cv2.resize(
            img, (max(1, round(img.shape[1] / pre)), max(1, round(img.shape[0] / pre))), interpolation=cv2.INTER_AREA
        )
    to_original = image_scale * pre
    img_gray = _gray(img)
    if img_gray.std() < 1.0:
        return None
    img_small = _small(img_gray)

    top: list[tuple[float, float, np.ndarray]] = []  # (ncc64, pts, frame); the best TOP_FRAMES only
    for fpts, frame in decode_window(video_path, pts - window_s, pts + window_s):
        score = _ncc(img_small, _small(_gray(remove_letterbox(_shrink(frame, SCORE_SIDE)[0])[0])))
        if len(top) < TOP_FRAMES:
            top.append((score, fpts, frame))
        elif score > min(t[0] for t in top):
            top[min(range(len(top)), key=lambda i: top[i][0])] = (score, fpts, frame)
    if not top:
        return None

    img_kp, img_desc = _features(img_gray)

    def prep(frame: np.ndarray) -> tuple[np.ndarray, float]:
        """Letterbox-free gray frame with long side <= MAX_SIDE, and the video pixels per resulting pixel."""
        return _shrink(_gray(remove_letterbox(frame)[0]), MAX_SIDE)

    def evaluate(fpts: float, gray: np.ndarray, vf: float, ctx=None):
        """(pts, ncc, inliers, scale, transform) of one prepared frame, or None. `ctx` = image features/gray."""
        kp0, desc0, igray = ctx or (img_kp, img_desc, img_gray)
        try:
            found = _transform(kp0, desc0, gray, cfg.fine_min_inliers)
            if found is None:
                return None
            m, inliers = found
            det = abs(float(np.linalg.det(m[:, :2])))
            if det < 1e-9:
                return None
            ncc = _overlap_ncc(igray, gray, m)
        except cv2.error:
            return None
        if ncc < cfg.fine_min_ncc:
            return None
        return float(fpts), ncc, inliers, math.sqrt(det) / vf * to_original, m

    frames = {fpts: frame for _, fpts, frame in top}
    best = None
    for _, fpts, frame in sorted(top, key=lambda t: -t[0]):
        gray, vf = prep(frame)
        r = evaluate(fpts, gray, vf)
        if r is not None and (best is None or r[1] > best[1]):
            best = r
    if best is None:
        return None
    # The 64x64 ranking is blurry about crops and neighbouring frames look alike (and may differ only in fine
    # detail), so settle the exact frame among the frames next to the best one. Each neighbour is scored with
    # the feature matcher at REFINE_SIDE (a quarter of the cost of full size); only the winner is confirmed
    # at full size. The transform is not reused across frames: zoom/camera motion makes the alignment differ.
    lo, hi = max(pts - window_s, best[0] - REFINE_S), min(pts + window_s, best[0] + REFINE_S)
    rgray, _ = _shrink(img_gray, REFINE_SIDE)
    rkp, rdesc = _features(rgray)
    rctx = (rkp, rdesc, rgray)
    winner = None
    for fpts, frame in decode_window(video_path, lo, hi):
        g, vf = _shrink(_gray(remove_letterbox(frame)[0]), REFINE_SIDE)
        r = evaluate(fpts, g, vf, rctx)
        if r is not None and (winner is None or r[1] > winner[1]):
            winner = r
    if winner is not None and winner[0] != best[0]:
        for p, frame in decode_window(video_path, winner[0] - 1e-3, winner[0] + 1e-3):
            if p == winner[0]:
                gray, vf = prep(frame)
                r = evaluate(p, gray, vf)
                if r is not None and r[1] > best[1]:
                    best = r
                    frames[p] = frame
    if best[0] not in frames:
        frames[best[0]] = next(f for p, f in decode_window(video_path, best[0] - 1e-3, best[0] + 1e-3) if p == best[0])
    return FineResult(best[0], best[1], best[2], best[3], best[3] > cfg.not_grab_scale, frames[best[0]])


def check_image(job: tuple[int, str, list[Candidate], Framegrab]) -> dict:
    """One image against its candidate videos (runs in a worker process; plain data in and out).

    status: match (with the best one by NCC and the matched frame's thumbnail), nomatch (read, no candidate
    held up) or error (the image or every failing candidate could not be read: not recorded, tried again)."""
    image_id, path, cands, cfg = job
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        return {"image_id": image_id, "status": "error", "reason": f"read failed: {e}"[:200]}
    out = decode_image(DecodeJob("image", path, data, 0.0, 0))
    if out.status != "ok":
        return {"image_id": image_id, "status": "error", "reason": out.reason}
    rgb, image_scale = out.frames[0].rgb, out.frames[0].scale
    best = None
    errors: list[str] = []
    for c in cands:
        try:
            r = match_candidate(rgb, c.path, c.pts, c.window_s, cfg, image_scale)
        except Exception as e:  # noqa: BLE001 - reported per candidate
            errors.append(f"{'io' if is_transient(e) else 'decode'}: {type(e).__name__}: {e}"[:200])
            continue
        if r is not None and (best is None or r.ncc > best[0].ncc):
            best = (r, c)
    if best is None:
        # one candidate that could not be read leaves the answer open: tried again rather than marked checked
        return {"image_id": image_id, "status": "error" if errors else "nomatch", "reason": "; ".join(errors)[:200]}
    r, c = best
    return {
        "image_id": image_id,
        "status": "match",
        "video_id": c.video_id,
        "coarse_sim": c.sim,
        "pts": r.pts,
        "ncc": r.ncc,
        "inliers": r.inliers,
        "scale": r.scale,
        "not_grab": r.not_grab,
        "thumb": image_thumb_jpeg(r.frame_rgb),
        "image_size": (out.width, out.height),
        "video_size": (r.frame_rgb.shape[1], r.frame_rgb.shape[0]),
    }
