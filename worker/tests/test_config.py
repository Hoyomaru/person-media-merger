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


def test_unknown_keys_are_ignored():
    s = config.load({"roots": [{**ROOT, "retreat_base": "x"}], "people": {"cluster_sim": 0.5}, "data_dir": "D:\\x"})
    assert s.roots[0].name == "R"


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
    ],
)
def test_wrong_settings_are_exit_code_4(raw):
    with pytest.raises(WorkerError) as e:
        config.load(raw)
    assert e.value.code == ExitCode.BAD_ARGS and e.value.kind == "config"
