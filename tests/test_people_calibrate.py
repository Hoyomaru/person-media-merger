from __future__ import annotations

import pytest

from pmm.cli import main
from pmm.config import PeopleSettings
from pmm.db import open_db
from pmm.people.calibrate import calibrate
from pmm.people.decisions import record
from tests.people_fixtures import PeopleEnv

NOW = "2026-11-14T10:00:00"
PS = PeopleSettings()


@pytest.fixture
def conn(tmp_path):
    c = open_db(tmp_path / "pmm.sqlite")
    yield c
    c.close()


def decide(conn, n, score, verdict, person_level=False):
    record(conn, kind="pair", a=("r", f"a{n}"), b=("r", f"b{n}"), verdict=verdict, score=score,
           person_level=person_level, now=NOW)


def test_bands_and_rates(conn):
    for n, (s, v) in enumerate([(0.62, "same"), (0.61, "different"), (0.40, "same"), (0.38, "different"),
                                (0.37, "different")]):
        decide(conn, n, s, v)
    r = calibrate(conn, PS)
    folder = r["folder"]
    assert folder["bands"][0.6] == {"same": 1, "different": 1}
    assert folder["bands"][0.35] == {"same": 0, "different": 2}
    assert folder["bands"][0.4] == {"same": 1, "different": 0}
    assert folder["false_same_rate"] == 0.5
    assert folder["review_band_same_rate"] == pytest.approx(1 / 3)
    assert r["n_decisions"] == 5 and r["suggest_propose"] is None


def test_person_level_counted_apart(conn):
    decide(conn, 1, 0.7, "same")
    decide(conn, 2, 0.7, "different", person_level=True)
    r = calibrate(conn, PS)
    assert r["folder"]["bands"][0.7] == {"same": 1, "different": 0}
    assert r["person"]["bands"][0.7] == {"same": 0, "different": 1}


def test_suggest_needs_300(conn):
    for n in range(299):
        decide(conn, n, 0.40 + (n % 40) / 100, "same" if n % 40 >= 15 else "different")
    assert calibrate(conn, PS)["suggest_propose"] is None
    decide(conn, 999, 0.9, "same")
    s = calibrate(conn, PS)["suggest_propose"]
    assert s is not None and 0.5 <= s <= 0.6


def test_stats_and_calibrate_cli_numbers_only(tmp_path, capsys):
    env = PeopleEnv(tmp_path)
    env.add_media("person", "秘密\\a.jpg", faces=[env.vec(1)])
    env.face_store.close()
    roots = "\n".join(f"[[roots]]\nname = '{r.name}'\npath = '{r.path}'\nkind = '{r.kind}'\n" for r in env.settings.roots)
    cfg = tmp_path / "config.toml"
    cfg.write_text(f"data_dir = '{env.settings.data_dir}'\n{roots}", encoding="utf-8")
    env.conn.close()
    assert main(["people", "--config", str(cfg), "--stats"]) == 0
    out = capsys.readouterr().out
    assert "faces=1" in out and "det_score" in out and "秘密" not in out
    assert main(["people", "--config", str(cfg), "--calibrate"]) == 0
    out = capsys.readouterr().out
    assert "300" in out
