"""The JSON Lines writer against schema/worker_protocol.json."""

import io
import json

import pytest

from pmm_worker.protocol import Emitter


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def lines_of(buf: io.BytesIO) -> list[dict]:
    return [json.loads(raw) for raw in buf.getvalue().decode("utf-8").splitlines()]


def test_every_kind_of_line_matches_the_schema(protocol):
    buf = io.BytesIO()
    emit = Emitter(buf, check=protocol.validate)
    emit.hello(cmd="ping", run_id=1, worker_version="2.0.0", schema_version="1")
    emit.phase("load_models", "モデルを読み込み中", None)
    emit.phase("analyze", "解析", 1830)
    emit.progress("analyze", 120, 1830, rate=14.2, eta_s=120, counts={"ok": 118, "error": 1, "retry": 1})
    emit.item("error", "デコードできません", file_id=9012, path="\\\\nas\\a\\😀 é.mp4", retry=False)
    emit.item("warn", "警告だけ")
    emit.result({"done": 1825, "errors": 3, "folders": {"new": 1, "gone": 0}})
    emit.error(code=1, kind="internal", message="想定外", detail="RuntimeError: x")
    emit.bye("failed", 131.5)
    lines = lines_of(buf)
    assert [x["t"] for x in lines] == ["hello", "phase", "phase", "progress", "item", "item", "result", "error", "bye"]
    for line in lines:
        protocol.validate(line)
        assert line["v"] == 1
    # UTF-8 as it is, not \u escapes; one object per line
    raw = buf.getvalue().decode("utf-8")
    assert "😀" in raw and "解析" in raw
    assert raw.count("\n") == len(lines)


def test_progress_is_thinned_to_every_200ms():
    clock = FakeClock()
    buf = io.BytesIO()
    emit = Emitter(buf, clock=clock)
    emit.phase("p", "段階", 10)
    assert emit.progress("p", 1, 10)  # the first of a phase always goes out
    clock.now += 0.15
    assert not emit.progress("p", 2, 10)
    clock.now += 0.1
    assert emit.progress("p", 3, 10)
    clock.now += 0.01
    assert emit.progress("p", 10, 10, force=True)  # the last one
    emit.phase("q", "次", None)
    assert emit.progress("q", 1, None)  # a new phase starts over
    assert [x.get("done") for x in lines_of(buf)] == [None, 1, 3, 10, None, 1]


@pytest.mark.parametrize(
    "line",
    [
        {"v": 1, "t": "nope", "ts": "2026-12-15T10:00:00.000"},
        {"v": 2, "t": "bye", "ts": "2026-12-15T10:00:00.000", "status": "done", "elapsed_s": 1},
        {"v": 1, "t": "bye", "ts": "2026-12-15T10:00:00", "status": "done", "elapsed_s": 1},
        {"v": 1, "t": "bye", "ts": "2026-12-15T10:00:00.000", "status": "ok", "elapsed_s": 1},
        {"v": 1, "t": "phase", "ts": "2026-12-15T10:00:00.000", "id": "a", "label": "x"},
        {"v": 1, "t": "error", "ts": "2026-12-15T10:00:00.000", "code": 3, "kind": "db", "message": "x", "detail": ""},
        {"v": 1, "t": "progress", "ts": "2026-12-15T10:00:00.000", "phase": "a", "done": 1, "total": 2, "x": 1},
    ],
)
def test_schema_rejects_bad_lines(protocol, line):
    assert list(protocol.iter_errors(line))


def test_nan_is_refused():
    with pytest.raises(ValueError):
        Emitter(io.BytesIO()).progress("p", 1, 2, rate=float("nan"))
