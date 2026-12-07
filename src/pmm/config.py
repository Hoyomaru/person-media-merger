"""Settings: TOML loading, spec defaults, strict validation (unknown keys -> ValueError)."""

from __future__ import annotations

import ntpath
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Literal

from pmm.fs.naming import name_key

ROOT_KINDS = ("person", "unsorted", "genre")
DEFAULT_DATA_DIR = r"D:\Tools\person-media-merger-data"


def _is_full_path(path: str) -> bool:
    r"""C:\... or \\server\share\...: a relative path would mean another place depending on where pmm was started."""
    return bool(ntpath.splitdrive(path)[0]) and ntpath.isabs(path)


def _limits(section: str, obj: Any, counts: tuple[str, ...] = (), ratios: tuple[str, ...] = (),
            sims: tuple[str, ...] = ()) -> None:
    """Counts are 1 or more, shares 0 to 1, similarities (cosine, NCC) -1 to 1: a value outside does not fail where
    it is used, it quietly gives nothing (no candidates, no folders) or everything."""
    for key in counts:
        if getattr(obj, key) < 1:
            raise ValueError(f"[{section}] {key} は 1 以上にしてください: {getattr(obj, key)!r}")
    for key in ratios:
        if not 0 <= getattr(obj, key) <= 1:
            raise ValueError(f"[{section}] {key} は 0〜1 にしてください: {getattr(obj, key)!r}")
    for key in sims:
        if not -1 <= getattr(obj, key) <= 1:
            raise ValueError(f"[{section}] {key} は -1〜1 にしてください: {getattr(obj, key)!r}")


@dataclass(frozen=True)
class Root:
    name: str
    path: str
    kind: Literal["person", "unsorted", "genre"]
    retreat_base: str = ""  # empty -> defaults to path

    def __post_init__(self) -> None:
        if not self.name or not self.path:
            raise ValueError("[[roots]] の name と path は空にできません")
        if self.kind not in ROOT_KINDS:
            raise ValueError(f"[[roots]] の kind {self.kind!r} は使えません。{'・'.join(ROOT_KINDS)} のどれかにしてください")
        if not self.retreat_base:
            object.__setattr__(self, "retreat_base", self.path)
        for key in ("path", "retreat_base"):
            if not _is_full_path(getattr(self, key)):
                raise ValueError(f"[[roots]] {self.name!r} の {key} は C:\\... や \\\\サーバー\\共有\\... の形の完全なパスにしてください: "
                                 f"{getattr(self, key)!r}")


@dataclass(frozen=True)
class MediaSettings:
    image_exts: tuple[str, ...] = (
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif", ".tif", ".tiff",
    )
    video_exts: tuple[str, ...] = (
        ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".ts", ".m2ts", ".mpg", ".mpeg", ".3gp",
    )
    sidecar_exts: tuple[str, ...] = (".srt", ".ass", ".vtt", ".xmp", ".nfo", ".txt", ".json")


@dataclass(frozen=True)
class ScanSettings:
    exclude_dirnames: tuple[str, ...] = (
        "_重複退避", "_フレーム切り抜き退避", ".zfs", "#recycle", "$RECYCLE.BIN", "System Volume Information",
    )


@dataclass(frozen=True)
class AnalysisSettings:
    frame_interval_s: float = 5.0
    max_frames_per_video: int = 120
    video_fp_points: tuple[float, ...] = (0.0, 0.25, 0.5, 0.75, 1.0)
    video_fp_chunk_bytes: int = 262144
    io_threads: int = 8
    decode_workers: int = 10
    gpu_threads: int = 2
    use_fp16: bool = False

    def __post_init__(self) -> None:
        # checked here, not where they are used: 0 frames divided the duration by zero and every video became a
        # lasting analysis error, and no fingerprint points gave every video of one size the same fingerprint
        if not self.frame_interval_s > 0:
            raise ValueError(f"[analysis] frame_interval_s は 0 より大きくしてください: {self.frame_interval_s!r}")
        for key in ("max_frames_per_video", "video_fp_chunk_bytes", "io_threads", "gpu_threads"):
            if getattr(self, key) < 1:
                raise ValueError(f"[analysis] {key} は 1 以上にしてください: {getattr(self, key)!r}")
        if not self.video_fp_points or not all(0 <= p <= 1 for p in self.video_fp_points):
            raise ValueError(f"[analysis] video_fp_points は 0〜1 の数を 1 つ以上並べてください: {list(self.video_fp_points)}")


