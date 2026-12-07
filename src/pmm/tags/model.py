"""SigLIP 2 image + text model (onnxruntime) for the feature tags.

Files under ``models_dir/siglip2``: vision_model.onnx, text_model.onnx, tokenizer.json, logit.json. logit.json
({"scale", "bias"}) is derived once from the joint model.onnx when it is missing, and model.onnx is not used again.
GPU rules are those of pmm.analysis.models: ``gpu=True`` without CUDA raises ``RuntimeError("CUDA not available")``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np
import onnxruntime as ort

from pmm.analysis.models import CPU, _make_session

_SIZE = 224
_TEXT_LEN = 64
MODEL_NAMES = ("siglip2",)


class TagModel(Protocol):
    dim: int

    def embed_images(self, batch_rgb: list[np.ndarray]) -> np.ndarray:
        """(n, dim) float32, L2-normalized."""

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        """(n, dim) float32, L2-normalized."""

    def prob(self, img: np.ndarray, txt: np.ndarray) -> np.ndarray:
        """(n_img, n_txt) = sigmoid(scale * cos + bias)."""


def _l2(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-x))


def _preprocess(rgb: np.ndarray) -> np.ndarray:
    """Squeezed (aspect ratio not kept, as SigLIP is made) to 224x224, (x/255 - 0.5)/0.5, NCHW."""
    img = cv2.resize(rgb, (_SIZE, _SIZE), interpolation=cv2.INTER_AREA)
    x = (img.astype(np.float32) / 255.0 - 0.5) / 0.5
    return x.transpose(2, 0, 1)


def _session(path: Path, gpu: bool) -> ort.InferenceSession:
    if gpu:
        return _make_session(path)
    return ort.InferenceSession(str(path), providers=[CPU])


def _need(session: ort.InferenceSession, what: str, inputs: tuple[str, ...] = (), outputs: tuple[str, ...] = ()) -> None:
    """The model must have exactly the named inputs and outputs we use: no guessing (a wrong output would give
    plausible but wrong embeddings)."""
    have_in = [i.name for i in session.get_inputs()]
    have_out = [o.name for o in session.get_outputs()]
    if any(n not in have_in for n in inputs) or any(n not in have_out for n in outputs):
        raise RuntimeError(
            f"{what}: 入力・出力の名前が想定と違います。想定 入力 {list(inputs)} 出力 {list(outputs)}、"
            f"実際 入力 {have_in} 出力 {have_out}"
        )


def _pick(session: ort.InferenceSession, outputs: list[np.ndarray], name: str) -> np.ndarray:
    names = [o.name for o in session.get_outputs()]
    return np.asarray(outputs[names.index(name)], dtype=np.float32)


def solve_scale_bias(cos: np.ndarray, logits: np.ndarray) -> tuple[float, float]:
    """logits = scale * cos + bias from two (cos, logit) pairs."""
    cos = np.asarray(cos, dtype=np.float64).ravel()
    logits = np.asarray(logits, dtype=np.float64).ravel()
    if cos.size < 2 or abs(cos[0] - cos[1]) < 1e-4:
        raise RuntimeError("logit.json を作れません: 2つの文の特徴が近すぎます")
    scale = (logits[0] - logits[1]) / (cos[0] - cos[1])
    bias = logits[0] - scale * cos[0]
    check_logit(float(scale), float(bias), "求めた scale と bias")
    return float(scale), float(bias)


def check_logit(scale: float, bias: float, where: str) -> None:
    """scale must be a positive finite number (a larger cosine must mean a larger probability), bias finite."""
    if not (np.isfinite(scale) and np.isfinite(bias)) or scale <= 0:
        raise RuntimeError(f"{where} が正しくありません（scale={scale!r}、bias={bias!r}。scale は 0 より大きい数のはず）")


class SigLipModel:
    dim = 768

    def __init__(self, vision, text, tokenizer, scale: float, bias: float) -> None:
        self._vision, self._text, self._tok = vision, text, tokenizer
        self._scale, self._bias = scale, bias
        self._v_in = next(i for i in vision.get_inputs() if i.name == "pixel_values") if any(i.name == "pixel_values" for i in vision.get_inputs()) else vision.get_inputs()[0]
        self._v_dtype = np.float16 if self._v_in.type == "tensor(float16)" else np.float32
        _need(vision, "vision_model.onnx", ("pixel_values",), ("pooler_output",))
        _need(text, "text_model.onnx", ("input_ids",), ("pooler_output",))

    def embed_images(self, batch_rgb: list[np.ndarray]) -> np.ndarray:
        if not batch_rgb:
            return np.zeros((0, self.dim), dtype=np.float32)
        x = np.stack([_preprocess(im) for im in batch_rgb]).astype(self._v_dtype)
        out = self._vision.run(None, {self._v_in.name: x})
        return _l2(_pick(self._vision, out, "pooler_output"))

    def embed_texts(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        ids = np.array([e.ids for e in self._tok.encode_batch([t.lower() for t in texts])], dtype=np.int64)
        out = self._text.run(None, {"input_ids": ids})
        return _l2(_pick(self._text, out, "pooler_output"))

    def prob(self, img: np.ndarray, txt: np.ndarray) -> np.ndarray:
        return _sigmoid(self._scale * (np.asarray(img) @ np.asarray(txt).T) + self._bias).astype(np.float32)


def _make_tokenizer(path: Path):
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(path))
    pad = tok.token_to_id("<pad>")
    tok.enable_padding(length=_TEXT_LEN, pad_id=0 if pad is None else pad, pad_token="<pad>")
    tok.enable_truncation(max_length=_TEXT_LEN)
    return tok


def _derive_logit(folder: Path, tok) -> tuple[float, float]:
    """Run the joint model.onnx once (a made-up image and two sentences) and solve scale and bias from the
    cosine of the separate embeddings and the logits it returns."""
    sess = ort.InferenceSession(str(folder / "model.onnx"), providers=[CPU])
    rng = np.random.default_rng(0)
    img = rng.integers(0, 256, size=(_SIZE, _SIZE, 3), dtype=np.uint8)
    texts = ["a photo of a cat", "a photo of the sea"]
    ids = np.array([e.ids for e in tok.encode_batch(texts)], dtype=np.int64)
    _need(sess, "model.onnx", ("pixel_values", "input_ids"), ("image_embeds", "text_embeds", "logits_per_image"))
    feeds = {"pixel_values": _preprocess(img)[None].astype(np.float32), "input_ids": ids}
    feeds = {i.name: feeds[i.name] for i in sess.get_inputs() if i.name in feeds}
    names = [o.name for o in sess.get_outputs()]
    out = dict(zip(names, sess.run(None, feeds), strict=True))
    cos = (_l2(out["image_embeds"]) @ _l2(out["text_embeds"]).T).ravel()
    return solve_scale_bias(cos, np.asarray(out["logits_per_image"]).ravel())


def load_tag_model(models_dir: Path, name: str, gpu: bool = True) -> TagModel:
    if name not in MODEL_NAMES:
        raise ValueError(f"tags.model は {list(MODEL_NAMES)} のどれかにしてください: {name!r}")
    folder = Path(models_dir) / "siglip2"
    tok = _make_tokenizer(folder / "tokenizer.json")
    logit = folder / "logit.json"
    if not logit.exists():
        scale, bias = _derive_logit(folder, tok)
        tmp = logit.with_name("logit.json.part")
        tmp.write_text(json.dumps({"scale": scale, "bias": bias}), encoding="utf-8")
        os.replace(tmp, logit)  # never leave a half-written logit.json
    d = json.loads(logit.read_text(encoding="utf-8"))
    scale, bias = float(d["scale"]), float(d["bias"])
    check_logit(scale, bias, str(logit))
    vision = _session(folder / "vision_model.onnx", gpu)
    text = _session(folder / "text_model.onnx", gpu)
    return SigLipModel(vision, text, tok, scale, bias)
