"""round 722 (E742): the OR split judges a trade by a time-stamped OR line shortly BEFORE its entry (docker logs --timestamps), not only by the name being seen
somewhere in the log window. Plain asserts or pytest."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_trade_report as d  # noqa: E402

HERE = Path(__file__).resolve().parent
RT_LOG = "\n".join([
    "stockky-v2-real-trade-service-1  | 2026-12-04T04:19:23.123456789Z INFO:entry_engine:REAL AAA ENTRY_GATE_OR passed although order_flow refused",
    "stockky-v2-real-trade-service-1  | 2026-12-04T04:21:00Z INFO:something else",
    "stockky-v2-real-trade-service-1  | 2026-12-04T07:40:01.5Z INFO:entry_engine:REAL BBB ENTRY_GATE_OR passed although structure refused",
    "INFO:entry_engine:REAL OLD ENTRY_GATE_OR passed although time_machine refused",                       # saved before round 722: no stamp
])
PS_LOG = "stockky-v2-position-stocks-service-1  | 2026-12-04T04:30:10.9Z 2026-12-04 10:00:10,900 position-stocks.orders.entry INFO position-stocks entry: PPP ENTRY_GATE_OR passed although x refused (+0.80 penalty points)"


def _rt(pid, sym, opened, net=5.0, reason="stop_hit"):
    return {"position_id": pid, "symbol": sym, "opened_at": opened, "closed_at": opened.replace("T0", "T1", 1) if False else opened, "net_pnl": net, "gross_pnl": net, "return_pct": 0.5,
            "exit_reason": reason, "quantity": 10}


def _rows(recs, ps=None):
    return d.dedupe(d.rows_from_rt({"records": recs}) + (d.rows_from_ps({"trades": ps}) if ps else []))


def test_events_are_parsed_from_the_docker_stamp_in_utc_and_untimed_lines_have_none():
    ev = d.or_events_from_logs({"real-trade": RT_LOG, "position-stocks": PS_LOG})
    assert ev["real-trade"]["AAA"] == [datetime(2026, 12, 4, 4, 19, 23, tzinfo=timezone.utc)]
    assert ev["real-trade"]["BBB"] == [datetime(2026, 12, 4, 7, 40, 1, tzinfo=timezone.utc)]
    assert "OLD" not in ev["real-trade"]                                                                 # no docker stamp = no time (the app's own asctime is not trusted)
    assert ev["position-stocks"]["PPP"] == [datetime(2026, 12, 4, 4, 30, 10, tzinfo=timezone.utc)]     # the FIRST ISO-Z (docker's), not the asctime after it
    assert d.or_symbols_from_logs({"real-trade": RT_LOG})["real-trade"] == {"AAA", "BBB", "OLD"}        # the name-level reading is unchanged


def test_a_line_just_before_the_entry_counts_a_line_hours_away_does_not():
    # AAA: OR line 04:19:23Z (= 09:49 IST); entry 09:50 IST -> seen.  BBB: OR line 07:40Z (13:10 IST); entry 09:50 IST -> NOT this entry.
    recs = [_rt(1, "AAA", "2026-12-04T04:20:00Z"), _rt(2, "BBB", "2026-12-04T04:20:00Z"), _rt(3, "CCC", "2026-12-04T04:20:00Z")]
    ev = d.or_events_from_logs({"real-trade": RT_LOG})
    txt = "\n".join(d.or_split_section(_rows(recs), d.or_symbols_from_logs({"real-trade": RT_LOG}), ev))
    seen = [l for l in txt.splitlines() if "OR line seen" in l and "real-trade" in l][0].split()
    none = [l for l in txt.splitlines() if "no OR line" in l and "real-trade" in l][0].split()
    assert seen[4] == "1" and none[4] == "2", txt                                                       # AAA seen; BBB (wrong time) and CCC (never) not
    assert "judged by time: 2 trade(s); by name only, no stamp on its lines: 1" in txt                  # AAA and BBB by time, CCC has no line at all (name-level, not in the set)


def test_a_name_with_only_untimed_lines_falls_back_to_the_name_and_says_so():
    recs = [_rt(1, "OLD", "2026-12-04T04:20:00Z")]
    txt = "\n".join(d.or_split_section(_rows(recs), d.or_symbols_from_logs({"real-trade": RT_LOG}), d.or_events_from_logs({"real-trade": RT_LOG})))
    assert any("OR line seen" in l and l.split()[4] == "1" for l in txt.splitlines() if "real-trade" in l), txt
    assert "judged by name only" in txt and "lines saved from round 722 on carry a time" in txt


def test_window_minutes_is_adjustable_and_the_old_call_is_unchanged():
    recs = [_rt(1, "AAA", "2026-12-04T04:55:00Z")]                                                      # entry 36 minutes after the OR line
    ev, syms = d.or_events_from_logs({"real-trade": RT_LOG}), d.or_symbols_from_logs({"real-trade": RT_LOG})
    wide = "\n".join(d.or_split_section(_rows(recs), syms, ev, 60))
    narrow = "\n".join(d.or_split_section(_rows(recs), syms, ev, 20))
    assert [l for l in wide.splitlines() if "real-trade" in l and "OR line seen" in l] and not [l for l in narrow.splitlines() if "real-trade" in l and "OR line seen" in l]
    legacy = "\n".join(d.or_split_section(_rows(recs), syms))                                           # no events passed: the round 714 name-level split, as before
    assert [l for l in legacy.splitlines() if "real-trade" in l and "OR line seen" in l] and "judged by time" not in legacy


def test_build_report_and_cli_plumbing_and_the_log_commands_carry_timestamps():
    recs = [_rt(1, "AAA", "2026-12-04T04:20:00Z")]
    txt = d.build_report(_rows(recs), 5, 8, [], d.or_symbols_from_logs({"real-trade": RT_LOG}), d.or_events_from_logs({"real-trade": RT_LOG}), 20)
    assert "judged by time: 1 trade(s)" in txt
    src = (HERE / "daily_trade_report.py").read_text()
    assert "or_events = or_events_from_logs(_all)" in src and "a.or_window_min" in src and '"--timestamps"' in src
    for n in ("gates_daily.sh", "save_or_lines.sh"):
        assert "--no-color --timestamps --since" in (HERE / n).read_text(), n


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
