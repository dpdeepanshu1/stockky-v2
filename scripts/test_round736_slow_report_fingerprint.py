"""round 736: (1) oracle_slow_report.py, (2) the Real Trade failed-entry fingerprint of daily_trade_report.py. No docker, no network. Plain asserts or pytest."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daily_trade_report as d  # noqa: E402
import oracle_slow_report as o  # noqa: E402


def _l(ts, svc, kind, ms, what, eng="main"):
    return f"{svc}  | {ts} 2026 WARNING oracle slow {kind} {ms} ms (engine={eng}): {what}"


LOG = [
    _l("2026-12-21T04:30:05.1Z", "real-trade-service-1", "exec", 11700, "INSERT INTO trade_swing_ledger (a, b) VALUES (:a, :b)"),
    _l("2026-12-21T04:31:00.0Z", "real-trade-service-1", "exec", 900, 'INSERT INTO "TRADE_AUDIT_LOG" ("mode", actor)'),
    _l("2026-12-21T04:32:00.0Z", "position-stocks-service-1", "exec", 800, "SELECT trade_decisions.symbol AS trade_decisions_symbol, trade_decisio"),
    _l("2026-12-21T04:33:00.0Z", "position-stocks-service-1", "exec", 700, "SELECT id FROM live_quotes WHERE symbol = :s"),
    _l("2026-12-21T04:34:00.0Z", "position-stocks-service-1", "connect", 1500, "new physical connection"),
    _l("2026-12-21T09:00:00.0Z", "market-data-service-1", "exec", 600, "MERGE INTO live_quotes d USING (SELECT :s AS symbol"),
    "position-stocks-service-1  | 2026-12-21T08:27:10.0Z DPY-4024: call timeout of 5000 ms exceeded",
    "this line has nothing to do with it",
]


def test_fingerprint_is_table_level():
    f = o.fingerprint
    assert f("exec", "INSERT INTO trade_swing_ledger (a) VALUES (:a)") == "INSERT trade_swing_ledger"
    assert f("exec", 'INSERT INTO "TRADE_AUDIT_LOG" ("mode")') == "INSERT trade_audit_log"
    assert f("exec", "UPDATE stockky_shared_service_exposure SET x=1") == "UPDATE stockky_shared_service_exposure"
    assert f("exec", "MERGE INTO live_quotes d USING (SELECT") == "MERGE live_quotes"
    assert f("exec", "SELECT a FROM trade_exit_decisions WHERE id=1") == "SELECT trade_exit_decisions"
    assert f("exec", "SELECT trade_decisions.symbol AS trade_decisions_symbol, trade_decisio") == "SELECT trade_decisions"   # cut before FROM
    assert f("exec", "CREATE OR REPLACE TRIGGER trg_x BEFORE INSERT ON t") .startswith("CREATE")
    assert f("connect", "new physical connection") == "connect: new physical connection"
    assert f("exec", "") == "?"


def test_parse_time_converts_utc_to_ist_and_handles_missing():
    t = o.parse_time("x 2026-12-21T04:30:05.123456789Z y")
    assert (t.hour, t.minute) == (10, 0) and t.day == 21
    assert o.parse_time("2026-12-21T20:00:00Z").day == 22          # crosses midnight into the next IST day
    assert o.parse_time("no stamp here") is None


def test_parse_lines_splits_slow_and_timeouts_and_service():
    ev = o.parse_lines(LOG)
    assert len(ev["slow"]) == 6 and len(ev["timeout"]) == 1
    assert ev["slow"][0]["service"] == "real-trade-service-1" and ev["slow"][0]["ms"] == 11700.0 and ev["slow"][0]["kind"] == "exec"
    assert ev["timeout"][0]["service"] == "position-stocks-service-1"
    assert o.parse_lines(["a plain dump: oracle slow exec 500 ms (engine=x): SELECT 1 FROM dual"])["slow"][0]["service"] == "?"


def test_report_day_service_statement_and_open_window():
    R = o.build_report(o.parse_lines(LOG))
    assert "6 'oracle slow' line(s), 1 DPY-4024 line(s)" in R
    day = next(x for x in R.splitlines() if x.startswith("2026-12-21"))
    assert day.split()[1:3] == ["6", "5"]                         # 6 lines, 5 inside 09:00-11:00 IST (the 09:00Z one is 14:30 IST)
    assert "real-trade" in R and "position-stocks" in R and "market-data" in R
    assert "INSERT trade_swing_ledger" in R and "SELECT trade_decisions" in R
    assert "11700" in R                                           # the slowest call is listed
    assert "LIMITS" in R and "one warning per kind per 5 s" in R
    top = R.split("BY STATEMENT")[1].splitlines()[2]
    assert top.startswith("INSERT trade_swing_ledger")             # most total slow time first


def test_read_says_one_table_when_it_dominates():
    R = o.build_report(o.parse_lines(LOG))
    assert "READ" in R and "trade_swing_ledger" in R.split("READ")[-1].split("LIMITS")[0]


def test_empty_input_says_zero_proves_nothing():
    R = o.build_report(o.parse_lines(["nothing"]))
    assert "nothing to report" in R and "proves nothing" in R


def test_days_filter_keeps_the_last_days():
    lines = [_l("2026-12-14T04:30:00.0Z", "real-trade-service-1", "exec", 500, "SELECT 1 FROM a"), _l("2026-12-21T04:30:00.0Z", "real-trade-service-1", "exec", 600, "SELECT 1 FROM b")]
    R = o.build_report(o.parse_lines(lines), days=1)
    assert "1 'oracle slow' line(s)" in R and "2026-12-21" in R and "2026-12-14" not in R


def test_cli_reads_files_and_missing_input_exit_code():
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "a.log"
        p.write_text("\n".join(LOG))
        r = subprocess.run([sys.executable, str(HERE / "oracle_slow_report.py"), str(p)], capture_output=True, text=True)
        assert r.returncode == 0 and "ORACLE SLOW REPORT" in r.stdout
        r = subprocess.run([sys.executable, str(HERE / "oracle_slow_report.py"), str(Path(td) / "nope.log")], capture_output=True, text=True)
        assert r.returncode == 0 and "nothing to report" in r.stdout and "cannot read" in r.stderr
        r = subprocess.run([sys.executable, str(HERE / "oracle_slow_report.py"), "-"], input="\n".join(LOG), capture_output=True, text=True)
        assert r.returncode == 0 and "6 'oracle slow' line(s)" in r.stdout


# ---- failed-entry fingerprint -------------------------------------------------------------------------------------------------------------------------------------------
def _rt(pid, sym, o_, c, net, ret, reason):
    return {"position_id": pid, "symbol": sym, "opened_at": o_, "closed_at": c, "net_pnl": net, "gross_pnl": net + 5, "return_pct": ret, "exit_reason": reason, "quantity": 10, "origin": "system"}


# IST = UTC + 5:30:  04:20Z = 09:50, 04:25Z = 09:55, 04:35Z = 10:05, 04:45Z = 10:15
def _fp_rows():
    return d.rows_from_rt({"records": [
        _rt(1, "A", "2026-12-21T04:10:00Z", "2026-12-21T04:40:00Z", -20.0, -1.2, "failed_entry_exit"),   # 09:40, 1st
        _rt(2, "B", "2026-12-21T04:20:00Z", "2026-12-21T05:20:00Z", 10.0, 0.5, "stop_hit"),             # 09:50, 2nd
        _rt(3, "C", "2026-12-21T04:25:00Z", "2026-12-21T09:30:00Z", 30.0, 1.0, "eod_squareoff"),        # 09:55, 3rd
        _rt(4, "D", "2026-12-21T04:35:00Z", "2026-12-21T05:30:00Z", -25.0, -1.5, "failed_entry_exit"),   # 10:05, 4th
        _rt(5, "E", "2026-12-21T04:45:00Z", "2026-12-21T05:45:00Z", -5.0, -0.2, "stop_hit"),            # 10:15, 5th
    ]})


def test_fingerprint_failed_vs_rest_and_buckets():
    L = "\n".join(d.failed_fingerprint_section(_fp_rows(), min_n=2))
    assert "FAILED-ENTRY FINGERPRINT" in L
    fe = next(x for x in L.splitlines() if x.strip().startswith("failed entry"))
    ot = next(x for x in L.splitlines() if x.strip().startswith("all others"))
    assert fe.split()[2:5] == ["2", "0.0", "-45"] and ot.split()[2:5] == ["3", "66.7", "+35"]
    o1 = next(x for x in L.splitlines() if x.strip().startswith("1st-3rd entry of the day"))
    assert o1.split()[-4:] == ["3", "1", "33.3", "+20"]
    o2 = next(x for x in L.splitlines() if x.strip().startswith("4th-6th entry of the day"))
    assert o2.split()[-4:] == ["2", "1", "50.0", "-30"]            # D failed, E did not: 1 of 2
    w = next(x for x in L.splitlines() if x.strip().startswith("10:00-10:10"))
    assert "100.0" in w                                            # D only


def test_fingerprint_empty_without_real_trade_failed_entry_and_ignores_swing():
    ok = d.rows_from_rt({"records": [_rt(1, "A", "2026-12-21T04:10:00Z", "2026-12-21T05:00:00Z", 5.0, 0.2, "stop_hit")]})
    assert d.failed_fingerprint_section(ok) == []
    sw = d.rows_from_rt({"records": [_rt(2, "S", "2026-12-16T04:10:00Z", "2026-12-17T04:00:00Z", -30.0, -2.0, "failed_entry_exit")]})
    assert d.failed_fingerprint_section(sw) == []                  # a carried swing position is not an intraday failed entry


def test_report_contains_the_fingerprint_before_the_shadow_reads():
    R = d.build_report(_fp_rows(), 7, min_n=2)
    assert R.index("FAILED-ENTRY FINGERPRINT") < R.index("SHADOW READS")


if __name__ == "__main__":
    fails = 0
    for k, v in sorted(globals().items()):
        if k.startswith("test_") and callable(v):
            try:
                v()
                print("ok  ", k)
            except Exception as e:  # pragma: no cover
                fails += 1
                print("FAIL", k, repr(e))
    sys.exit(1 if fails else 0)
