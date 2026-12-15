"""tests/golden (M1 plan 1.5): the worker's copy of the old pmm's naming rules gives the old pmm's answers.
The files are written by scripts/export_golden.py (the old pmm's environment); check.ps1 runs it with --check."""

import json
from pathlib import Path
from typing import Any

import pytest
from pmm_worker.fs.naming import MAX_NAME_BYTES, name_key, pick_free_name_keys

GOLDEN = Path(__file__).resolve().parents[2] / "tests" / "golden"
FILES = ("name_key.json", "numbering.json", "path_root.json", "judge.json")


def load(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text(encoding="ascii"))


@pytest.mark.parametrize("name", FILES)
def test_golden_files_are_ascii_and_have_cases(name):
    data = load(name)
    assert data["cases"]
    assert "export_golden.py" in data["about"]


def test_name_key_matches_the_old_pmm():
    for case in load("name_key.json")["cases"]:
        assert name_key(case["in"]) == case["out"], ascii(case["in"])


def test_numbering_matches_the_old_pmm():
    data = load("numbering.json")
    assert data["max_name_bytes"] == MAX_NAME_BYTES
    for case in data["cases"]:
        taken = {name_key(t) for t in case["taken"]}
        assert pick_free_name_keys(case["name"], taken, case["limit"]) == case["out"], ascii(case["name"])


def test_the_inputs_hold_the_hard_names():
    """Japanese, emoji, combining characters and names close to 255 bytes, as the plan asks."""
    names = [c["in"] for c in load("name_key.json")["cases"]] + [c["name"] for c in load("numbering.json")["cases"]]
    assert any("゙" in n for n in names)  # a combining mark
    assert any(any(ord(ch) > 0xFFFF for ch in n) for n in names)  # an emoji (outside the BMP)
    assert any("花子" in n for n in names)
    assert any(len(n.encode()) == MAX_NAME_BYTES for n in names)
    assert any(len(n.encode()) > MAX_NAME_BYTES for n in names)
