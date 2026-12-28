"""The common shape of a run (design doc 4.2): JSON Lines only on stdout, the exit codes, cancelling and the locks.
Every stdout line is checked against schema/worker_protocol.json (conftest.parse_lines)."""

import json
import sqlite3
import subprocess
import sys

import pytest

from conftest import parse_lines, run_worker, worker_cmd
from pmm_worker import db, locks


def runs(data_dir) -> list[tuple]:
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    try:
        return conn.execute(
            "SELECT id, command, status, finished_at IS NOT NULL, summary_json FROM worker_runs"
        ).fetchall()
    finally:
        conn.close()


def test_the_command_line_starts_without_the_heavy_packages():
    """Every command starts by importing cli: what only some of them need is imported there (NumPy, OpenCV and PyAV
    take 0.2 s, more than the rest of the start)."""
    code = "import sys, pmm_worker.cli; print(sorted({'av', 'cv2', 'numpy', 'PIL', 'scipy'} & set(sys.modules)))"
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert (p.returncode, p.stdout.strip()) == (0, "[]"), p.stderr


def test_ping_runs_from_hello_to_bye(protocol, data_dir):
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir, "--steps", "4")
    assert code == 0
    assert [x["t"] for x in lines] == ["hello", "phase", "progress", "progress", "result", "bye"]
    hello = lines[0]
    assert hello["cmd"] == "ping" and hello["schema_version"] == "5" and hello["worker_version"] == "2.0.0"
    # steps 2-3 fall within 200 ms of the first; the last one is forced
    assert [lines[2]["done"], lines[3]["done"]] == [1, 4]
    assert lines[-2]["steps"] == 4
    assert lines[-1]["status"] == "done"
    assert runs(data_dir) == [(hello["run_id"], "ping", "done", 1, json.dumps({"steps": 4}))]


def test_stray_output_goes_to_stderr_not_stdout(protocol, data_dir):
    code, lines, err = run_worker(protocol, "ping", "--data-dir", data_dir, "--noise")
    assert code == 0  # parse_lines already proved stdout is JSON Lines only
    assert "noise from print()" in err
    assert "noise from fd 1" in err
    assert lines[-1]["t"] == "bye"


def test_unexpected_exception_is_exit_1_with_an_error_line(protocol, data_dir):
    code, lines, err = run_worker(protocol, "ping", "--data-dir", data_dir, "--fail", "internal")
    assert code == 1
    assert [x["t"] for x in lines[-2:]] == ["error", "bye"]
    assert lines[-2]["kind"] == "internal" and "RuntimeError" in lines[-2]["detail"]
    assert lines[-1]["status"] == "failed"
    assert "Traceback" in err
    assert runs(data_dir)[0][2:4] == ("failed", 1)


def test_gpu_failure_is_exit_2_aborted(protocol, data_dir):
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir, "--fail", "gpu")
    assert code == 2
    assert lines[-2]["kind"] == "gpu" and lines[-2]["code"] == 2
    assert lines[-1]["status"] == "aborted"
    assert runs(data_dir)[0][2] == "aborted"


def test_a_full_disk_is_exit_7(protocol, data_dir):
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir, "--fail", "disk")
    assert code == 7
    assert lines[-2]["kind"] == "disk" and "空き" in lines[-2]["message"]
    assert lines[-1]["status"] == "failed" and runs(data_dir)[0][2] == "failed"


