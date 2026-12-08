from __future__ import annotations

from pathlib import Path

import pytest

from pmm.config import Root, default_settings, load_settings

ROOTS_ONLY = r"""
[[roots]]
name = "人物"
path = '\\server\share\人物'
kind = "person"
"""


def write_toml(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(text, encoding="utf-8")
    return p


def test_defaults_match_spec(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY))
    assert s.analysis.frame_interval_s == 5.0 and s.analysis.max_frames_per_video == 120
    assert s.analysis.video_fp_points == (0.0, 0.25, 0.5, 0.75, 1.0)
    assert s.analysis.video_fp_chunk_bytes == 262144
    assert (s.analysis.io_threads, s.analysis.decode_workers, s.analysis.gpu_threads) == (8, 10, 2)
    assert s.analysis.use_fp16 is False
    assert (s.folder.cluster_majority, s.folder.single_person_ratio, s.folder.min_faced_files) == (0.7, 0.9, 3)
    assert s.folder.prior_min_majority == 0.6
    assert (s.faces.reps_per_person_per_video, s.faces.main_image_area_ratio, s.faces.main_video_presence) == (5, 0.5, 0.3)
    assert (s.dup.image_phash_max_distance, s.dup.video_phash_max_distance) == (8, 10)
    assert (s.dup.video_time_tolerance_s, s.dup.video_match_ratio, s.dup.full_duration_ratio, s.dup.partial_min_frames) == (3.0, 0.8, 0.9, 10)
    assert (s.framegrab.coarse_top_k, s.framegrab.coarse_min_sim) == (5, 0.5)
    assert (s.framegrab.fine_min_inliers, s.framegrab.fine_min_ncc, s.framegrab.not_grab_scale) == (30, 0.9, 1.25)
    assert s.snapshot.max_age_minutes == 60 and s.move.db_backups_keep == 10
    assert (s.move.retreat_dup_dirname, s.move.retreat_framegrab_dirname) == ("_重複退避", "_フレーム切り抜き退避")
    assert s.web.port == 8765
    assert str(s.data_dir) == r"D:\Tools\person-media-merger-data"
    assert s.models_dir == s.data_dir / "models"
    assert ".jpg" in s.media.image_exts and ".m2ts" in s.media.video_exts and ".json" in s.media.sidecar_exts
    assert "$RECYCLE.BIN" in s.scan.exclude_dirnames and "_重複退避" in s.scan.exclude_dirnames


def test_snapshot_section_optional(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY))
    assert (s.snapshot.host, s.snapshot.api_key_file, s.snapshot.ca_file) == ("", "", "")
    assert s.snapshot.datasets == ()


def test_overrides_and_data_dir(tmp_path):
    text = f"data_dir = '{tmp_path}'\n" + ROOTS_ONLY + """
[analysis]
frame_interval_s = 2
video_fp_points = [0.0, 0.5]
[media]
image_exts = [".JPG"]
[snapshot]
host = "nas"
datasets = ["tank/media"]
"""
    s = load_settings(write_toml(tmp_path, text))
    assert s.data_dir == tmp_path and s.models_dir == tmp_path / "models"
    assert s.analysis.frame_interval_s == 2.0 and s.analysis.video_fp_points == (0.0, 0.5)
    assert s.media.image_exts == (".jpg",)
    assert s.snapshot.datasets == ("tank/media",) and s.snapshot.host == "nas"


def test_root_retreat_base_defaults_to_path(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + "retreat_base = '\\\\server\\share'\n"))
    assert s.roots[0].retreat_base == r"\\server\share"
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY))
    assert s.roots == (Root("人物", r"\\server\share\人物", "person", r"\\server\share\人物"),)


def test_unknown_root_kind_rejected(tmp_path):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY.replace('"person"', '"foo"')))


def test_web_host_not_configurable(tmp_path):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + '[web]\nhost = "0.0.0.0"\n'))


@pytest.mark.parametrize(
    "text",
    [
        'bogus = 1\n' + ROOTS_ONLY,
        ROOTS_ONLY + '[analysis]\nnope = 1\n',
        ROOTS_ONLY + '[bogus]\na = 1\n',
        ROOTS_ONLY + '[analysis]\nio_threads = "8"\n',
        ROOTS_ONLY + '[media]\nimage_exts = ["jpg"]\n',
    ],
)
def test_unknown_or_bad_keys_rejected(tmp_path, text):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, text))


def test_roots_required(tmp_path):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, "[web]\nport = 1\n"))


def test_default_settings():
    s = default_settings([Root("a", "C:/a", "genre")])
    assert s.roots[0].retreat_base == "C:/a" and s.web.port == 8765