@dataclass(frozen=True)
class FolderSettings:
    cluster_majority: float = 0.7
    single_person_ratio: float = 0.9
    min_faced_files: int = 3
    prior_min_majority: float = 0.6

    def __post_init__(self) -> None:
        _limits("folder", self, ("min_faced_files",), ("cluster_majority", "single_person_ratio", "prior_min_majority"))


@dataclass(frozen=True)
class FacesSettings:
    reps_per_person_per_video: int = 5
    main_image_area_ratio: float = 0.5
    main_video_presence: float = 0.3

    def __post_init__(self) -> None:
        _limits("faces", self, ("reps_per_person_per_video",), ("main_image_area_ratio", "main_video_presence"))


@dataclass(frozen=True)
class PeopleSettings:
    """Stage 1b: which faces count, how folders are grouped and compared, and the two proposal thresholds."""
    min_det_score: float = 0.6
    min_face_px: int = 48
    max_abs_yaw: float = 60.0
    min_blur: float = 0.0
    cluster_sim: float = 0.45
    multi_share: float = 0.3
    max_faces_per_folder: int = 3000
    reps_per_folder: int = 8
    knn_k: int = 50
    partners_per_folder: int = 10
    propose_threshold: float = 0.50
    review_threshold: float = 0.35
    # bulk accept: the lowest score listed, and the matched faces a folder pair needs
    bulk_min_score: float = 0.995
    bulk_min_matched: int = 3
    # stage 1c: where the new structure goes (same share, outside every root), and the genre "undecided" folder
    target_dir: str = ""
    genre_unsorted: str = "未分類"
    # stage 4: the unknown-person place, relative to target_dir (empty: there is none)
    unknown_dir: str = "人物不明"

    def __post_init__(self) -> None:
        _limits("people", self, ("max_faces_per_folder", "reps_per_folder", "knn_k", "partners_per_folder"),
                ("min_det_score", "multi_share"), ("cluster_sim", "propose_threshold", "review_threshold"))
        if self.review_threshold > self.propose_threshold:  # below review, nothing is shown; between them, asked
            raise ValueError(f"[people] review_threshold は propose_threshold 以下にしてください: review={self.review_threshold}、"
                             f"propose={self.propose_threshold}")
        parts = [x for x in self.unknown_dir.replace("/", "\\").split("\\") if x]
        if self.unknown_dir and (":" in self.unknown_dir or self.unknown_dir[:1] in ("\\", "/") or ".." in parts
                                 or not parts):
            raise ValueError(f"[people] unknown_dir は target_dir からの相対パスにしてください: {self.unknown_dir!r}")


@dataclass(frozen=True)
class PreSettings:
    """Stage 2: grouping Pre faces across folders, and the per-folder check of faceless files."""
    group_sim: float = 0.45  # a face joins the group whose mean face is at least this alike
    join_sim: float = 0.60  # groups whose mean faces are at least this alike are joined
    max_group: int = 2000  # a joined group of more files is not joined (its groups before joining stay)
    faceless_share: float = 0.6  # a folder's faceless files are asked when one Pre person holds this share
    scene_check: float = 0.8  # faceless files at least this alike in scene start checked
    match_top: int = 3  # stage 3: people offered per Pre person when matching
    # spec 2026-11-23-pre-tiles 5.1: each group joins its most alike group into one question at least this alike
    ask_join: float = 0.55
    ask_max_tiles: int = 60  # at most this many tiles in one question, the rest go to further questions

    def __post_init__(self) -> None:
        _limits("pre", self, ("max_group", "match_top", "ask_max_tiles"), ("faceless_share",),
                ("group_sim", "join_sim", "scene_check", "ask_join"))


