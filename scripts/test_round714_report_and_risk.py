"""round 714 (E736): daily_trade_report swing label + OR split + setup on failed entries, scripts/risk_rejections.py, gates_daily.sh section. Plain asserts or pytest."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_trade_report as d  # noqa: E402
import risk_rejections as rr  # noqa: E402


def _rt(pid, sym, o, c, net, reason, **kw):
    r = {"position_id": pid, "symbol": sym, "opened_at": o, "closed_at": c, "net_pnl": net, "gross_pnl": net + 5, "return_pct": 1.0, "exit_reason": reason, "quantity": 10}
    r.update(kw)
    return r


RT = {"records": [
    _rt(1, "AAA", "2026-12-02T04:20:00Z", "2026-12-02T05:00:00Z", -6.0, "failed_entry_exit", setup=None),                       # intraday, OR line, no setup
    _rt(2, "BBB", "2026-12-02T04:30:00Z", "2026-12-02T05:30:00Z", 10.0, "target_hit", setup={"id": "orb_break", "trigger": "x"}),   # intraday, no OR line
    _rt(3, "SWG", "2026-12-02T03:55:00Z", "2026-12-03T06:10:00Z", -165.0, "stop_hit", source_tab="swing", decision_label="SWING_MOMENTUM"),
    _rt(4, "CRY", "2026-12-02T03:55:00Z", "2026-12-03T06:10:00Z", -20.0, "stop_hit"),                                           # carried overnight, no label
    _rt(5, "DDD", "2026-12-02T05:00:00Z", "2026-12-02T05:40:00Z", -9.0, "failed_entry_exit", setup={"id": "pullback_vwap", "trigger": "y"}),
]}
PS = {"trades": [
    {"id": 11, "symbol": "PPP", "status": "TARGET_HIT", "entry_price": 100.0, "exit_price": 101.0, "realized_pnl": 40.0, "quantity": 50, "opened_at": "2026-12-03T04:20:00", "closed_at": "2026-12-03T05:00:00", "exit_reason": "target_hit"},
]}


def _rows():
    return d.dedupe(d.rows_from_rt(RT) + d.rows_from_ps(PS))


def test_swing_flag_from_the_feed_and_from_an_overnight_hold():
    by = {r["symbol"]: r for r in _rows()}
    assert by["SWG"]["swing"] is True and d.is_swing_row(by["SWG"])
    assert by["CRY"]["swing"] is False and d.is_swing_row(by["CRY"])          # no label, but carried past its entry day
    assert not d.is_swing_row(by["AAA"]) and not d.is_swing_row(by["BBB"])


def test_report_marks_swing_and_gives_the_number_without_it():
    txt = d.build_report(_rows(), 2, 8, [])
    assert txt.count("[SWING]") == 2
    assert "of the above, 2 swing / overnight trade(s) (net -185); without them: 4 trades, net +35" in txt


def test_failed_entry_table_shows_the_setup():
    assert d.setup_word({"service": "real-trade", "setup": None}) == "no stamp"
    assert d.setup_word({"service": "real-trade", "setup": {"id": "orb_break"}}) == "matched orb_break"
    assert d.setup_word({"service": "real-trade", "setup": {"id": "LEGACY_SHORTLIST", "trigger": "BUY NOW (no setup)"}}) == "trigger: BUY NOW (no setup)"
    assert d.setup_word({"service": "position-stocks", "setup": None}) == "-"
    txt = d.build_report(_rows(), 2, 8, [])
    sec = txt.split("FAILED-ENTRY EXITS")[1].split("OVER")[0]
    assert "no stamp" in sec and "matched pullback_vwap" in sec


def test_or_symbols_from_logs_both_formats():
    rt = "INFO:real-trade-entry:entry_engine: REAL AAA ENTRY_GATE_OR: passed although time_machine refused (x0.80 size) - x\nINFO: REAL ZZZ other line"
    ps = "2026-12-03 05:55:55,603 position-stocks-entry INFO position-stocks entry: PPP ENTRY_GATE_OR passed although time_machine refused (+0.50 penalty points)"
    s = d.or_symbols_from_logs({"real-trade": rt, "position-stocks": ps})
    assert s["real-trade"] == {"AAA"} and s["position-stocks"] == {"PPP"}


def test_or_split_section_separates_and_leaves_swing_out():
    syms = {"real-trade": {"AAA"}, "position-stocks": {"PPP"}}
    txt = "\n".join(d.or_split_section(_rows(), syms))
    assert "OR GROUP SPLIT" in txt
    assert "SWG" not in txt and "CRY" not in txt                    # swing / overnight rows are not in the split
    assert "AAA" in txt and "(OR line)" in txt and "DDD 10:30 -9 (no OR line)" in txt
    assert "OR GROUP SPLIT" in d.build_report(_rows(), 2, 8, [], syms)
    assert "OR GROUP SPLIT" not in d.build_report(_rows(), 2, 8, [])  # not asked for = not printed


def test_read_or_logs_raises_on_a_docker_failure_and_never_guesses():
    class P:
        returncode, stdout, stderr = 1, "", "no such service"
    try:
        d.read_or_logs(24, run=lambda *a, **k: P())
        assert False, "must raise"
    except RuntimeError as e:
        assert "failed" in str(e)
    good = type("G", (), {"returncode": 0, "stdout": "REAL AAA ENTRY_GATE_OR x", "stderr": ""})
    assert set(d.read_or_logs(24, run=lambda *a, **k: good())) == {"real-trade", "position-stocks"}


def test_risk_rejections_summary():
    t = datetime(2026, 12, 1, 5, 0)   # 10:30 IST
    rows = [("A", "max_entries_per_day", "REJECTED", "6 entries", t), ("B", "max_entries_per_day", "rejected", "6 entries", datetime(2026, 12, 1, 8, 15)),
            ("C", "cash_available_cap", "REJECTED", "no cash", t), ("D", "all_checks_passed", "APPROVED", "", t)]
    lines, n = rr.summarise(rows)
    txt = "\n".join(lines)
    assert n == 3
    assert "max_entries_per_day" in txt and "cash_available_cap" in txt and "all_checks_passed" not in txt
    assert "first said no at 10:30 IST" in txt
    assert rr.window_utc("2026-12-01")[0] == datetime(2026, 12, 1, 3, 45)
    assert rr.summarise([])[1] == 0


def test_gates_daily_runs_the_risk_section_after_the_loops():
    sh = (Path(__file__).resolve().parent / "gates_daily.sh").read_text(encoding="utf-8")
    assert "risk engine rejections" in sh and "scripts/risk_rejections.py" in sh
    assert sh.index("recorded bars") < sh.index("risk engine rejections")


def test_gate_rule_summary_ignores_the_risk_section():
    import gate_rule_summary as g
    base = ("################ gate structure  day 2026-12-02 ################\nBLOCKED NAMES  day 2026-12-02  gate structure  (1 symbols)\n\n"
            "symbol       waits 1st block  source_tab                label\nAAA              3     10:05  shortlist                 BUY NOW\n\n"
            "symbols by source_tab: shortlist 1\nAAA 10:05 100.0 2.0 -1.0 0.5 RAN\n")
    risk = ("\n################ risk engine rejections  day 2026-12-02 ################\nRISK-ENGINE REJECTIONS  day 2026-12-02  mode REAL  (3 rejected of 9 checks)\n\n"
            "check                          rejected  symbols  first   last\nmax_entries_per_day                 111       25  13:31  15:10\ncash_available_cap                   25        9  10:02  14:40\n")
    assert len(g.parse(base + risk)) == len(g.parse(base)) == 1



def test_or_split_warns_when_a_service_has_no_or_line_at_all():
    txt = "\n".join(d.or_split_section(_rows(), {"real-trade": set(), "position-stocks": {"PPP"}}))
    assert "no ENTRY_GATE_OR line at all in the real-trade log window" in txt
    assert "no ENTRY_GATE_OR line at all in the position-stocks" not in txt


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
