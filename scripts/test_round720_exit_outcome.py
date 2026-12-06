"""round 720: exit_outcome_dhan.py (price after an early exit) and its host driver exit_outcome_report.py. Plain asserts or pytest, no network, no docker."""
from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import exit_outcome_dhan as x  # noqa: E402
import exit_outcome_report as rep  # noqa: E402


def _candles(start_min, closes, day="2026-12-04", spread=0.0):
    """1-minute candles from 09:15 + start_min; high/low = close +- spread percent."""
    out = []
    for i, c in enumerate(closes):
        m = 9 * 60 + 15 + start_min + i
        out.append({"date": f"{day} {m // 60:02d}:{m % 60:02d}", "open": c, "high": c * (1 + spread / 100), "low": c * (1 - spread / 100), "close": c})
    return out


def test_parse_exits_keeps_reasons_with_colons_and_flags_bad_tokens():
    ex, bad = x.parse_exits("2026-12-04:CUB:10:10:stop_breach_exit 2026-12-04:KEC:10:38:stagnation_exit:no_followthrough BAD 2026-12-04:X:25:00:r 2026-12-04:Y:10:05")
    assert [(e["symbol"], e["hhmm"], e["reason"]) for e in ex] == [("CUB", "10:10", "stop_breach_exit"), ("KEC", "10:38", "stagnation_exit:no_followthrough"), ("Y", "10:05", "-")]
    assert bad == ["BAD", "2026-12-04:X:25:00:r"]


def test_price_keeps_falling_after_exit_is_helped():
    c = _candles(0, [100.0] * 5 + [99.5, 99.0, 98.6, 98.4] + [98.0] * 70)         # exit minute = index 4 (09:19), price falls afterwards
    r = x.outcome_after(c, "09:19", 1.5, 1.0, 0.3)
    assert r["px0"] == 100.0 and r["verdict"] == "HELPED" and r["m60"] < -1.0 and r["first"] == "stop"
    assert r["worst"] <= r["m60"] and r["close"] < 0


def test_price_rises_after_exit_is_cost_and_target_first():
    c = _candles(0, [100.0] * 5 + [100.5, 101.0, 101.6, 101.9] + [102.0] * 70)
    r = x.outcome_after(c, "09:19", 1.5, 1.0, 0.3)
    assert r["verdict"] == "COST" and r["first"] == "target" and r["m60"] > 1.5


def test_flat_and_stop_wins_a_tie_candle():
    flat = x.outcome_after(_candles(0, [100.0] * 80), "09:19")
    assert flat["verdict"] == "FLAT" and flat["first"] == "neither"
    both = _candles(0, [100.0] * 5 + [100.0] * 70)
    both[8]["high"], both[8]["low"] = 101.6, 98.9                                   # one candle touches +1.5 % and -1.0 %
    assert x.outcome_after(both, "09:19")["first"] == "stop"


def test_horizon_past_the_last_candle_is_left_empty_not_guessed():
    c = _candles(0, [100.0] * 40)                                                   # only ~35 minutes after the exit
    r = x.outcome_after(c, "09:19")
    assert r["m15"] == 0.0 and r["m30"] == 0.0 and r["m60"] is None and r["verdict"] == "n/a"
    assert x.outcome_after(c, "15:00") is None                                      # exit minute not covered by the candles


def _res(m30, m60, close, first, verdict):
    return {"px0": 100.0, "m15": m30, "m30": m30, "m60": m60, "close": close, "best": 1.0, "worst": -1.0, "first": first, "verdict": verdict}


def test_summary_groups_by_reason_and_reads_helped_cost_few():
    rows = []
    for i in range(8):                                                              # 8 exits, price kept falling -> HELPED
        rows.append({"day": "d", "symbol": f"A{i}", "hhmm": "10:00", "reason": "failed_entry_exit", "res": _res(-0.8, -1.2, -1.5, "stop", "HELPED")})
    for i in range(8):                                                              # 8 exits, price rose -> COST
        rows.append({"day": "d", "symbol": f"B{i}", "hhmm": "10:00", "reason": "stop_hit", "res": _res(0.5, 0.9, 1.1, "target", "COST")})
    rows.append({"day": "d", "symbol": "C", "hhmm": "10:00", "reason": "stagnation_exit:flat_band", "res": _res(0.0, 0.0, 0.0, "neither", "FLAT")})
    rows.append({"day": "d", "symbol": "NODATA", "hhmm": "10:00", "reason": "stop_hit", "note": "no_data"})
    s = {r["reason"]: r for r in x.summarise(rows, 8)}
    assert s["failed_entry_exit"]["reading"] == "HELPED" and s["stop_hit"]["reading"] == "COST" and s["stagnation_exit:flat_band"]["reading"] == "few"
    assert s["ALL"]["n"] == 17 and s["stop_hit"]["n"] == 8                          # the unpriced row is not counted
    txt = x.render(rows, "test", 8)
    assert "BY EXIT REASON" in txt and "no_data" in txt and "HELPED" in txt