@dataclass(frozen=True)
class LookupSettings:
    """The Pre lookup window (spec 2026-11-23-pre-lookup): how alike a Pre file is to the nearest face of a person."""
    high: float = 0.70  # this alike or more: 「一致 高」
    mid: float = 0.60  # this alike or more: 「一致 中」; below, the person is not a candidate
    folder_share: float = 0.3  # a folder has a candidate when its top person holds this share of its face files

    def __post_init__(self) -> None:
        if not (0 < self.mid <= self.high and 0 < self.folder_share <= 1):
            raise ValueError(f"[lookup] は 0 < mid <= high、0 < folder_share <= 1 にしてください: mid={self.mid}、"
                             f"high={self.high}、folder_share={self.folder_share}")


@dataclass(frozen=True)
class SceneSettings:
    """Scene links: a lone undecided Pre file whose scene is very like a file with a person destination."""
    auto: float = 0.95  # this alike or more: the destination is given without asking; above 1 the automatic part is off
    ask: float = 0.90  # this alike or more (below auto): asked; the lower bound for a pair to be kept
    check: float = 0.93  # in the owner's check, files at least this alike start checked

    def __post_init__(self) -> None:
        if self.ask < 0.8:  # every pair at least this alike is kept: lower, they grow out of hand
            raise ValueError(f"[scene] ask は 0.8 以上にしてください: {self.ask!r}")
        if not (0 < self.ask <= self.check and self.ask <= self.auto):
            raise ValueError(f"[scene] は 0 < ask <= check、ask <= auto にしてください: ask={self.ask}、check={self.check}、"
                             f"auto={self.auto}")


@dataclass(frozen=True)
class CleanupSettings:
    """Cleaning up the folders moves emptied: files with these names (any case) do not keep a folder from being
    offered, and are removed with it when the owner says so."""
    junk_names: tuple[str, ...] = ("Thumbs.db", "desktop.ini", ".DS_Store")

    def __post_init__(self) -> None:  # names with a photo, video or sidecar extension: Settings refuses them
        for n in self.junk_names:
            if not n or "\\" in n or "/" in n or n.strip(".") == "":
                raise ValueError(f"[cleanup] junk_names にはファイル名だけを書いてください: {n!r}")


@dataclass(frozen=True)
class DupSettings:
    image_phash_max_distance: int = 8
    video_phash_max_distance: int = 10
    video_time_tolerance_s: float = 3.0
    video_match_ratio: float = 0.8
    full_duration_ratio: float = 0.9
    partial_min_frames: int = 10
    gpu_search: bool = True  # DINOv2 nearest-frame search on the GPU (falls back to the CPU); framegrab too

    def __post_init__(self) -> None:
        _limits("dup", self, ratios=("video_match_ratio", "full_duration_ratio"))


@dataclass(frozen=True)
class FramegrabSettings:
    coarse_top_k: int = 5
    coarse_min_sim: float = 0.5
    fine_min_inliers: int = 30
    fine_min_ncc: float = 0.9
    not_grab_scale: float = 1.25

    def __post_init__(self) -> None:
        _limits("framegrab", self, ("coarse_top_k",), sims=("coarse_min_sim", "fine_min_ncc"))


