"""round 721 (E741): daily_trade_report leaves a swing / overnight trade out of the hour / hold / reason tables, best / worst and flags, and adds a per-service
concentration section + flag (a result that needs its best trade). Plain asserts or pytest."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_trade_report as d  # noqa: E402


def _ps(i, sym, net, reason="stop_hit", hh=4, mm=20):
    return {"id": i, "symbol": sym, "status": "TARGET_HIT" if reason == "target_hit" else "STOP_HIT", "entry_price": 100.0, "exit_price": 100.0 + net / 10.0,
            "realized_pnl": net, "charges": 0.0, "quantity": 10, "opened_at": f"2026-12-03T{hh:02d}:{mm:02d}:00", "closed_at": f"2026-12-03T{hh + 1:02d}:{mm:02d}:00", "exit_reason": reason}


def _rt(pid, sym, net, reason, opened, closed, **kw):
    r = {"position_id": pid, "symbol": sym, "opened_at": opened, "closed_at": closed, "net_pnl": net, "gross_pnl": net + 5, "return_pct": net / 10.0, "exit_reason": reason, "quantity": 10}
    r.update(kw)
    return r


def _rows(ps_trades, rt_records):
    return d.dedupe(d.rows_from_ps({"trades": ps_trades}) + d.rows_from_rt({"records": rt_records}))


# position-stocks: one big winner and nine small losers = +1 net, positive only because of THERMAX
PS_ONE = [_ps(1, "THERMAX", 73, "target_hit")] + [_ps(i, f"L{i}", -8) for i in range(2, 11)]
SWING = _rt(99, "INDORAMA", -166.0, "stop_hit", "2026-12-02T03:55:00Z", "2026-12-03T06:10:00Z", source_tab="swing", decision_label="SWING_MOMENTUM")
RT_OK = [_rt(i, f"R{i}", 3.0, "stop_hit", f"2026-12-03T04:2{i}:00Z", f"2026-12-03T05:2{i}:00Z") for i in range(1, 4)]


def test_swing_trade_is_left_out_of_tables_best_worst_and_flags_but_kept_in_totals_and_per_day():
    txt = d.build_report(_rows(PS_ONE, RT_OK + [SWING]), 5, 8)
    head, tail = txt.split("OVER THE WHOLE WINDOW")
    assert "INDORAMA" in head and "[SWING]" in head                                  # the per-day list and the totals still show it
    assert "TOTAL: 14 trades" in head and "of the above, 1 swing / overnight trade(s) (net -166)" in head
    assert "INDORAMA" not in tail.replace("leave out 1 swing / overnight trade(s), net -166: INDORAMA", "")
    assert "leave out 1 swing / overnight trade(s), net -166: INDORAMA" in tail
    assert "overnight+" not in tail                                                  # the only overnight row was the swing trade
    assert "Worst: INDORAMA" not in tail and "Worst: " in tail
    assert "Net without the best trade: " in tail


def test_without_a_swing_trade_the_report_has_no_leave_out_note():
    txt = d.build_report(_rows(PS_ONE, RT_OK), 5, 8)
    assert "leave out" not in txt and "CONCENTRATION" in txt


def test_all_rows_swing_still_prints_the_tables():
    txt = d.build_report(d.dedupe(d.rows_from_rt({"records": [SWING]})), 5, 8)
    assert "By ENTRY hour" in txt and "leave out" not in txt


def test_concentration_section_shows_net_without_the_best_and_the_best_three():
    c = d.concentration_section(_rows(PS_ONE, RT_OK))
    line = [x for x in c if "position-stocks" in x][0]
    assert "10 trades" in line and "+1" in line and "THERMAX +73" in line and "-72" in line          # net +1; without THERMAX -72
    rt = [x for x in c if "real-trade" in x][0]
    assert "3 trades" in rt and "without the best 3 winners" in rt


def test_flag_when_a_service_is_positive_only_because_of_one_trade():
    f = d.concentration_flags(_rows(PS_ONE, RT_OK), 8)
    assert len(f) == 1 and "position-stocks is positive (+1 over 10 trades) only because of one trade, THERMAX +73: without it -72" in f[0]
    txt = d.build_report(_rows(PS_ONE, RT_OK), 5, 8)
    assert "only because of one trade, THERMAX" in txt.split("FLAGS")[1]


def test_no_flag_for_a_broad_result_or_a_small_sample():
    broad = [_ps(i, f"W{i}", 10) for i in range(1, 10)] + [_ps(20, "L", -5)]
    assert d.concentration_flags(_rows(broad, []), 8) == []
    assert d.concentration_flags(_rows(PS_ONE[:5], []), 8) == []                      # fewer than min_n trades: no flag
    top3 = [_ps(1, "A", 30, "target_hit"), _ps(2, "B", 28, "target_hit"), _ps(3, "C", 26, "target_hit")] + [_ps(i, f"L{i}", -5) for i in range(4, 12)]       # net +44; without the best +14; without the best three -40
    f = d.concentration_flags(_rows(top3, []), 8)
    assert len(f) == 1 and "only because of its best 3 winners: without them -40" in f[0]
    assert d.concentration_section([]) == []


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
