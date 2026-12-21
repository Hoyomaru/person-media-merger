"""The part of pmm.toml the worker reads (design doc 3).

The settings' master is the Rust side's type; the worker reads only the keys it uses and ignores the rest. Defaults
come from schema/config_defaults.toml. Anything wrong ends the run with exit code 4 (WorkerError, kind "config").
"""

import ntpath
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from pmm_worker.errors import ExitCode, WorkerError
from pmm_worker.fs.naming import name_key

ROOT_KINDS = ("person", "unsorted", "genre")
# worker/src/pmm_worker/config.py -> the repository root, like db.SCHEMA_SQL_PATH
DEFAULTS_PATH = Path(__file__).resolve().parents[3] / "schema" / "config_defaults.toml"


@dataclass(frozen=True)
class Root:
    name: str
    path: str
    kind: str  # one of ROOT_KINDS


@dataclass(frozen=True)
class Models:
    """The model settings of [analysis]: all that `probe` needs (it runs before any root is set up)."""

    dir: str  # models_dir as written: empty means <data_dir>\models (design doc 12, Q12)
    use_fp16: bool  # was for DINOv2: nothing uses it any more (kept until M5 so that a written pmm.toml still loads)

    def path(self, data_dir: Path) -> Path:
        """Where the face and scene models are."""
        return Path(self.dir) if self.dir else data_dir / "models"


@dataclass(frozen=True)
class Analysis:
    """How `analyze` samples videos and how many threads and processes it uses ([analysis])."""

    frame_interval_s: float
    max_frames_per_video: int
    io_threads: int
    decode_workers: int  # 0: decode on threads of this process (no process pool)
    gpu_threads: int


@dataclass(frozen=True)
class Faces:
    """The floor a face has to pass to be compared at all ([faces])."""

    min_det_score: float
    min_face_px: float
    max_abs_yaw: float
    min_blur: float


@dataclass(frozen=True)
class People:
    """How faces are grouped, what a folder's groups say about it, and how persons are compared ([people])."""

    cluster_sim: float
    multi_share: float
    cluster_majority: float
    min_faced_files: int
    reps_per_person: int  # each person's representative faces (person_reps)
    knn_k: int  # neighbours looked at for each representative face when gathering merge candidates
    partners_per_person: int  # at most this many merge candidates per person
    propose_threshold: float  # this alike or more: a merge candidate 「普通」
    review_threshold: float  # this alike or more: 「要注意」; below, not shown


@dataclass(frozen=True)
class Lookup:
    """How alike a file has to be to a person to be taken for that person's ([lookup])."""

    mid: float
    high: float
    scene_min: float  # of whole pictures and frames: this alike or more, a file without a face gets the person


@dataclass(frozen=True)
class Framegrab:
    """How an image that is a frame of a video is found ([framegrab]): the nearest video frames, then their geometry."""

    coarse_top_k: int  # nearest video frames kept for each image
    coarse_min_sim: float  # at least this alike (DINOv3, cosine) to be checked
    fine_min_inliers: int  # matched points the similarity transform must agree with
    fine_min_ncc: float  # the image and the transformed frame must be this alike
    not_grab_scale: float  # the image this many times larger than the frame or more: probably not a frame grab
    gpu_search: bool  # the nearest frames on the GPU (the CPU when it cannot be used)


@dataclass(frozen=True)
class Settings:
    roots: tuple[Root, ...]
    image_exts: frozenset[str]
    video_exts: frozenset[str]
    sidecar_exts: frozenset[str]
    exclude_dirnames: tuple[str, ...]  # with the retreat folder names of [move]
    video_fp_points: tuple[float, ...]
    video_fp_chunk_bytes: int
    models: Models
    analysis: Analysis
    faces: Faces
    people: People
    lookup: Lookup
    framegrab: Framegrab


def _bad(message: str, detail: str) -> WorkerError:
    return WorkerError(ExitCode.BAD_ARGS, "config", message, detail)


@cache
def defaults() -> dict[str, Any]:
    with DEFAULTS_PATH.open("rb") as f:
        return tomllib.load(f)


def _value(raw: dict[str, Any], section: str, key: str) -> Any:
    sec = raw.get(section, {})
    if not isinstance(sec, dict):
        raise _bad(f"設定の [{section}] が表になっていません", f"[{section}] is not a table")
    return sec.get(key, defaults()[section][key])


def _strings(raw: dict[str, Any], section: str, key: str) -> tuple[str, ...]:
    value = _value(raw, section, key)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _bad(f"設定の {section}.{key} は文字列の配列にしてください", f"{section}.{key}: {value!r}")
    return tuple(value)