@dataclass(frozen=True)
class MoveSettings:
    db_backups_keep: int = 10
    retreat_dup_dirname: str = "_重複退避"
    retreat_framegrab_dirname: str = "_フレーム切り抜き退避"
    # one folder for every root's retreats: <retreat_dir>\<dirname>\<root name>\<relative path>.
    # Empty: each root retreats under its own retreat_base (the default, unchanged)
    retreat_dir: str = ""

    def __post_init__(self) -> None:
        if self.db_backups_keep < 1:  # used to fail only when a move batch ran, after the plan was made
            raise ValueError(f"[move] db_backups_keep は 1 以上にしてください: {self.db_backups_keep!r}")
        # each is one folder name under a root (or retreat_dir): a path or "..", and retreats land outside it
        for key in ("retreat_dup_dirname", "retreat_framegrab_dirname"):
            name = getattr(self, key)
            if not name.strip(" .") or name != name.rstrip(" .") or set(name) & _BAD_NAME_CHARS:
                raise ValueError(f"[move] {key} はフォルダの名前だけを書いてください（空・. ・..・末尾の空白や点と \\ / : * ? \" < > | は使えません）: "
                                 f"{name!r}")
        if name_key(self.retreat_dup_dirname) == name_key(self.retreat_framegrab_dirname):
            raise ValueError("[move] retreat_dup_dirname と retreat_framegrab_dirname は別の名前にしてください: "
                             f"{self.retreat_dup_dirname!r}")


@dataclass(frozen=True)
class SnapshotSettings:
    """Optional section (R2): empty host/api_key_file/datasets make the checker fail closed."""

    host: str = ""
    api_key_file: str = ""
    datasets: tuple[str, ...] = ()
    max_age_minutes: int = 60
    ca_file: str = ""  # empty -> verify with the OS certificate store
    # SHA-256 of the NAS certificate (colons/spaces/case ignored). When set, the certificate must have exactly
    # this fingerprint and the CA/name checks are skipped (for the self-signed factory certificate).
    cert_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.cert_sha256:
            return
        pin = "".join(self.cert_sha256.split()).replace(":", "").lower()
        if len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
            raise ValueError("[snapshot] cert_sha256 は SHA-256 の指紋（16 進数 64 桁）にしてください")
        if self.ca_file:
            raise ValueError("[snapshot] cert_sha256 と ca_file は同時に使えません。どちらか一方にしてください")
        object.__setattr__(self, "cert_sha256", pin)


@dataclass(frozen=True)
class WebSettings:
    port: int = 8765  # host is fixed to 127.0.0.1 and is not configurable

    def __post_init__(self) -> None:
        # Below 1024 / 80 etc. the Host header may omit the port, which the Host guard does not accept.
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not 1024 <= self.port <= 65535:
            raise ValueError(f"[web] port は 1024〜65535 の整数にしてください: {self.port!r}")


@dataclass(frozen=True)
class SearchSettings:
    max_upload_bytes: int = 2147483648  # 2GB; larger uploads are refused with 413
    idle_unload_s: int = 600  # the face model is let go after this long without a search
    top_k: int = 20
    use_gpu: bool = True

    def __post_init__(self) -> None:
        _limits("search", self, ("max_upload_bytes", "top_k"))


@dataclass(frozen=True)
class TagsSettings:
    """Stage 1c-2: feature tags (hair, age, scene) from SigLIP 2, shown in folder names and screens."""
    model: str = "siglip2"
    vocab_file: str = ""  # the owner's vocabulary file, laid over the built-in one; empty = built-in only
    threshold: float = 0.1  # default tag threshold (a tag may set its own)
    look_reps: int = 5  # face crops per person used for the look tags
    look_common: float = 0.6  # a look tag needs this share of the person's crops
    scene_min_share: float = 0.3  # a scene tag needs this share of the person's files
    scene_video_cells: int = 3  # frames of a video that count
    name_tags: int = 2  # tags put into a folder name
    use_gpu: bool = True

    def __post_init__(self) -> None:
        if self.look_reps < 1:
            raise ValueError(f"tags.look_reps は 1 以上にしてください: {self.look_reps!r}")
        if not 0 < self.look_common <= 1:
            raise ValueError(f"tags.look_common は 0 より大きく 1 以下にしてください: {self.look_common!r}")
        if not 0 < self.scene_min_share <= 1:
            raise ValueError(f"tags.scene_min_share は 0 より大きく 1 以下にしてください: {self.scene_min_share!r}")
        if not 1 <= self.scene_video_cells <= 9:
            raise ValueError(f"tags.scene_video_cells は 1〜9 にしてください: {self.scene_video_cells!r}")
        if not 0 <= self.name_tags <= 6:
            raise ValueError(f"tags.name_tags は 0〜6 にしてください: {self.name_tags!r}")
        if not 0 < self.threshold < 1:
            raise ValueError(f"tags.threshold は 0 より大きく 1 より小さくしてください: {self.threshold!r}")