def test_example_config_loads():
    s = load_settings(Path(__file__).parent.parent / "config.example.toml")
    assert s.roots and s.snapshot.datasets


@pytest.mark.parametrize("port", [0, 80, 1023, 65536])
def test_web_port_out_of_range_rejected(tmp_path, port):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"\n[web]\nport = {port}\n"))


def test_web_port_bounds_accepted(tmp_path):
    for port in (1024, 65535):
        assert load_settings(write_toml(tmp_path, ROOTS_ONLY + f"\n[web]\nport = {port}\n")).web.port == port


def _roots_toml(*roots: tuple[str, str, str]) -> str:
    return "".join(
        f'[[roots]]\nname = "{n}"\npath = \'{p}\'\nkind = "person"\n' + (f"retreat_base = '{rb}'\n" if rb else "")
        for n, p, rb in roots
    )


@pytest.mark.parametrize(
    "roots, message",
    [
        ([("A", r"C:\m\a", ""), ("a", r"C:\m\b", "")], "name .* が重なっています"),
        ([("A", r"C:\m\a", ""), ("B", r"c:\M\A", "")], "同じ場所です"),
        ([("A", r"C:\m\a", ""), ("B", "C:/m/a/", "")], "同じ場所です"),
        ([("A", r"C:\m", ""), ("B", r"C:\m\sub", "")], "重なっています（片方"),
        ([("A", r"\\nas\share\media\sub", ""), ("B", r"\\NAS\share\media", "")], "重なっています（片方"),
        ([("A", r"C:\m\a", r"C:\m\b\retreat"), ("B", r"C:\m\b", "")], "retreat_base が"),
    ],
)
def test_overlapping_or_duplicate_roots_are_rejected(tmp_path, roots, message):
    with pytest.raises(ValueError, match=message):
        load_settings(write_toml(tmp_path, _roots_toml(*roots)))


def test_sibling_roots_with_a_common_prefix_name_are_fine(tmp_path):
    s = load_settings(write_toml(tmp_path, _roots_toml(
        ("A", r"C:\m\media", ""), ("B", r"C:\m\media2", ""), ("C", r"C:\m\other", r"C:\m\other\retreat"),
    )))
    assert len(s.roots) == 3


def test_retreat_dirnames_are_always_excluded_from_scanning(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + '[move]\nretreat_dup_dirname = "_dups"\n'
                                 'retreat_framegrab_dirname = "_grabs"\n'))
    assert {"_dups", "_grabs", "_重複退避", ".zfs"} <= set(s.scan.exclude_dirnames)
    t = load_settings(write_toml(tmp_path, ROOTS_ONLY + '[scan]\nexclude_dirnames = ["foo"]\n'))
    assert set(t.scan.exclude_dirnames) == {"foo", "_重複退避", "_フレーム切り抜き退避"}


def test_shared_retreat_dir(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + "[move]\nretreat_dir = '\\\\server\\share\\保管庫\\倉庫'\n"))
    assert s.move.retreat_dir == r"\\server\share\保管庫\倉庫"
    assert load_settings(write_toml(tmp_path, ROOTS_ONLY)).move.retreat_dir == ""


@pytest.mark.parametrize("where, message", [
    (r"Z:\保管庫\倉庫", "同じ共有"),  # a mapped drive and \\server\share are different places to Windows
    (r"\\server\other\倉庫", "同じ共有"),
    (r"\\server\share\人物\倉庫", "の中にあります。外に"),
    (r"保管庫\倉庫", "完全なパス"),
])
def test_shared_retreat_dir_must_be_on_the_roots_share(tmp_path, where, message):
    with pytest.raises(ValueError, match=message):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"[move]\nretreat_dir = '{where}'\n"))


def test_people_defaults():
    p = default_settings([Root("r", "C:/r", "person")]).people
    assert (p.min_det_score, p.min_face_px, p.max_abs_yaw, p.min_blur) == (0.6, 48, 60.0, 0.0)
    assert (p.reps_per_folder, p.knn_k, p.partners_per_folder) == (8, 50, 10)
    assert (p.propose_threshold, p.review_threshold, p.cluster_sim) == (0.50, 0.35, 0.45)
    assert (p.multi_share, p.max_faces_per_folder) == (0.3, 3000)


def test_people_section_is_read(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + "[people]\npropose_threshold = 0.55\n"))
    assert s.people.propose_threshold == 0.55
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + "[people]\nno_such_key = 1\n"))


