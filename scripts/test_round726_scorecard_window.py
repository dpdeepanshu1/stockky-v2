"""round 726: gate_scorecard.py window_bounds (IST calendar days) - the function is lifted out of the script source, the script itself needs the service container."""
from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path

SRC = (Path(__file__).resolve().parent / "gate_scorecard.py").read_text()


def _fn():
    tree = ast.parse(SRC)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "window_bounds")
    ns = {"datetime": datetime, "timedelta": __import__("datetime").timedelta}
    exec(compile(ast.Module([node], []), "w", "exec"), ns)
    return ns["window_bounds"]


NOW = datetime(2026, 12, 6, 5, 50)      # Sun 06 Dec 11:20 IST


def test_without_from_day_it_is_the_old_days_back_from_now():
    w = _fn()
    since, until, n = w("", "", 5, NOW)
    assert since == datetime(2026, 12, 1, 5, 50) and until is None and n == 5


def test_from_and_to_day_are_whole_ist_days():
    w = _fn()
    since, until, n = w("2026-11-26", "2026-12-04", 5, NOW)
    assert since == datetime(2026, 11, 25, 18, 30)       # 00:00 IST 26 Nov
    assert until == datetime(2026, 12, 4, 18, 30)        # 00:00 IST 5 Dec
    assert n == 9


def test_from_day_alone_runs_to_now_and_counts_today():
    w = _fn()
    since, until, n = w("2026-12-04", "", 5, NOW)
    assert until is None and since == datetime(2026, 12, 3, 18, 30) and n == 3        # Fri, Sat, Sun


def test_the_script_uses_the_window_for_both_bounds_and_the_label():
    assert "created_at < until" in SRC and "sc.render(res, label_days" in SRC


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
