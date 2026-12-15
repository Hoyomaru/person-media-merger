"""Helpers for the worker tests. Only made-up data in tmp_path: no real settings, DB or media."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from pmm_worker import db

REPO = Path(__file__).resolve().parents[2]
PROTOCOL = REPO / "schema" / "worker_protocol.json"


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