def test_pre_defaults_and_section(tmp_path):
    p = default_settings([Root("r", "C:/r", "person")]).pre
    assert (p.group_sim, p.join_sim, p.max_group, p.faceless_share, p.scene_check) == (0.45, 0.60, 2000, 0.6, 0.8)
    assert (p.match_top, p.ask_join, p.ask_max_tiles) == (3, 0.55, 60)
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + "[pre]\njoin_sim = 0.55\n"))
    assert s.pre.join_sim == 0.55
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + "[pre]\nno_such_key = 1\n"))


def test_people_target_defaults():
    p = default_settings([Root("r", "C:/r", "person")]).people
    assert (p.target_dir, p.genre_unsorted) == ("", "未分類")


TARGET = r"\\server\share\保管庫\人物"


@pytest.mark.parametrize("where, message", [
    (r"\\server\other\新", "同じ共有"),
    (r"\\server\share\人物\新", "の中にあります。外に"),
    (r"新\構成", "完全なパス"),
])
def test_target_dir_checked_like_retreat_dir(tmp_path, where, message):
    with pytest.raises(ValueError, match=message):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"[people]\ntarget_dir = '{where}'\n"))


def test_target_dir_becomes_a_root(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + f"[people]\ntarget_dir = '{TARGET}'\n"))
    new = [r for r in s.roots if r.path == TARGET]
    assert len(new) == 1 and new[0].kind == "person" and new[0].name not in ("", "人物")  # 人物 is taken in ROOTS_ONLY
    assert len(s.roots) == 2


def test_existing_root_for_target_dir_is_reused(tmp_path):
    text = ROOTS_ONLY + f"[[roots]]\nname = '新構成'\npath = '{TARGET}'\nkind = 'person'\n"
    s = load_settings(write_toml(tmp_path, text + f"[people]\ntarget_dir = '{TARGET}'\n"))
    assert [r.name for r in s.roots] == ["人物", "新構成"]


def test_target_root_name_is_jinbutsu_when_free(tmp_path):
    text = "[[roots]]\nname = 'Pre'\npath = '" + r"\\server\share\Pre" + "'\nkind = 'unsorted'\n"
    s = load_settings(write_toml(tmp_path, text + f"[people]\ntarget_dir = '{TARGET}'\n"))
    assert [r.name for r in s.roots] == ["Pre", "人物"]


def test_search_defaults(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY))
    assert (s.search.max_upload_bytes, s.search.idle_unload_s, s.search.top_k, s.search.use_gpu) == (
        2147483648, 600, 20, True)


def test_tags_defaults(tmp_path):
    t = load_settings(write_toml(tmp_path, ROOTS_ONLY)).tags
    assert (t.model, t.vocab_file, t.threshold, t.look_reps, t.look_common) == ("siglip2", "", 0.1, 5, 0.6)
    assert (t.scene_min_share, t.scene_video_cells, t.name_tags, t.use_gpu) == (0.3, 3, 2, True)


@pytest.mark.parametrize("line", [
    "look_common = 0", "look_common = 1.5", "scene_video_cells = 10", "scene_video_cells = 0", "look_reps = 0",
    "scene_min_share = 0", "name_tags = 7", "name_tags = -1", "threshold = 0", "threshold = 1",
])
def test_tags_out_of_range_is_config_error(tmp_path, line):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"[tags]\n{line}\n"))


def test_scene_settings_defaults_and_checks(tmp_path):
    from pmm.config import PreSettings, SceneSettings
    s = SceneSettings()
    assert (s.auto, s.ask, s.check) == (0.95, 0.90, 0.93)
    assert PreSettings().scene_check == 0.8
    with pytest.raises(ValueError):
        SceneSettings(ask=0.96, auto=0.95)
    with pytest.raises(ValueError):
        SceneSettings(ask=0.95, check=0.92)
    with pytest.raises(ValueError):
        SceneSettings(ask=0.0)
    with pytest.raises(ValueError, match="0.8"):  # a floor: below it the kept pairs grow out of hand
        SceneSettings(ask=0.79)
    assert SceneSettings(ask=0.8).ask == 0.8
    assert load_settings(write_toml(tmp_path, ROOTS_ONLY + "\n[scene]\nauto = 2.0\n")).scene.auto == 2.0


def test_lookup_defaults(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY))
    assert (s.lookup.high, s.lookup.mid, s.lookup.folder_share) == (0.70, 0.60, 0.3)


def test_lookup_mid_above_high_rejected(tmp_path):
    with pytest.raises(ValueError):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + "[lookup]\nhigh = 0.5\nmid = 0.6\n"))


