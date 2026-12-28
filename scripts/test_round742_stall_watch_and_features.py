"""round 742: (1) db_stall_watch.py watch core + report, (2) failed-entry features table of daily_trade_report.py. No docker, no network."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daily_trade_report as d  # noqa: E402
import db_stall_watch as w  # noqa: E402


class _Clock:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t
    def sleep(self, s): self.t += s


def _run(ping_ms, connect_ms=None, seconds=130, **kw):
    c = _Clock(); out = []; n = {"i": 0}
    def ping():
        i = n["i"]; n["i"] += 1
        v = ping_ms(i)
        if isinstance(v, Exception): c.t += 0.01; raise v
        c.t += v / 1000.0
    def fresh():
        v = connect_ms() if connect_ms else 50
        if isinstance(v, Exception): raise v
        c.t += v / 1000.0
    res = w.watch("svc", ping, fresh, lambda: out.append("reopen"), out.append, seconds, clock=c, wall=lambda: 1_800_000_000 + c.t, sleep=c.sleep, **kw)
    return res, out


def test_quiet_run_has_no_stall_lines_but_beats():
    res, out = _run(lambda i: 2)
    assert res["stalls"] == 0 and res["errors"] == 0
    assert any(x.startswith("BEAT") for x in out) and out[0].startswith("START") and out[-1].startswith("END")
    assert not any(x.startswith(("STALL", "ERROR")) for x in out)


def test_slow_ping_and_error_and_connect_are_logged_and_reopen_called():
    res, out = _run(lambda i: 2500 if i == 3 else (RuntimeError("DPY-4011: closed\nmore") if i == 5 else 2), connect_ms=lambda: 1800)
    assert res["stalls"] == 1 and res["errors"] == 1 and res["connect_slow"] >= 1
    assert any(x.startswith("STALL") and "kind=ping" in x and "ms=2500" in x for x in out)
    assert any(x.startswith("ERROR") and "DPY-4011" in x and "\n" not in x for x in out) and "reopen" in out
    assert any("kind=connect" in x for x in out)


def test_connect_error_never_raises():
    res, out = _run(lambda i: 2, connect_ms=lambda: RuntimeError("boom"))
    assert res["errors"] >= 1


def test_report_cross_service_minutes():
    a = ["START 2026-12-29T04:00:00Z svc=real-trade-service interval_s=5", "BEAT 2026-12-29T04:01:00Z svc=real-trade-service ticks=12 max_ms=5",
         "STALL 2026-12-29T04:31:10Z svc=real-trade-service kind=ping ms=3200", "STALL 2026-12-29T04:50:00Z svc=real-trade-service kind=connect ms=1500"]
    b = ["BEAT 2026-12-29T04:01:00Z svc=position-stocks-service ticks=12 max_ms=4", "ERROR 2026-12-29T04:31:40Z svc=position-stocks-service kind=ping ms=15000 err=DatabaseError:DPY-4024"]
    R = w.render(w.parse("\n".join(a + b + ["junk line"])))
    assert "PER SERVICE" in R and "2+ SERVICES AT ONCE: 1 of 2" in R and "10:01" in R          # 04:31Z = 10:01 IST
    assert "15000" in R and "10 WORST" in R and "coverage" in R


def test_report_empty_and_cli():
    assert "no watcher lines" in w.render([])
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "s.txt"; p.write_text("BEAT 2026-12-29T04:01:00Z svc=x ticks=12 max_ms=4\n")
        r = subprocess.run([sys.executable, str(HERE / "db_stall_watch.py"), "--report", str(p)], capture_output=True, text=True)
        assert r.returncode == 0 and "no stall or error" in r.stdout


def _rt(pid, sym, o_, c, net, reason, **f):
    x = {"position_id": pid, "symbol": sym, "opened_at": o_, "closed_at": c, "net_pnl": net, "gross_pnl": net + 5, "return_pct": net / 10, "exit_reason": reason, "quantity": 10, "origin": "system"}
    x.update(f); return x


def _rows():
    recs = []
    for i in range(3):
        recs.append(_rt(i, f"F{i}", "2026-12-21T04:20:00Z", "2026-12-21T04:50:00Z", -20.0, "failed_entry_exit", conviction=50 + i, entry_slippage_pct=0.30, source_tab="scalp", decision_label="BUY_NOW"))
    for i in range(3):
        recs.append(_rt(10 + i, f"O{i}", "2026-12-21T05:20:00Z", "2026-12-21T06:20:00Z", 10.0, "stop_hit", conviction=70 + i, entry_slippage_pct=0.05, source_tab="scalp", decision_label="BUY_NOW"))
    return d.rows_from_rt({"records": recs})


def test_features_table_means_and_categories():
    L = "\n".join(d.failed_entry_features_section(_rows(), min_n=2))
    assert "FAILED-ENTRY FEATURES" in L
    conv = next(x for x in L.splitlines() if x.strip().startswith("conviction"))
    assert "+51.00" in conv and "+71.00" in conv
    assert "(few)" in next(x for x in L.splitlines() if x.strip().startswith("imbalance_5")) if "imbalance_5" in L else True
    assert any("scalp" in x and "failed   3" in x and "others   3" in x for x in L.splitlines())


def test_features_empty_without_failed_and_few_note():
    ok = d.rows_from_rt({"records": [_rt(1, "A", "2026-12-21T04:10:00Z", "2026-12-21T05:00:00Z", 5.0, "stop_hit")]})
    assert d.failed_entry_features_section(ok) == []
    assert "read over more days" in "\n".join(d.failed_entry_features_section(_rows(), min_n=8))


def test_report_order_and_missing_fields_ok():
    R = d.build_report(_rows(), 7, min_n=2)
    assert R.index("FAILED-ENTRY FINGERPRINT") < R.index("FAILED-ENTRY FEATURES") < R.index("SHADOW READS")
    plain = d.rows_from_rt({"records": [_rt(1, "A", "2026-12-21T04:10:00Z", "2026-12-21T05:00:00Z", -5.0, "failed_entry_exit")]})
    assert plain[0]["feat"] == {} and d.failed_entry_features_section(plain, 2)


if __name__ == "__main__":
    fails = 0
    for k, v in sorted(globals().items()):
        if k.startswith("test_") and callable(v):
            try: v(); print("ok  ", k)
            except Exception as e: fails += 1; print("FAIL", k, repr(e))
    sys.exit(1 if fails else 0)
