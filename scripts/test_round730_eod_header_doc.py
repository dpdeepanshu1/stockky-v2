"""round 730: eod_review.sh usage header describes the window the code uses (guards against the header drifting from rounds 724-729)."""
from __future__ import annotations

from pathlib import Path

SRC = (Path(__file__).resolve().parent / "eod_review.sh").read_text()
HEAD = "\n".join(l for l in SRC.splitlines() if l.startswith("#"))


def test_header_names_the_trading_day_window_and_the_partial_day_flag():
    assert "TRADING days" in HEAD and "same" in HEAD and "partial day" in HEAD and "NSE holiday" in HEAD


def test_header_no_longer_claims_calendar_days_back_from_now():
    assert "is the trade window of trades / scorecard / exits" not in HEAD


def test_the_flags_the_header_promises_are_passed():
    for k in ('--as-of "$AS_OF"', '--from-day "$START_DAY" --to-day "$DAY"', 'EOD_HHMM', 'EOD_TODAY'):
        assert k in SRC, k


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