def test_cancel_on_stdin_is_exit_3(protocol, data_dir):
    p = subprocess.Popen(
        worker_cmd("ping", "--data-dir", data_dir, "--steps", "1000", "--step-ms", "20"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert p.stdout is not None and p.stdin is not None
    seen = []
    for raw in p.stdout:  # wait until it is working, then cancel
        seen.append(raw)
        if json.loads(raw)["t"] == "progress":
            break
    p.stdin.write(b'{"t":"cancel"}\n')
    p.stdin.flush()
    out, err = p.communicate(timeout=30)
    lines = parse_lines(b"".join(seen) + out, protocol)
    assert p.returncode == 3, err
    assert lines[-1] == {**lines[-1], "t": "bye", "status": "cancelled"}
    assert not any(x["t"] == "error" for x in lines)
    assert lines[-2]["t"] == "progress" and lines[-2]["done"] < 1000
    assert runs(data_dir)[0][2] == "cancelled"


def test_ends_cleanly_while_stdin_stays_open(protocol, data_dir):
    # the app keeps stdin open to be able to cancel; the end must not wait on the cancel watch's read
    p = subprocess.Popen(
        worker_cmd("ping", "--data-dir", data_dir, "--steps", "2"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        code = p.wait(timeout=30)
        assert p.stdout is not None and p.stderr is not None
        out, err = p.stdout.read(), p.stderr.read().decode("utf-8")
    finally:
        if p.stdin is not None:
            p.stdin.close()
    assert code == 0, err
    assert "Fatal Python error" not in err
    assert parse_lines(out, protocol)[-1]["status"] == "done"


def test_folder_stats_ends_while_stdin_stays_open(protocol, tmp_path):
    # folder-stats loads scipy after the cancel watch started; a blocking read on the stdin pipe used to hang that load
    demo = tmp_path / "demo"
    demo.mkdir()
    assert run_worker(protocol, "demo", "--to", demo)[0] == 0
    p = subprocess.Popen(
        worker_cmd("folder-stats", "--data-dir", demo / "data"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        code = p.wait(timeout=60)
        assert p.stdout is not None and p.stderr is not None
        out, err = p.stdout.read(), p.stderr.read().decode("utf-8")
    finally:
        if p.stdin is not None:
            p.stdin.close()
        if p.poll() is None:
            p.kill()
    assert code == 0, err
    assert parse_lines(out, protocol)[-1]["status"] == "done"


def test_wrong_arguments_are_exit_4(protocol, data_dir):
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir, "--steps", "many")
    assert code == 4
    assert [x["t"] for x in lines] == ["error", "bye"]
    assert lines[0]["kind"] == "config"
    code, lines, _ = run_worker(protocol, "no-such-command", "--data-dir", data_dir)
    assert code == 4


def test_missing_data_dir_db_or_config_is_exit_4(protocol, tmp_path, data_dir):
    assert run_worker(protocol, "ping", "--data-dir", tmp_path / "nowhere")[0] == 4
    empty = tmp_path / "empty"
    empty.mkdir()
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", empty)
    assert code == 4 and lines[0]["detail"].startswith("no database")
    assert not (empty / db.DB_NAME).exists()  # opening never makes a database
    code, _, _ = run_worker(protocol, "ping", "--data-dir", data_dir, "--config", tmp_path / "none.toml")
    assert code == 4
    (data_dir / "pmm.toml").write_text("not = [toml", encoding="utf-8")
    assert run_worker(protocol, "ping", "--data-dir", data_dir)[0] == 4
    # Japanese in it, saved as an old Notepad would: in Shift-JIS, which is refused, and in UTF-8 with a BOM
    text = "[[roots]]\nname = '人物別'\n"
    (data_dir / "pmm.toml").write_text(text, encoding="cp932")
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir)
    assert code == 4 and "UTF-8" in lines[-2]["message"]
    (data_dir / "pmm.toml").write_text(text, encoding="utf-8-sig")
    assert run_worker(protocol, "ping", "--data-dir", data_dir)[0] == 0


def test_other_schema_version_is_exit_5(protocol, data_dir):
    conn = sqlite3.connect(data_dir / db.DB_NAME)
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir)
    assert code == 5
    assert [x["t"] for x in lines] == ["error", "bye"]
    assert lines[0]["kind"] == "db" and lines[0]["code"] == 5


def test_not_a_pmm_db_is_exit_5(protocol, tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    sqlite3.connect(d / db.DB_NAME).close()  # an empty SQLite file: no meta table
    assert run_worker(protocol, "ping", "--data-dir", d)[0] == 5


@pytest.mark.skipif(sys.platform != "win32", reason="the app's lock is Windows'")
def test_the_apps_lock_of_the_whole_file_keeps_scan_off(protocol, data_dir):
    """The app holds worker-fs.lock with LockFileEx over the whole range while it moves files (pmm-worker-client's
    lock.rs)."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    lock = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
    lock.argtypes = [wintypes.HANDLE] + [wintypes.DWORD] * 4 + [ctypes.POINTER(Overlapped)]
    with (data_dir / "worker-fs.lock").open("a+b") as f:
        exclusive_now = 3
        whole = 0xFFFFFFFF
        assert lock(msvcrt.get_osfhandle(f.fileno()), exclusive_now, 0, whole, whole, ctypes.byref(Overlapped()))
        code, lines, _ = run_worker(protocol, "scan", "--data-dir", data_dir)
    assert code == 6 and lines[0]["kind"] == "busy"


def test_held_lock_is_exit_6(protocol, data_dir):
    for which in locks.LOCK_FILES:
        with locks.hold(data_dir, which):
            code, lines, _ = run_worker(protocol, "ping", "--data-dir", data_dir, "--lock", which)
        assert code == 6
        assert lines[0]["kind"] == "busy" and lines[0]["code"] == 6
        # free again once the holder lets go
        assert run_worker(protocol, "ping", "--data-dir", data_dir, "--lock", which)[0] == 0
