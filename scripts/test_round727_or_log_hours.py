"""round 727: the OR-split docker log window reaches back to the report window's start, also for an --as-of (past day) run."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_trade_report as d  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))


def test_a_run_now_keeps_24h_per_day():
    now = datetime(2026, 12, 4, 16, 0, tzinfo=IST)
    assert d.or_log_hours(0, 5, now - timedelta(days=5), now) == 121


def test_a_catch_up_run_for_a_past_day_reaches_back_to_the_cutoff():
    real_now = datetime(2026, 12, 6, 11, 0, tzinfo=IST)                   # Sunday
    asof = datetime(2026, 12, 4, 23, 59, 59, tzinfo=IST)                  # Friday's review
    cutoff = asof - timedelta(days=5)                                     # Sun 29 Nov 23:59
    h = d.or_log_hours(0, 5, cutoff, real_now)
    assert h >= (real_now - cutoff).total_seconds() / 3600 and h > 5 * 24         # the old 120 h would have started Tue 1 Dec 11:00
    assert h == 156                                                                # 6 d 11 h from Sun 29 Nov 23:59 to Sun 6 Dec 11:00, +1


def test_or_hours_flag_wins_and_days_floor_holds():
    now = datetime(2026, 12, 4, 16, 0, tzinfo=IST)
    assert d.or_log_hours(36, 5, now - timedelta(days=5), now) == 36
    assert d.or_log_hours(0, 3, now - timedelta(hours=2), now) == 72


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
