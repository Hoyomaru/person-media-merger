"""A fake tag model for tests: features come from the mean colour (images) and from key words (texts)."""
from __future__ import annotations

import numpy as np

# word in a sentence -> axis of its feature; the first three axes are also the mean R, G, B of an image
WORD_AXIS = {"blonde": 0, "outdoors": 1, "black": 2, "glasses": 3, "uniform": 4, "beach": 5, "short": 6, "long": 7}


def _l2(x: np.ndarray) -> np.ndarray:
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


class FakeTagModel:
    def __init__(self, dim: int = 8) -> None:
        self.dim = dim

    def embed_images(self, batch_rgb: list[np.ndarray]) -> np.ndarray:
        out = np.full((len(batch_rgb), self.dim), 1e-3, dtype=np.float32)
        for i, im in enumerate(batch_rgb):
            out[i, :3] += np.asarray(im, dtype=np.float32).reshape(-1, 3).mean(axis=0) / 255.0
        return _l2(out)

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            for word, axis in WORD_AXIS.items():
                if word in t.lower() and axis < self.dim:
                    out[i, axis] = 1.0
            if not out[i].any():
                out[i] = 1.0
        return _l2(out)

    def prob(self, img: np.ndarray, txt: np.ndarray) -> np.ndarray:
        return (1.0 / (1.0 + np.exp(-(10.0 * (img @ txt.T) - 5.0)))).astype(np.float32)
