"""round 731: an exit reason's HELPED / COST reading must survive removing its 2 biggest moves (replayed on the 7 Dec 2026 VM run: stop_breach_exit COST was 2 exits)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import exit_outcome_dhan as x  # noqa: E402

# the 11 +60m moves of stop_breach_exit in the 1-7 Dec 2026 run (mean +1.07, 5 COST vs 4 HELPED)
STOP_BREACH = [0.13, 0.53, 0.87, -3.05, -0.43, 5.83, -0.82, 0.65, -0.46, 8.67, -0.15]


def _row(reason, m60):
    v = "n/a" if m60 is None else "HELPED" if m60 <= -0.3 else "COST" if m60 >= 0.3 else "FLAT"
    return {"reason": reason, "res": {"m60": m60, "m30": m60, "close": m60, "first": "neither", "verdict": v}}


def test_trimmed_mean_drops_the_extremes_in_the_direction_of_the_mean():
    assert round(x.trimmed_mean(STOP_BREACH), 2) == -0.30        # mean +1.07: the two biggest (8.67, 5.83) go
    assert round(x.trimmed_mean([-3.0, -2.0, -0.1, -0.1, -0.1, -0.1, -0.1]), 2) == -0.10   # mean below zero: the two lowest go
    assert x.trimmed_mean([1.0, 2.0, 3.0, 4.0]) is None           # too few left


def test_a_reading_made_by_two_exits_is_unclear_but_a_broad_one_stays():
    s = {r["reason"]: r for r in x.summarise([_row("stop_breach_exit", v) for v in STOP_BREACH] + [_row("stop_breach_exit", None)] * 2, 8)}
    assert s["stop_breach_exit"]["reading"] == "UNCLEAR" and round(s["stop_breach_exit"]["trim60"], 2) == -0.30
    broad = [0.6, 0.5, 0.7, 0.4, 0.9, 0.5, 0.6, 0.8, 0.5, -0.1]
    s = {r["reason"]: r for r in x.summarise([_row("r", v) for v in broad], 8)}
    assert s["r"]["reading"] == "COST" and s["r"]["trim60"] > 0


def test_reading_without_trim_behaves_as_before_and_render_shows_the_column():
    assert x.reading(10, 2, 7, 0.5, 8) == "COST" and x.reading(10, 7, 2, -0.5, 8) == "HELPED" and x.reading(5, 5, 0, -1, 8) == "few"
    assert x.reading(10, 2, 7, 0.5, 8, -0.1) == "UNCLEAR" and x.reading(10, 7, 2, -0.5, 8, 0.1) == "UNCLEAR"
    rows = [{"day": "2026-12-01", "symbol": "A", "hhmm": "10:00", "reason": "r", "res": {"px0": 100.0, "m15": 0.1, "m30": 0.1, "m60": 0.5, "close": 0.5, "best": 1.0, "worst": -0.1, "first": "neither", "verdict": "COST", "side": "LONG"}}] * 10
    out = x.render(rows, "t", 8)
    assert "trim60" in out and "must stay on the same side of zero" in out


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
