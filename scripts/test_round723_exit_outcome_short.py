"""round 723 (E743): exit_outcome_dhan / exit_outcome_report read a SHORT position from its own side (a falling price after the exit is + for a short). Plain asserts or pytest."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_trade_report as d  # noqa: E402
import exit_outcome_dhan as x  # noqa: E402
import exit_outcome_report as rep  # noqa: E402


def _candles(closes, day="2026-12-04"):
    return [{"date": f"{day} {(555 + i) // 60:02d}:{(555 + i) % 60:02d}", "open": c, "high": c, "low": c, "close": c} for i, c in enumerate(closes)]


FALLING = _candles([100.0] * 5 + [99.0] * 3 + [98.0] * 80)          # exit minute 09:19 (index 4), then the price falls 2 %
RISING = _candles([100.0] * 5 + [101.0] * 3 + [102.0] * 80)


def test_a_falling_price_after_the_exit_helped_a_long_and_cost_a_short():
    lg, sh = x.outcome_after(FALLING, "09:19", 1.5, 1.0, 0.3, "LONG"), x.outcome_after(FALLING, "09:19", 1.5, 1.0, 0.3, "SHORT")
    assert lg["verdict"] == "HELPED" and lg["m60"] < -1.9 and lg["first"] == "stop" and lg["worst"] < -1.9
    assert sh["verdict"] == "COST" and sh["m60"] > 1.9 and sh["first"] == "target" and sh["best"] > 1.9 and sh["side"] == "SHORT"
    assert abs(lg["m60"] + sh["m60"]) < 1e-9                              # the same candles, the same size, opposite sign


def test_a_rising_price_after_the_exit_cost_a_long_and_helped_a_short():
    lg, sh = x.outcome_after(RISING, "09:19", 1.5, 1.0, 0.3), x.outcome_after(RISING, "09:19", 1.5, 1.0, 0.3, "short")
    assert lg["verdict"] == "COST" and lg["first"] == "target"
    assert sh["verdict"] == "HELPED" and sh["first"] == "stop" and sh["worst"] < -1.9      # the adverse price for a short is the HIGH


def test_short_stop_wins_a_tie_candle_and_uses_the_high_for_the_stop():
    c = _candles([100.0] * 80)
    c[8]["high"], c[8]["low"] = 101.1, 98.4                                # touches +1.1 % up (a short's stop) and -1.6 % down (a short's target)
    assert x.outcome_after(c, "09:19", 1.5, 1.0, 0.3, "SHORT")["first"] == "stop"
    assert x.outcome_after(c, "09:19", 1.5, 1.0, 0.3, "LONG")["first"] == "stop"     # for a long the same candle: the -1.6 % low is its stop, the +1.1 % high no target
    t = _candles([100.0] * 80)
    t[8]["high"] = 101.6
    assert x.outcome_after(t, "09:19", 1.5, 1.0, 0.3, "LONG")["first"] == "target"   # a high of +1.6 % is a long's target and a short's stop
    assert x.outcome_after(t, "09:19", 1.5, 1.0, 0.3, "SHORT")["first"] == "stop"


def test_the_short_marker_round_trips_through_the_token_parser():
    ex, bad = x.parse_exits("2026-12-04:CUB@SHORT:10:10:stop_breach_exit 2026-12-04:KEC:10:38:stagnation_exit:no_followthrough 2026-12-04:ABC@S:09:30:r 2026-12-04:Z@WRONG:09:30:r 2026-12-04:@SHORT:09:30:r")
    assert [(e["symbol"], e["side"]) for e in ex] == [("CUB", "SHORT"), ("KEC", "LONG"), ("ABC", "SHORT")]
    assert ex[0]["reason"] == "stop_breach_exit" and ex[1]["reason"] == "stagnation_exit:no_followthrough"
    assert bad == ["2026-12-04:Z@WRONG:09:30:r", "2026-12-04:@SHORT:09:30:r"]


def test_run_prices_a_long_and_a_short_exit_on_the_same_candles_opposite_ways_and_render_marks_the_short():
    ex, _ = x.parse_exits("2026-12-04:LONGONE:09:19:r 2026-12-04:SHORTONE@SHORT:09:19:r")
    rows = x.run(ex, lambda day, sym: FALLING, 1.5, 1.0, 0.3, 0.0, sleep=lambda t: None)
    by = {r["symbol"]: r["res"] for r in rows}
    assert by["LONGONE"]["verdict"] == "HELPED" and by["SHORTONE"]["verdict"] == "COST"
    txt = x.render(rows, "t", 1)
    assert "SHORTONE (S)" in txt and "LONGONE (S)" not in txt and "holding would have paid" in txt
    s = {r["reason"]: r for r in x.summarise(rows, 1)}
    assert s["r"]["helped"] == 1 and s["r"]["cost"] == 1                                # one of each, not two HELPED


# ---- the report rows and the driver ------------------------------------------------------------------------------------------------------------------
def _ps(i, sym, side=None, net=-5.0):
    r = {"id": i, "symbol": sym, "status": "STOP_HIT", "entry_price": 100.0, "exit_price": 101.0 if side == "SHORT" else 99.0, "realized_pnl": net, "charges": 0.0, "quantity": 10,
         "opened_at": "2026-12-04T04:20:00", "closed_at": "2026-12-04T04:50:00", "exit_reason": "stop_hit"}
    if side:
        r["side"] = side
    return r


def test_rows_from_ps_keep_the_side_and_default_to_long():
    rows = {r["symbol"]: r for r in d.rows_from_ps({"trades": [_ps(1, "SHT", "SHORT"), _ps(2, "OLD"), _ps(3, "SEL", "SELL"), _ps(4, "LNG", "LONG")]})}
    assert rows["SHT"]["side"] == "SHORT" and rows["SEL"]["side"] == "SHORT" and rows["OLD"]["side"] == "LONG" and rows["LNG"]["side"] == "LONG"
    assert rows["SHT"]["ret"] < 0                                                        # a short that was bought back higher lost: the existing E257 sign fix is untouched


def test_build_tokens_marks_only_the_shorts_and_the_driver_command_carries_it():
    doc = {"trades": [_ps(1, "SHT", "SHORT"), _ps(2, "OLD")]}
    rows = d.dedupe(d.rows_from_ps(doc))
    toks = rep.build_tokens(rows)
    assert sorted(toks) == ["2026-12-04:OLD:10:20:stop_hit", "2026-12-04:SHT@SHORT:10:20:stop_hit"]
    assert all(x.parse_exits(t)[1] == [] for t in toks)
    seen = {}

    def fake(cmd, stdin=None, capture_output=None, text=None, cwd=None, timeout=None):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
    with tempfile.TemporaryDirectory() as t:
        ps = Path(t) / "ps.json"
        ps.write_text(json.dumps(doc))
        assert rep.main(["--no-rt", "--ps-file", str(ps), "--days", "5", "--as-of", "2026-12-05T09:00:00Z"], runner=fake) == 0
    assert "SHT@SHORT" in seen["cmd"][8] and "OLD@" not in seen["cmd"][8]


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
