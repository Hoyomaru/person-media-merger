"""`pmm people --calibrate`: how the owner's decisions fall by score, to adjust the two thresholds (numbers only)."""
from __future__ import annotations

import math
import sqlite3

from pmm.config import PeopleSettings

BAND = 0.05
MIN_DECISIONS = 300  # below this no new threshold is suggested
MAX_FALSE_SAME = 0.05  # the suggested proposal line keeps "different" at or under this share above it


def band_of(score: float) -> float:
    return round(math.floor(score / BAND + 1e-9) * BAND, 2)


def _part(rows: list[tuple[float, str]], s: PeopleSettings) -> dict:
    bands: dict[float, dict[str, int]] = {}
    for score, verdict in rows:
        b = bands.setdefault(band_of(score), {"same": 0, "different": 0})
        b[verdict] += 1
    above = [v for sc, v in rows if sc >= s.propose_threshold]
    review = [v for sc, v in rows if s.review_threshold <= sc < s.propose_threshold]
    return {
        "bands": dict(sorted(bands.items())),
        "false_same_rate": above.count("different") / len(above) if above else None,
        "review_band_same_rate": review.count("same") / len(review) if review else None,
    }


def calibrate(conn: sqlite3.Connection, settings: PeopleSettings) -> dict:
    rows = conn.execute(
        "SELECT score, verdict, person_level FROM people_decisions WHERE kind IN ('pair','file') AND score IS NOT NULL"
    ).fetchall()
    folder = [(sc, v) for sc, v, pl in rows if not pl]
    person = [(sc, v) for sc, v, pl in rows if pl]
    out = {"n_decisions": len(rows), "folder": _part(folder, settings), "person": _part(person, settings),
           "suggest_propose": None}
    if len(rows) >= MIN_DECISIONS:
        every = [(sc, v) for sc, v, _ in rows]
        for edge in sorted({band_of(sc) for sc, _ in every}):
            above = [v for sc, v in every if sc >= edge]
            if above and above.count("different") / len(above) <= MAX_FALSE_SAME:
                out["suggest_propose"] = edge
                break
    return out