def _exts(raw: dict[str, Any], key: str) -> frozenset[str]:
    items = tuple(v.lower() for v in _strings(raw, "media", key))
    if any(len(v) < 2 or not v.startswith(".") for v in items):
        raise _bad(f"設定の media.{key} の拡張子は先頭にドットを付けてください", f"media.{key}: {list(items)}")
    return frozenset(items)


def _is_full_path(path: str) -> bool:
    """`C:\\...` or `\\\\server\\share\\...` (pmm-core's is_full_path): a relative path would depend on where the
    worker started."""
    p = ntpath.normpath(path)
    if len(p) >= 3 and p[0].isascii() and p[0].isalpha() and p[1:3] == ":\\":
        return True
    return p.startswith("\\\\") and len([s for s in p[2:].split("\\") if s]) >= 2


def _path_key(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(path)).rstrip("\\") + "\\"


def _roots(raw: dict[str, Any]) -> tuple[Root, ...]:
    items = raw.get("roots")
    if not isinstance(items, list) or not items or not all(isinstance(r, dict) for r in items):
        raise _bad("設定に [[roots]] を 1 つ以上書いてください", "no [[roots]]")
    roots: list[Root] = []
    for r in items:
        if not all(isinstance(r.get(k), str) and r[k] for k in ("name", "path", "kind")):
            raise _bad("設定の [[roots]] の name・path・kind は空でない文字列にしてください", f"[[roots]] {r!r}")
        if r["kind"] not in ROOT_KINDS:
            raise _bad(
                f"設定の [[roots]] の kind は {'・'.join(ROOT_KINDS)} のどれかにしてください", f"kind {r['kind']!r}"
            )
        roots.append(Root(r["name"], r["path"], r["kind"]))
    # one file must never be scanned under two names
    for i, a in enumerate(roots):
        for b in roots[i + 1 :]:
            if a.name.casefold() == b.name.casefold():
                raise _bad("設定の [[roots]] の name が重なっています", f"roots {a.name!r} and {b.name!r}")
            ak, bk = _path_key(a.path), _path_key(b.path)
            if ak.startswith(bk) or bk.startswith(ak):
                raise _bad("設定の [[roots]] の場所が重なっています", f"roots {a.name!r} and {b.name!r} overlap")
    return tuple(roots)


def load(raw: dict[str, Any]) -> Settings:
    """Read the settings the worker uses from the parsed pmm.toml."""
    points = _value(raw, "analysis", "video_fp_points")
    if (
        not isinstance(points, list)
        or not points
        or not all(isinstance(p, int | float) and not isinstance(p, bool) and 0 <= p <= 1 for p in points)
    ):
        raise _bad("設定の analysis.video_fp_points は 0〜1 の数を 1 つ以上並べてください", f"{points!r}")
    chunk = _value(raw, "analysis", "video_fp_chunk_bytes")
    if not isinstance(chunk, int) or isinstance(chunk, bool) or chunk < 1:
        raise _bad("設定の analysis.video_fp_chunk_bytes は 1 以上の整数にしてください", f"{chunk!r}")
    excluded = list(_strings(raw, "scan", "exclude_dirnames"))
    keys = {name_key(n) for n in excluded}
    for key in ("retreat_framegrab_dirname", "retreat_junk_dirname"):
        name = _value(raw, "move", key)
        if not isinstance(name, str) or not name:
            raise _bad(f"設定の move.{key} は空でない文字列にしてください", f"move.{key}: {name!r}")
        if name_key(name) not in keys:  # retreat folders are never scanned, whatever they are called
            excluded.append(name)
            keys.add(name_key(name))
    return Settings(
        roots=_roots(raw),
        image_exts=_exts(raw, "image_exts"),
        video_exts=_exts(raw, "video_exts"),
        sidecar_exts=_exts(raw, "sidecar_exts"),
        exclude_dirnames=tuple(excluded),
        video_fp_points=tuple(float(p) for p in points),
        video_fp_chunk_bytes=chunk,
        models=load_models(raw),
        analysis=_analysis(raw),
        faces=Faces(
            min_det_score=_number(raw, "faces", "min_det_score", 0.0, 1.0),
            min_face_px=_number(raw, "faces", "min_face_px", 0.0, None),
            max_abs_yaw=_number(raw, "faces", "max_abs_yaw", 0.0, None),
            min_blur=_number(raw, "faces", "min_blur", 0.0, None),
        ),
        people=_people(raw),
        lookup=Lookup(
            mid=_number(raw, "lookup", "mid", 0.0, 1.0),
            high=_number(raw, "lookup", "high", 0.0, 1.0),
            scene_min=_number(raw, "lookup", "scene_min", 0.0, 1.0),
        ),
        framegrab=_framegrab(raw),
    )


