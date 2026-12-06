"""round 728: the HELPED / COST reading needs min_n exits that HAVE a +60m move, not min_n exits in total."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import exit_outcome_dhan as x  # noqa: E402


def _row(reason, m60, verdict):
    return {"reason": reason, "res": {"m60": m60, "m30": m60, "close": m60, "first": "neither", "verdict": verdict}}


def test_late_exits_without_a_60m_move_do_not_make_a_reading():
    rows = [_row("stop_hit", -0.6, "HELPED") for _ in range(2)] + [_row("stop_hit", None, "n/a") for _ in range(6)]
    s = {r["reason"]: r for r in x.summarise(rows, 8)}
    assert s["stop_hit"]["n"] == 8 and s["stop_hit"]["n60"] == 2 and s["stop_hit"]["reading"] == "few"     # was HELPED on 2 real moves


def test_enough_priced_exits_still_read():
    rows = [_row("stop_hit", -0.6, "HELPED") for _ in range(7)] + [_row("stop_hit", 0.5, "COST") for _ in range(1)] + [_row("stop_hit", None, "n/a")]
    s = {r["reason"]: r for r in x.summarise(rows, 8)}
    assert s["stop_hit"]["n"] == 9 and s["stop_hit"]["n60"] == 8 and s["stop_hit"]["reading"] == "HELPED"
    assert s["ALL"]["n60"] == 8


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
