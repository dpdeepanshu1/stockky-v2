"""round 717 (E737): Real Trade split by entry trigger, saved OR-line files read by --or-split, gates_daily.sh saves them. Plain asserts or pytest."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_trade_report as d  # noqa: E402


def _stamp(trig, sid="LEGACY_SHORTLIST"):
    return {"id": sid, "trigger": trig}


def _rt(pid, sym, o, c, net, reason, setup=None, **kw):
    r = {"position_id": pid, "symbol": sym, "opened_at": o, "closed_at": c, "net_pnl": net, "gross_pnl": net + 5, "return_pct": 1.0, "exit_reason": reason, "quantity": 10, "setup": setup}
    r.update(kw)
    return r


RT = {"records": [
    _rt(1, "AAA", "2026-12-03T04:20:00Z", "2026-12-03T05:00:00Z", -13.0, "failed_entry_exit", _stamp("BUY NOW")),
    _rt(2, "BBB", "2026-12-03T04:21:00Z", "2026-12-03T05:30:00Z", 20.0, "target_hit", _stamp("BUY NOW")),
    _rt(3, "CCC", "2026-12-03T04:22:00Z", "2026-12-03T05:30:00Z", -6.0, "failed_entry_exit", _stamp("PREPARE TO BUY")),
    _rt(4, "DDD", "2026-12-03T04:23:00Z", "2026-12-03T05:30:00Z", 8.0, "stop_hit", _stamp("", sid="SETUP_X1")),
    _rt(5, "EEE", "2026-12-03T04:24:00Z", "2026-12-03T05:30:00Z", 3.0, "stop_hit", None),
    _rt(6, "SWG", "2026-12-02T03:55:00Z", "2026-12-03T06:10:00Z", -165.0, "stop_hit", _stamp("BUY NOW"), source_tab="swing"),
]}


def _rows():
    return d.dedupe(d.rows_from_rt(RT))


def test_trigger_key_labels():
    by = {r["symbol"]: r for r in _rows()}
    assert d.trigger_key(by["AAA"]) == "BUY NOW"
    assert d.trigger_key(by["CCC"]) == "PREPARE TO BUY"
    assert d.trigger_key(by["DDD"]).startswith("matched SETUP_X1")
    assert d.trigger_key(by["EEE"]) == "no stamp"


def test_trigger_split_counts_failures_per_group_and_leaves_swing_out():
    txt = "\n".join(d.trigger_split_section(_rows()))
    assert "REAL TRADE BY ENTRY TRIGGER" in txt
    assert "SWG" not in txt
    line = [l for l in txt.splitlines() if l.strip().startswith("BUY NOW")][0].split()
    # BUY NOW: 2 trades, 50% win, net +7, 1 failed entry, failed net -13
    assert line[2:4] == ["2", "50.0"] and line[-2:] == ["1", "-13"], line
    all_line = [l for l in txt.splitlines() if l.strip().startswith("ALL")][0].split()
    assert all_line[1] == "5"                       # 5 non-swing trades


def test_split_only_for_real_trade_and_in_the_full_report():
    ps = {"trades": [{"id": 11, "symbol": "PPP", "status": "TARGET_HIT", "entry_price": 100.0, "exit_price": 101.0, "realized_pnl": 40.0, "quantity": 50,
                      "opened_at": "2026-12-03T04:20:00", "closed_at": "2026-12-03T05:00:00", "exit_reason": "target_hit"}]}
    rows = d.dedupe(d.rows_from_rt(RT) + d.rows_from_ps(ps))
    txt = d.build_report(rows, 3, 8, [])
    assert "REAL TRADE BY ENTRY TRIGGER" in txt and "PPP" not in txt.split("REAL TRADE BY ENTRY TRIGGER")[1]
    assert d.trigger_split_section(d.dedupe(d.rows_from_ps(ps))) == []


def test_saved_or_texts_reads_by_day_and_service_and_ignores_other_files():
    with tempfile.TemporaryDirectory() as t:
        p = Path(t)
        (p / "or_real-trade-service_2026-12-03.txt").write_text("INFO:real-trade-entry:entry_engine: REAL AAA ENTRY_GATE_OR: passed although x refused\n")
        (p / "or_real-trade-service_2026-11-20.txt").write_text("entry_engine: REAL OLD ENTRY_GATE_OR: x\n")                          # before the window
        (p / "or_position-stocks-service_2026-12-03.txt").write_text("position-stocks entry: PPP ENTRY_GATE_OR passed although y refused\n")
        (p / "gates_2026-12-03.txt").write_text("REAL ZZZ ENTRY_GATE_OR\n")                                                            # not an OR file
        got = d.saved_or_texts(str(p), "2026-12-01")
        syms = d.or_symbols_from_logs(got)
        assert syms["real-trade"] == {"AAA"} and syms["position-stocks"] == {"PPP"}
        assert d.saved_or_texts(str(p / "missing"), "2026-12-01") == {}                   # no folder: empty, no error


def test_merge_live_and_saved():
    live = {"real-trade": "entry_engine: REAL AAA ENTRY_GATE_OR: x"}
    saved = {"real-trade": "entry_engine: REAL BBB ENTRY_GATE_OR: x", "position-stocks": "position-stocks entry: PPP ENTRY_GATE_OR p"}
    syms = d.or_symbols_from_logs(d.merge_or_texts(live, saved))
    assert syms["real-trade"] == {"AAA", "BBB"} and syms["position-stocks"] == {"PPP"}


def test_or_split_uses_saved_symbols_and_notes_when_nothing_is_saved():
    rows = _rows()
    txt = "\n".join(d.or_split_section(rows, {"real-trade": {"AAA"}}))
    assert "AAA 09:50" in txt and "(OR line)" in txt
    none = "\n".join(d.or_split_section(rows, {}))
    assert "saved gates_out/or_real-trade-service" in none


def test_gates_daily_saves_or_lines_for_today_only():
    sh = (Path(__file__).resolve().parent / "gates_daily.sh").read_text(encoding="utf-8")
    start = sh.index("# round 717 (E737)")
    block = sh[start:sh.index("\n  fi\n", start)]
    assert "gates_out/or_${svc}_${DAY}.txt" in block and "grep ENTRY_GATE_OR" in block
    assert block.index('if [ "$DAY" = "$(TZ=Asia/Kolkata date +%F)" ]') < block.index("grep ENTRY_GATE_OR")      # guarded to today
    assert "--until" in block and "--since" in block
    assert sh.index('echo "saved: $f"') < start < sh.index("python3 scripts/gate_rule_summary.py", start)


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