def _framegrab(raw: dict[str, Any]) -> Framegrab:
    gpu_search = _value(raw, "framegrab", "gpu_search")
    if not isinstance(gpu_search, bool):
        raise _bad(
            "設定の framegrab.gpu_search は true か false にしてください", f"framegrab.gpu_search: {gpu_search!r}"
        )
    return Framegrab(
        coarse_top_k=_int_in(raw, "framegrab", "coarse_top_k", 1),
        coarse_min_sim=_number(raw, "framegrab", "coarse_min_sim", -1.0, 1.0),
        # a similarity transform needs 2 points; fewer than 4 agreeing says nothing
        fine_min_inliers=_int_in(raw, "framegrab", "fine_min_inliers", 4),
        fine_min_ncc=_number(raw, "framegrab", "fine_min_ncc", -1.0, 1.0),
        not_grab_scale=_number(raw, "framegrab", "not_grab_scale", 1.0, None),
        gpu_search=gpu_search,
    )


def _people(raw: dict[str, Any]) -> People:
    people = People(
        cluster_sim=_number(raw, "people", "cluster_sim", -1.0, 1.0),
        multi_share=_number(raw, "people", "multi_share", 0.0, 1.0),
        cluster_majority=_number(raw, "people", "cluster_majority", 0.0, 1.0),
        min_faced_files=_int_in(raw, "people", "min_faced_files", 1),
        reps_per_person=_int_in(raw, "people", "reps_per_person", 1),
        knn_k=_int_in(raw, "people", "knn_k", 1),
        partners_per_person=_int_in(raw, "people", "partners_per_person", 1),
        propose_threshold=_number(raw, "people", "propose_threshold", -1.0, 1.0),
        review_threshold=_number(raw, "people", "review_threshold", -1.0, 1.0),
    )
    # below review nothing is shown, between the two it is shown with care
    if people.review_threshold > people.propose_threshold:
        raise _bad(
            "設定の people.review_threshold は propose_threshold 以下にしてください",
            f"review_threshold {people.review_threshold} > propose_threshold {people.propose_threshold}",
        )
    return people


def _number(raw: dict[str, Any], section: str, key: str, low: float, high: float | None) -> float:
    """A number from `low` to `high` (no upper end when None). Outside, a setting does not fail where it is used: it
    quietly gives nothing or everything."""
    value = _value(raw, section, key)
    ok = isinstance(value, int | float) and not isinstance(value, bool) and low <= value
    if not ok or (high is not None and value > high):
        span = f"{low:g}〜{high:g}" if high is not None else f"{low:g} 以上"
        raise _bad(f"設定の {section}.{key} は {span} の数にしてください", f"{section}.{key}: {value!r}")
    return float(value)


def _int_in(raw: dict[str, Any], section: str, key: str, low: int) -> int:
    value = _value(raw, section, key)
    if not isinstance(value, int) or isinstance(value, bool) or value < low:
        raise _bad(f"設定の {section}.{key} は {low} 以上の整数にしてください", f"{section}.{key}: {value!r}")
    return value


def _int_at_least(raw: dict[str, Any], key: str, low: int) -> int:
    value = _value(raw, "analysis", key)
    if not isinstance(value, int) or isinstance(value, bool) or value < low:
        raise _bad(f"設定の analysis.{key} は {low} 以上の整数にしてください", f"analysis.{key}: {value!r}")
    return value


def _analysis(raw: dict[str, Any]) -> Analysis:
    interval = _value(raw, "analysis", "frame_interval_s")
    if not isinstance(interval, int | float) or isinstance(interval, bool) or not interval > 0:
        raise _bad("設定の analysis.frame_interval_s は 0 より大きい数にしてください", f"{interval!r}")
    return Analysis(
        frame_interval_s=float(interval),
        max_frames_per_video=_int_at_least(raw, "max_frames_per_video", 1),
        io_threads=_int_at_least(raw, "io_threads", 1),
        decode_workers=_int_at_least(raw, "decode_workers", 0),
        gpu_threads=_int_at_least(raw, "gpu_threads", 1),
    )


def load_models(raw: dict[str, Any]) -> Models:
    """Read [analysis] models_dir and use_fp16 from the parsed pmm.toml (no roots needed)."""
    models_dir = _value(raw, "analysis", "models_dir")
    if not isinstance(models_dir, str) or (models_dir and not _is_full_path(models_dir)):
        raise _bad(
            "設定の analysis.models_dir は空（data_dir の models）か、"
            "C:\\... や \\\\サーバー\\共有\\... の形の完全なパスにしてください",
            f"analysis.models_dir: {models_dir!r}",
        )
    use_fp16 = _value(raw, "analysis", "use_fp16")
    if not isinstance(use_fp16, bool):
        raise _bad("設定の analysis.use_fp16 は true か false にしてください", f"analysis.use_fp16: {use_fp16!r}")
    return Models(models_dir, use_fp16)