@dataclass(frozen=True)
class Settings:
    roots: tuple[Root, ...]
    data_dir: Path = Path(DEFAULT_DATA_DIR)
    media: MediaSettings = field(default_factory=MediaSettings)
    scan: ScanSettings = field(default_factory=ScanSettings)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    folder: FolderSettings = field(default_factory=FolderSettings)
    faces: FacesSettings = field(default_factory=FacesSettings)
    people: PeopleSettings = field(default_factory=PeopleSettings)
    pre: PreSettings = field(default_factory=PreSettings)
    dup: DupSettings = field(default_factory=DupSettings)
    framegrab: FramegrabSettings = field(default_factory=FramegrabSettings)
    move: MoveSettings = field(default_factory=MoveSettings)
    snapshot: SnapshotSettings = field(default_factory=SnapshotSettings)
    web: WebSettings = field(default_factory=WebSettings)
    search: SearchSettings = field(default_factory=SearchSettings)
    tags: TagsSettings = field(default_factory=TagsSettings)
    scene: SceneSettings = field(default_factory=SceneSettings)
    lookup: LookupSettings = field(default_factory=LookupSettings)
    cleanup: CleanupSettings = field(default_factory=CleanupSettings)

    def __post_init__(self) -> None:
        _check_junk_names(self.cleanup.junk_names, self.media)
        _check_roots(self.roots)
        _check_retreat_dir(self.roots, self.move.retreat_dir)
        self._add_target_root()
        # the retreat folders are never scanned, whatever they are called (derived, not only the defaults)
        keys = {name_key(n) for n in self.scan.exclude_dirnames}
        extra = tuple(
            n for n in (self.move.retreat_dup_dirname, self.move.retreat_framegrab_dirname) if name_key(n) not in keys
        )
        if extra:
            object.__setattr__(
                self, "scan", replace(self.scan, exclude_dirnames=(*self.scan.exclude_dirnames, *extra))
            )

    def _add_target_root(self) -> None:
        """[people] target_dir is checked like retreat_dir, then scanned and moved into as a person root
        (named 人物 unless that name is taken). A root already written for the same path is used as it is."""
        where = self.people.target_dir
        if not where:
            return
        if any(_path_key(r.path) == _path_key(where) for r in self.roots):
            return
        _check_retreat_dir(self.roots, where, "[people] target_dir")
        taken = {r.name.casefold() for r in self.roots}
        name = next(n for n in ("人物", "人物_新しい構成", "新しい構成") if n.casefold() not in taken)
        roots = (*self.roots, Root(name, where, "person"))
        _check_roots(roots)
        if self.move.retreat_dir and _path_key(self.move.retreat_dir).startswith(_path_key(where)):
            raise ValueError("[move] retreat_dir が [people] target_dir の中にあります。外に置いてください")
        object.__setattr__(self, "roots", roots)

    @property
    def models_dir(self) -> Path:
        return self.data_dir / "models"


