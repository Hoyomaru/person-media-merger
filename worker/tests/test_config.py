"""The worker's reading of pmm.toml (made-up settings only)."""

import pytest

from pmm_worker import config
from pmm_worker.errors import ExitCode, WorkerError

ROOT = {"name": "R", "path": "C:\\pmm-test\\r", "kind": "person"}


def test_defaults_come_from_the_shared_file():
    s = config.load({"roots": [ROOT]})
    d = config.defaults()
    assert s.video_fp_points == tuple(d["analysis"]["video_fp_points"])
    assert s.video_fp_chunk_bytes == d["analysis"]["video_fp_chunk_bytes"]
    assert ".jpg" in s.image_exts and ".mp4" in s.video_exts and ".srt" in s.sidecar_exts
    # the retreat folders are never scanned
    assert {"_フレーム切り抜き退避", "_ごみファイル退避", "_重複退避"} <= set(s.exclude_dirnames)
    assert s.roots == (config.Root("R", "C:\\pmm-test\\r", "person"),)


def test_models_are_in_data_dir_unless_the_settings_say_where(tmp_path):
    # probe reads them before any root is set up: no [[roots]] needed
    m = config.load_models({})
    assert m == config.Models("", False) and m.path(tmp_path) == tmp_path / "models"
    m = config.load_models({"analysis": {"models_dir": "D:\\pmm-models", "use_fp16": True}})
    assert m.path(tmp_path) == config.Path("D:\\pmm-models") and m.use_fp16
    assert config.load_models({"analysis": {"models_dir": "\\\\srv\\share\\m"}}).dir == "\\\\srv\\share\\m"
    assert config.load({"roots": [ROOT]}).models == config.Models("", False)


def test_analysis_settings_default_to_config_defaults():
    a = config.load({"roots": [ROOT]}).analysis
    assert a == config.Analysis(5.0, 120, 8, 10, 2)
    a = config.load({"roots": [ROOT], "analysis": {"decode_workers": 0, "frame_interval_s": 2}}).analysis
    assert (a.decode_workers, a.frame_interval_s) == (0, 2.0)


def test_unknown_keys_are_ignored():
    s = config.load({"roots": [{**ROOT, "retreat_base": "x"}], "people": {"not_read": 5}, "data_dir": "D:\\x"})
    assert s.roots[0].name == "R"


def test_faces_and_people_default_to_config_defaults():
    s = config.load({"roots": [ROOT]})
    assert s.faces == config.Faces(0.6, 48.0, 60.0, 0.0)
    assert s.people == config.People(0.45, 0.3, 0.7, 3, 8, 50, 10, 0.50, 0.35)
    s = config.load({"roots": [ROOT], "people": {"cluster_majority": 1, "min_faced_files": 1}})
    assert (s.people.cluster_majority, s.people.min_faced_files) == (1.0, 1)
    s = config.load({"roots": [ROOT], "people": {"knn_k": 5, "propose_threshold": 0.4, "review_threshold": 0.4}})
    assert (s.people.knn_k, s.people.propose_threshold, s.people.review_threshold) == (5, 0.4, 0.4)


def test_framegrab_defaults_to_config_defaults():
    s = config.load({"roots": [ROOT]})
    assert s.framegrab == config.Framegrab(5, 0.5, 30, 0.9, 1.25, True)
    s = config.load({"roots": [ROOT], "framegrab": {"coarse_min_sim": 0.7, "gpu_search": False, "not_grab_scale": 1}})
    assert (s.framegrab.coarse_min_sim, s.framegrab.gpu_search, s.framegrab.not_grab_scale) == (0.7, False, 1.0)


