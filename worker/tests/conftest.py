"""Helpers for the worker tests. Only made-up data in tmp_path: no real settings, DB or media."""

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from pmm_worker import db
from pmm_worker.protocol import Emitter

REPO = Path(__file__).resolve().parents[2]
PROTOCOL = REPO / "schema" / "worker_protocol.json"

if "PYTEST_XDIST_WORKER" in os.environ:
    # The processes share the cores: one thread each for OpenCV too, whose threads cost twice the CPU for little time
    # saved. scripts/check.ps1 does the same for the other libraries by environment variables, which OpenCV ignores.
    import cv2

    cv2.setNumThreads(1)


@pytest.fixture(scope="session")
def protocol() -> Draft202012Validator:
    schema = json.loads(PROTOCOL.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    d = tmp_path / "data"
    d.mkdir()
    db.create_db(d / db.DB_NAME).close()
    return d


class Lines:
    """An Emitter on memory that checks every line against the protocol schema and keeps them."""

    def __init__(self, protocol: Draft202012Validator):
        self.lines: list[dict[str, Any]] = []
        self._protocol = protocol
        self.emit = Emitter(io.BytesIO(), check=self._keep)

    def _keep(self, line: dict[str, Any]) -> None:
        errors = [e.message for e in self._protocol.iter_errors(line)]
        assert not errors, (line, errors)
        self.lines.append(line)

    def items(self, level: str | None = None) -> list[dict[str, Any]]:
        return [x for x in self.lines if x["t"] == "item" and (level is None or x["level"] == level)]


@pytest.fixture
def out(protocol: Draft202012Validator) -> Lines:
    return Lines(protocol)


def parse_lines(stdout: bytes, protocol: Draft202012Validator) -> list[dict[str, Any]]:
    """Every stdout line must be one JSON object that the protocol schema accepts."""
    text = stdout.decode("utf-8")
    assert text == "" or text.endswith("\n"), text
    lines = []
    for raw in text.splitlines():
        line = json.loads(raw)
        errors = [e.message for e in protocol.iter_errors(line)]
        assert not errors, (raw, errors)
        lines.append(line)
    return lines


def worker_cmd(*args: str | Path) -> list[str]:
    return [sys.executable, "-m", "pmm_worker", *map(str, args)]


def run_worker(protocol: Draft202012Validator, *args: str | Path) -> tuple[int, list[dict[str, Any]], str]:
    p = subprocess.run(worker_cmd(*args), stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    return p.returncode, parse_lines(p.stdout, protocol), p.stderr.decode("utf-8")