def test_run_fetches_once_per_day_symbol_retries_transient_and_reports_no_data():
    calls = []

    def fetch(day, sym):
        calls.append((day, sym))
        if sym == "SLOW" and calls.count((day, sym)) == 1:
            raise RuntimeError("ReadTimeout")
        if sym == "GONE":
            raise ValueError("GONE is not in the Dhan scrip master")
        return _candles(0, [100.0] * 80)

    ex, _ = x.parse_exits("2026-12-04:OK:09:19:a 2026-12-04:OK:09:30:b 2026-12-04:SLOW:09:19:a 2026-12-04:GONE:09:19:a")
    slept = []
    rows = x.run(ex, fetch, 1.5, 1.0, 0.3, 1.0, sleep=slept.append)
    assert calls.count(("2026-12-04", "OK")) == 1                                   # two exits, one fetch
    assert calls.count(("2026-12-04", "SLOW")) == 2                                 # one retry after a timeout
    by = {(r["symbol"], r["hhmm"]): r for r in rows}
    assert by[("OK", "09:19")]["res"]["verdict"] == "FLAT" and by[("OK", "09:30")]["res"]
    assert by[("SLOW", "09:19")].get("res") and "no_data" in by[("GONE", "09:19")]["note"]


# ---- the host driver ---------------------------------------------------------------------------------------------------------------------------------
RT = {"records": [
    {"position_id": 1, "symbol": "IREDA", "opened_at": "2026-12-04T04:23:00Z", "closed_at": "2026-12-04T05:00:00Z", "net_pnl": -12.0, "return_pct": -0.94, "exit_reason": "failed_entry_exit", "quantity": 10},
    {"position_id": 2, "symbol": "SWG", "opened_at": "2026-12-02T03:55:00Z", "closed_at": "2026-12-04T06:10:00Z", "net_pnl": -165.0, "return_pct": -6.0, "exit_reason": "stop_hit", "source_tab": "swing", "quantity": 5},
]}
PS = {"trades": [
    {"id": 7, "symbol": "KEC", "status": "STAGNATION_EXIT", "exit_rule": "no_followthrough", "entry_price": 100.0, "exit_price": 100.0, "realized_pnl": -1.0, "charges": 0.0,
     "quantity": 10, "opened_at": "2026-12-04T04:39:00", "closed_at": "2026-12-04T05:08:00", "exit_reason": "stagnation_exit"},
    {"id": 8, "symbol": "THERMAX", "status": "TARGET_HIT", "entry_price": 100.0, "exit_price": 102.0, "realized_pnl": 70.0, "charges": 0.0,
     "quantity": 30, "opened_at": "2026-12-03T04:15:00", "closed_at": "2026-12-03T04:50:00", "exit_reason": "target_hit"},
]}


def _rows():
    return rep.d.dedupe(rep.d.rows_from_rt(RT) + rep.d.rows_from_ps(PS))


def test_build_tokens_uses_ist_exit_time_leaves_swing_out_and_filters_reasons():
    toks = rep.build_tokens(_rows())
    assert toks == ["2026-12-03:THERMAX:10:20:target_hit", "2026-12-04:IREDA:10:30:failed_entry_exit", "2026-12-04:KEC:10:38:stagnation_exit:no_followthrough"], toks
    assert not any("SWG" in t for t in toks) and any("SWG" in t for t in rep.build_tokens(_rows(), include_swing=True))
    assert rep.build_tokens(_rows(), ["stagnation", "failed"]) == ["2026-12-04:IREDA:10:30:failed_entry_exit", "2026-12-04:KEC:10:38:stagnation_exit:no_followthrough"]
    assert all(x.parse_exits(t)[1] == [] for t in toks)                                # every token round-trips through the container script's parser


def test_driver_runs_the_container_command_with_the_script_on_stdin(tmp_path=None):
    import tempfile
    seen = {}

    def fake(cmd, stdin=None, capture_output=None, text=None, cwd=None, timeout=None):
        seen["cmd"], seen["stdin"], seen["cwd"] = cmd, stdin.read(), cwd
        return subprocess.CompletedProcess(cmd, 0, stdout="DHAN 1-MIN EXIT OUTCOMES (fake)\n", stderr="")

    with tempfile.TemporaryDirectory() as t:
        rt, ps, out = Path(t) / "rt.json", Path(t) / "ps.json", Path(t) / "o.txt"
        rt.write_text(json.dumps(RT)), ps.write_text(json.dumps(PS))
        rc = rep.main(["--rt-file", str(rt), "--ps-file", str(ps), "--days", "5", "--as-of", "2026-12-05T09:00:00Z", "--out", str(out)], runner=fake)
        assert rc == 0 and "fake" in out.read_text()
    cmd = seen["cmd"]
    assert cmd[:6] == ["docker", "compose", "exec", "-T", "market-data-service", "python"] and cmd[6] == "-" and cmd[7] == "--exits"
    assert "IREDA" in cmd[8] and "SWG" not in cmd[8] and "--pause" in cmd
    assert b"exit_outcome_dhan" in seen["stdin"] or "exit_outcome_dhan" in str(seen["stdin"])


def test_driver_window_tokens_only_and_docker_failure():
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        rt, ps = Path(t) / "rt.json", Path(t) / "ps.json"
        rt.write_text(json.dumps(RT)), ps.write_text(json.dumps(PS))
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            rc = rep.main(["--rt-file", str(rt), "--ps-file", str(ps), "--days", "1", "--as-of", "2026-12-04T11:00:00Z", "--tokens-only"])
        finally:
            sys.stdout = old
        assert rc == 0 and "THERMAX" not in buf.getvalue() and "IREDA" in buf.getvalue()           # 1 day window: the 3 Dec trade is out

        def boom(*a, **k):
            raise FileNotFoundError("docker")
        sys.stdout = buf = io.StringIO()
        try:
            rc2 = rep.main(["--rt-file", str(rt), "--ps-file", str(ps), "--days", "5", "--as-of", "2026-12-05T09:00:00Z"], runner=boom)
        finally:
            sys.stdout = old
        assert rc2 == 3 and "could not run docker compose exec" in buf.getvalue()


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