@pytest.mark.parametrize("section, line", [
    ("analysis", "max_frames_per_video = 0"),  # duration / 0: every video became a lasting analysis error
    ("analysis", "frame_interval_s = 0"),
    ("analysis", "frame_interval_s = -5.0"),
    ("analysis", "video_fp_points = []"),  # every video of one size had the same fingerprint
    ("analysis", "video_fp_points = [0.0, 1.5]"),
    ("analysis", "video_fp_chunk_bytes = 0"),
    ("analysis", "io_threads = 0"),
    ("analysis", "gpu_threads = 0"),
    ("move", "db_backups_keep = 0"),  # used to fail only when a move batch ran
])
def test_values_that_cannot_work_are_rejected_when_loading(tmp_path, section, line):
    with pytest.raises(ValueError, match=line.split(" = ")[0]):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"\n[{section}]\n{line}\n"))


def test_zero_decode_workers_is_allowed(tmp_path):  # 0: decode on the main process (tests, small machines)
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + "\n[analysis]\ndecode_workers = 0\n"))
    assert s.analysis.decode_workers == 0


@pytest.mark.parametrize("section, line", [
    ("folder", "min_faced_files = 0"),
    ("folder", "cluster_majority = 1.5"),
    ("faces", "reps_per_person_per_video = 0"),
    ("faces", "main_video_presence = -0.1"),
    ("people", "knn_k = 0"),
    ("people", "multi_share = 2.0"),
    ("people", "cluster_sim = 1.2"),  # a similarity: -1 to 1
    ("pre", "match_top = 0"),
    ("pre", "faceless_share = 1.1"),
    ("pre", "join_sim = -1.5"),
    ("dup", "video_match_ratio = 80.0"),  # a share, not a percentage
    ("framegrab", "coarse_top_k = 0"),
    ("framegrab", "fine_min_ncc = 1.5"),
    ("search", "top_k = 0"),
    ("search", "max_upload_bytes = 0"),
])
def test_counts_shares_and_similarities_out_of_range_are_rejected(tmp_path, section, line):
    with pytest.raises(ValueError, match=line.split(" = ")[0]):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"\n[{section}]\n{line}\n"))


def test_a_similarity_may_be_negative(tmp_path):  # -1: every group joins (tests use it)
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + "\n[pre]\nask_join = -1.0\n"))
    assert s.pre.ask_join == -1.0


def test_review_threshold_above_propose_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="review_threshold"):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + "\n[people]\npropose_threshold = 0.3\nreview_threshold = 0.4\n"))


@pytest.mark.parametrize("name", ["cover.jpg", "Cover.JPG", "clip.mp4", "movie.srt", "x.jpg.", "notes.txt"])
def test_junk_names_never_name_a_photo_video_or_sidecar(tmp_path, name):
    """The cleanup removes these files: "cover.jpg" would have gone with its folder, unrecorded."""
    with pytest.raises(ValueError, match="junk_names"):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f'\n[cleanup]\njunk_names = ["Thumbs.db", "{name}"]\n'))


def test_junk_names_follow_the_media_extensions(tmp_path):
    s = load_settings(write_toml(tmp_path, ROOTS_ONLY + '\n[media]\nsidecar_exts = [".srt"]\n'
                                 '\n[cleanup]\njunk_names = ["notes.txt"]\n'))
    assert s.cleanup.junk_names == ("notes.txt",)


@pytest.mark.parametrize("line, message", [
    ('retreat_dup_dirname = ""', "retreat_dup_dirname"),
    ('retreat_dup_dirname = ".."', "retreat_dup_dirname"),
    ('retreat_dup_dirname = "."', "retreat_dup_dirname"),
    ("retreat_framegrab_dirname = 'a\\b'", "retreat_framegrab_dirname"),  # a TOML literal string: a\b
    ('retreat_framegrab_dirname = "a/b"', "retreat_framegrab_dirname"),
    ('retreat_framegrab_dirname = "_重複退避"', "別の名前"),
    ('retreat_framegrab_dirname = "_重複退避 "', "retreat_framegrab_dirname"),  # Windows drops the trailing space
])
def test_retreat_dirnames_must_be_one_folder_name_each(tmp_path, line, message):
    with pytest.raises(ValueError, match=message):
        load_settings(write_toml(tmp_path, ROOTS_ONLY + f"\n[move]\n{line}\n"))


@pytest.mark.parametrize("path", ["人物", r"share\人物", r"\人物", "C:人物"])
def test_root_paths_must_be_full(path):
    with pytest.raises(ValueError, match="完全なパス"):
        Root("人物", path, "person")
    with pytest.raises(ValueError, match="retreat_base"):
        Root("人物", r"\\server\share\人物", "person", path)


@pytest.mark.parametrize("path", [r"\\server\share\人物", r"C:\人物", "c:/人物"])
def test_full_root_paths_are_accepted(path):
    assert Root("人物", path, "person").retreat_base == path
