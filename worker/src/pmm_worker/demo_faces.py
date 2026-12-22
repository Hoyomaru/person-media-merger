"""The face models of `serve` on a demo's data_dir (M4 plan 4.12), so the search screen works there without a GPU, models
or real faces: they find the faces `demo` draws, by their colours, and give each the made-up vector of its person.

Only a database that says it is a demo's (`meta.demo`, written by `demo.make` alone) gets them (`is_demo`).
"""

import sqlite3
from pathlib import Path

import cv2
import numpy as np

from pmm_worker import demo
from pmm_worker.serve import Found

SKIN = np.array((235, 200, 170))  # RGB, as demo._scene draws a face
SKIN_NEAR = 24  # per channel: JPEG and video change the colours a little
HAIR_NEAR = 45.0  # distance in RGB
MIN_HEIGHT = 24
DET_SCORE = 0.9  # as the demo's own faces have it


def is_demo(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM meta WHERE key = ?", (demo.META_KEY,)).fetchone() is not None


class DemoModels:
    device = "cpu"

    def __init__(self, model: str):
        self.model = model
        self._vectors = demo._Vectors()
        # noise of its own: else the first faces found are exactly the demo's first ones
        self._vectors.rng = np.random.default_rng(demo.VECTOR_SEED + 2)
        colours = [c for _name, _folder, c in demo.PERSONS] + [demo.STRANGER_COLOUR]
        self._hair = np.array(colours, np.float64)[:, ::-1]  # drawn as BGR
        v = np.random.default_rng(demo.VECTOR_SEED + 1).standard_normal(demo.FACE_DIM)
        self._stranger = (v / np.linalg.norm(v)).astype(np.float32)

    def faces(self, rgb: np.ndarray) -> list[Found]:
        rgb = np.ascontiguousarray(rgb[..., :3])
        mask = cv2.inRange(rgb, (SKIN - SKIN_NEAR).astype(np.uint8), np.minimum(SKIN + SKIN_NEAR, 255).astype(np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        out = []
        for c in contours:
            x, y, w, h = cv2.boundingRect(c)
            # an ellipse, 0.82 as wide as high: a background of a like colour is not
            if h < MIN_HEIGHT or not 0.72 <= w / h <= 0.92 or not 0.7 <= cv2.contourArea(c) / (w * h) <= 0.85:
                continue
            person = self._person(rgb, x + w // 2, y - round(h * 0.14))
            if person is None:
                continue
            vec = self._stranger if person == demo.STRANGER else self._vectors.face(person)
            out.append(Found((float(x), float(y), float(x + w), float(y + h)), DET_SCORE, 0.0, vec))
        return out

    def _person(self, rgb: np.ndarray, x: int, y: int) -> int | None:
        """Whose hair is round (x, y), above the face; None: no one's, so it is no face."""
        patch = rgb[max(0, y - 1) : max(0, y + 2), max(0, x - 1) : x + 2]
        if not patch.size:
            return None
        away = np.linalg.norm(self._hair - np.median(patch.reshape(-1, 3), axis=0), axis=1)
        nearest = int(np.argmin(away))
        return nearest if away[nearest] <= HAIR_NEAR else None


def load_models(_models_dir: Path, face_model: str, _gpu: bool) -> DemoModels:
    return DemoModels(face_model)