def test_values_given_override_the_defaults():
    s = config.load(
        {
            "roots": [ROOT],
            "media": {"image_exts": [".JPG"]},
            "scan": {"exclude_dirnames": ["skip"]},
            "analysis": {"video_fp_points": [0, 1], "video_fp_chunk_bytes": 10},
        }
    )
    assert s.image_exts == {".jpg"} and s.video_fp_points == (0.0, 1.0) and s.video_fp_chunk_bytes == 10
    assert s.exclude_dirnames[0] == "skip" and "_ごみファイル退避" in s.exclude_dirnames


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"roots": []},
        {"roots": [{**ROOT, "kind": "other"}]},
        {"roots": [{**ROOT, "name": ""}]},
        {"roots": [ROOT, {**ROOT, "name": "r", "path": "C:\\pmm-test\\other"}]},
        {"roots": [ROOT, {**ROOT, "name": "S", "path": "C:\\PMM-test\\r\\inside"}]},
        {"roots": [ROOT], "analysis": {"video_fp_points": []}},
        {"roots": [ROOT], "analysis": {"video_fp_points": [1.5]}},
        {"roots": [ROOT], "analysis": {"video_fp_points": [True]}},
        {"roots": [ROOT], "analysis": {"video_fp_chunk_bytes": 0}},
        {"roots": [ROOT], "analysis": "x"},
        {"roots": [ROOT], "media": {"image_exts": ["jpg"]}},
        {"roots": [ROOT], "scan": {"exclude_dirnames": "x"}},
        {"roots": [ROOT], "move": {"retreat_junk_dirname": ""}},
        {"roots": [ROOT], "analysis": {"models_dir": "models"}},
        {"roots": [ROOT], "analysis": {"models_dir": "\\\\srv"}},
        {"roots": [ROOT], "analysis": {"models_dir": 1}},
        {"roots": [ROOT], "analysis": {"use_fp16": 1}},
        {"roots": [ROOT], "analysis": {"frame_interval_s": 0}},
        {"roots": [ROOT], "analysis": {"frame_interval_s": True}},
        {"roots": [ROOT], "analysis": {"max_frames_per_video": 0}},
        {"roots": [ROOT], "analysis": {"io_threads": 0}},
        {"roots": [ROOT], "analysis": {"decode_workers": -1}},
        {"roots": [ROOT], "analysis": {"gpu_threads": 1.5}},
        {"roots": [ROOT], "faces": {"min_det_score": 1.5}},
        {"roots": [ROOT], "faces": {"min_face_px": -1}},
        {"roots": [ROOT], "faces": {"max_abs_yaw": "60"}},
        {"roots": [ROOT], "people": {"cluster_sim": -2}},
        {"roots": [ROOT], "people": {"multi_share": float("nan")}},
        {"roots": [ROOT], "people": {"cluster_majority": True}},
        {"roots": [ROOT], "people": {"min_faced_files": 0}},
        {"roots": [ROOT], "people": {"reps_per_person": 0}},
        {"roots": [ROOT], "people": {"knn_k": 2.5}},
        {"roots": [ROOT], "people": {"partners_per_person": 0}},
        {"roots": [ROOT], "people": {"propose_threshold": 1.5}},
        {"roots": [ROOT], "people": {"review_threshold": float("nan")}},
        {"roots": [ROOT], "people": {"propose_threshold": 0.3, "review_threshold": 0.4}},
        {"roots": [ROOT], "framegrab": {"coarse_top_k": 0}},
        {"roots": [ROOT], "framegrab": {"coarse_min_sim": 1.5}},
        {"roots": [ROOT], "framegrab": {"fine_min_inliers": 3}},
        {"roots": [ROOT], "framegrab": {"fine_min_ncc": float("nan")}},
        {"roots": [ROOT], "framegrab": {"not_grab_scale": 0.9}},
        {"roots": [ROOT], "framegrab": {"gpu_search": 1}},
        {"roots": [ROOT], "framegrab": "x"},
    ],
)
def test_wrong_settings_are_exit_code_4(raw):
    with pytest.raises(WorkerError) as e:
        config.load(raw)
    assert e.value.code == ExitCode.BAD_ARGS and e.value.kind == "config"