def _check_junk_names(names: tuple[str, ...], media: MediaSettings) -> None:
    """The cleanup removes files with these names: never a photo, video or sidecar ("cover.jpg" would go with its
    folder, and nothing records it)."""
    kept = {*media.image_exts, *media.video_exts, *media.sidecar_exts}
    for n in names:
        ext = ntpath.splitext(n.rstrip(" ."))[1].lower()  # Windows drops trailing dots and spaces from a name
        if ext in kept:
            raise ValueError(f"[cleanup] junk_names に写真・動画・サイドカーの拡張子（{ext}）の名前は書けません: {n!r}")


def _path_key(path: str) -> str:
    """Comparison key: case-insensitive, normalized, with a trailing separator (so prefixes mean 'inside')."""
    return ntpath.normcase(ntpath.normpath(path)).rstrip("\\") + "\\"


def _check_roots(roots: tuple[Root, ...]) -> None:
    """Roots must be distinct and must not overlap: otherwise one file would be scanned (and moved)
    under two names, and a retreat folder could sit inside another root."""
    names: dict[str, str] = {}
    paths: dict[str, str] = {}
    for r in roots:
        if r.name.casefold() in names:
            raise ValueError(f"[[roots]] の name {r.name!r} が重なっています（大文字・小文字は区別しません）")
        names[r.name.casefold()] = r.name
        key = _path_key(r.path)
        if key in paths:
            raise ValueError(f"[[roots]] の {r.name!r} と {paths[key]!r} が同じ場所です")
        paths[key] = r.name
    items = [(r, _path_key(r.path), _path_key(r.retreat_base)) for r in roots]
    for i, (a, ak, _) in enumerate(items):
        for b, bk, _ in items[i + 1:]:
            if ak.startswith(bk) or bk.startswith(ak):
                raise ValueError(f"[[roots]] の {a.name!r} と {b.name!r} が重なっています（片方がもう片方の中にあります）")
    for r, _, rk in items:
        for o, ok, _ in items:
            if o is not r and rk.startswith(ok):
                raise ValueError(f"[[roots]] の {r.name!r} の retreat_base が、最上位フォルダ {o.name!r} の中にあります")


_BAD_NAME_CHARS = set('\\/:*?"<>|')


def _check_retreat_dir(roots: tuple[Root, ...], where: str, label: str = "[move] retreat_dir") -> None:
    r"""A shared retreat folder must be a full path on the same drive or share as every root (a move is a
    rename, and Windows treats a mapped drive letter and \\server\share as different places), outside
    every root, and each root name becomes a folder name under it."""
    if not where:
        return
    drive = ntpath.splitdrive(where)[0]
    if not drive or not ntpath.isabs(where):
        raise ValueError(f"{label} は \\\\サーバー\\共有\\... の形の完全なパスにしてください: {where!r}")
    key = _path_key(where)
    for r in roots:
        if ntpath.normcase(ntpath.splitdrive(r.path)[0]) != ntpath.normcase(drive):
            raise ValueError(
                f"{label} は最上位フォルダ {r.name!r} と同じ共有（{ntpath.splitdrive(r.path)[0]}）に置き、"
                f"roots と同じ書き方にしてください"
            )
        if key.startswith(_path_key(r.path)):
            raise ValueError(f"{label} が最上位フォルダ {r.name!r} の中にあります。外に置いてください")
        if not r.name.strip(" .") or set(r.name) & _BAD_NAME_CHARS:
            raise ValueError(f"{label} を使うには、最上位フォルダの名前がフォルダ名に使えるものである必要があります: {r.name!r}")


_SECTIONS: dict[str, type] = {
    "media": MediaSettings,
    "scan": ScanSettings,
    "analysis": AnalysisSettings,
    "folder": FolderSettings,
    "faces": FacesSettings,
    "people": PeopleSettings,
    "pre": PreSettings,
    "dup": DupSettings,
    "framegrab": FramegrabSettings,
    "move": MoveSettings,
    "snapshot": SnapshotSettings,
    "web": WebSettings,
    "search": SearchSettings,
    "tags": TagsSettings,
    "scene": SceneSettings,
    "lookup": LookupSettings,
    "cleanup": CleanupSettings,
}
_EXT_FIELDS = {"image_exts", "video_exts", "sidecar_exts"}


def _scalar(where: str, value: Any, default: Any) -> Any:
    """Check `value` has the type of `default` (bool before int; int accepted for float)."""
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ValueError(f"{where} は true か false にしてください: {value!r}")
    elif isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{where} は整数にしてください: {value!r}")
    elif isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where} は数にしてください: {value!r}")
        return float(value)
    elif not isinstance(value, str):
        raise ValueError(f"{where} は文字列にしてください: {value!r}")
    return value


# keys an older version knew: read and dropped, so an old config file still loads
_RETIRED = {("pre", "bulk_group")}  # the stage 2 bulk approval, removed with the questions of tiles (2026-11-23)


def _section(name: str, cls: type, raw: Any) -> Any:
    if not isinstance(raw, dict):
        raise ValueError(f"[{name}] は表（[{name}] の見出し）で書いてください")
    raw = {k: v for k, v in raw.items() if (name, k) not in _RETIRED}
    unknown = set(raw) - {f.name for f in fields(cls)}
    if unknown:
        raise ValueError(f"[{name}] に知らないキーがあります: {sorted(unknown)}")
    defaults = cls()
    kwargs: dict[str, Any] = {}
    for key, value in raw.items():
        where = f"{name}.{key}"
        default = getattr(defaults, key)
        if isinstance(default, tuple):
            if not isinstance(value, list):
                raise ValueError(f"{where} は配列（[...]）にしてください: {value!r}")
            elem = default[0] if default else ""
            items = tuple(_scalar(where, v, elem) for v in value)
            if key in _EXT_FIELDS:
                items = tuple(v.lower() for v in items)
                if any(len(v) < 2 or not v.startswith(".") for v in items):
                    raise ValueError(f"{where} の拡張子は先頭にドットを付けてください: {list(items)}")
            kwargs[key] = items
        else:
            kwargs[key] = _scalar(where, value, default)
    return cls(**kwargs)


def _roots(raw: Any) -> tuple[Root, ...]:
    if not isinstance(raw, list) or not raw or not all(isinstance(r, dict) for r in raw):
        raise ValueError("[[roots]] を 1 つ以上書いてください")
    out = []
    for r in raw:
        unknown = set(r) - {"name", "path", "kind", "retreat_base"}
        if unknown:
            raise ValueError(f"[[roots]] に知らないキーがあります: {sorted(unknown)}")
        for k in ("name", "path", "kind"):
            if not isinstance(r.get(k), str):
                raise ValueError(f"[[roots]] の {k} は必ず書き、文字列にしてください")
        if not isinstance(r.get("retreat_base", ""), str):
            raise ValueError("[[roots]] の retreat_base は文字列にしてください")
        out.append(Root(r["name"], r["path"], r["kind"], r.get("retreat_base", "")))
    return tuple(out)


def load_settings(path: Path) -> Settings:
    with open(path, "rb") as f:
        data = tomllib.load(f)
    unknown = set(data) - {"data_dir", "roots", *_SECTIONS}
    if unknown:
        raise ValueError(f"いちばん上に知らないキーがあります: {sorted(unknown)}")
    kwargs: dict[str, Any] = {"roots": _roots(data.get("roots"))}
    if "data_dir" in data:
        if not isinstance(data["data_dir"], str) or not data["data_dir"]:
            raise ValueError("data_dir は空でない文字列にしてください")
        kwargs["data_dir"] = Path(data["data_dir"])
    for name, cls in _SECTIONS.items():
        if name in data:
            kwargs[name] = _section(name, cls, data[name])
    return Settings(**kwargs)


def default_settings(roots: list[Root]) -> Settings:
    return Settings(roots=tuple(roots))
