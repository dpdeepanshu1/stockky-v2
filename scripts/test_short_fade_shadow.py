"""Round 745: scripts/short_fade_shadow.py - signal rule, next-session outcome, cumulative log, verdict. Synthetic daily files, no network."""
from __future__ import annotations

import csv
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
import short_fade_shadow as s


def _write(folder, sym, rows):
    pd.DataFrame(rows, columns=["Date", "Open", "High", "Low", "Close", "Volume", "Series"]).to_csv(os.path.join(folder, sym + ".csv"), index=False)


def _flat(n=40, price=100.0, vol=2_000_000):
    days = pd.bdate_range("2026-11-02", periods=n)
    return [[d.strftime("%Y-%m-%d"), price, price * 1.005, price * 0.995, price, vol, "EQ"] for d in days]


def _signal_day(rows, idx):
    """+4 % close (previous close is 100) at 20 % of a 5-point range: meets the signal."""
    rows[idx] = [rows[idx][0], 104.0, 108.0, 103.0, 104.0, rows[idx][5], "EQ"]


def _next_day(rows, idx, o, h, l, c):
    rows[idx + 1] = [rows[idx + 1][0], o, h, l, c, rows[idx + 1][5], "EQ"]


def _folder(tmp_path):
    f = tmp_path / "daily"
    f.mkdir()
    aaa = _flat(); _signal_day(aaa, 30); _next_day(aaa, 30, 104.0, 104.2, 101.0, 102.0)      # short 104 -> 102: +1.92 %, limit +0.3 % (104.31) never reached
    bbb = _flat(); _signal_day(bbb, 30); _next_day(bbb, 30, 104.0, 106.0, 103.0, 105.0)      # high 106 >= 105.56: the 1.5 % stop fires
    thin = _flat(vol=1000); _signal_day(thin, 30); _next_day(thin, 30, 104.0, 104.2, 101.0, 102.0)   # turnover far below Rs 10 crore
    art = _flat(); _signal_day(art, 30); _next_day(art, 30, 104.0, 130.0, 80.0, 82.0)        # -21 % open->close: a data artefact, skipped
    ddd = _flat(); _signal_day(ddd, 39)                                                       # a signal on the LAST day: watchlist, no outcome yet
    for name, rows in (("AAA", aaa), ("BBB", bbb), ("CCC", _flat()), ("THIN", thin), ("ART", art), ("DDD", ddd)):
        _write(str(f), name, rows)
    return str(f)


def test_signal_outcome_log_and_watchlist(tmp_path, capsys):
    f, out = _folder(tmp_path), str(tmp_path / "log.csv")
    assert s.main([f, "--out", out, "--forward-from", "2026-01-01"]) == 0
    text = capsys.readouterr().out
    rows = {r["symbol"]: r for r in csv.DictReader(open(out))}
    assert set(rows) == {"AAA", "BBB"}                      # CCC no signal, THIN illiquid, ART artefact, DDD not finished
    a, b = rows["AAA"], rows["BBB"]
    assert abs(float(a["gross"]) - (1 - 102.0 / 104.0)) < 1e-4 and a["stop_aware"] == a["gross"]
    assert a["limit_filled"] == "0" and float(a["limit_result"]) == 0.0
    assert float(b["gross"]) < 0 and float(b["stop_aware"]) == -s.STOP
    assert b["limit_filled"] == "1" and float(b["limit_result"]) == -s.STOP
    assert "WATCHLIST" in text and "DDD" in text and "THIN" not in text.split("FORWARD SHADOW")[0]
    assert "VERDICT: KEEP SHADOW" in text


def test_days_before_the_study_date_are_reference_only(tmp_path, capsys):
    f, out = _folder(tmp_path), str(tmp_path / "log.csv")
    s.main([f, "--out", out])                                   # default forward-from 2026-12-30: every synthetic signal is earlier
    text = capsys.readouterr().out
    ref, fwd = text.split("FORWARD SHADOW")
    assert "signals measured 2" in ref and "no verdict is drawn" in ref and "VERDICT" not in ref
    assert "nothing to measure" in fwd


def test_running_twice_does_not_duplicate_rows(tmp_path):
    f, out = _folder(tmp_path), str(tmp_path / "log.csv")
    s.main([f, "--out", out])
    s.main([f, "--out", out])
    assert len(list(csv.DictReader(open(out)))) == 2


def test_outcome_needs_the_next_session():
    row = pd.Series({"signal_day": pd.Timestamp("2026-12-01"), "symbol": "X", "rise": 0.04, "pos": 0.2, "n_Date": pd.NaT, "n_Open": float("nan"),
                     "n_High": float("nan"), "n_Low": float("nan"), "n_Close": float("nan")})
    assert s.outcome(row) is None


def _rows(n_sessions, n_names, value):
    out = []
    for i in range(n_names):
        out.append({"signal_day": "2026-12-01", "trade_day": f"2026-12-{2 + i % n_sessions:02d}", "symbol": f"S{i}", "rise": "0.04", "pos": "0.2", "open": "100", "high": "100",
                    "low": "99", "close": "99", "gross": str(value), "stop_aware": str(value), "limit_filled": "1", "limit_result": str(value)})
    return sorted(out, key=lambda r: r["trade_day"])


def test_verdict_needs_sessions_names_cost_and_no_single_name():
    assert "KEEP SHADOW" in s.summarize(_rows(2, 80, 0.02))                 # 2 sessions
    assert "KEEP SHADOW" in s.summarize(_rows(5, 30, 0.02))                 # 30 names
    assert "KEEP SHADOW" in s.summarize(_rows(5, 80, 0.002))                # 0.2 % does not beat 0.5 % cost
    ok = _rows(5, 80, 0.02)
    assert "CANDIDATE" in s.summarize(ok)
    one = _rows(5, 80, 0.001)
    one[0]["stop_aware"] = one[0]["gross"] = "0.9"                          # one name carries the mean
    assert "KEEP SHADOW" in s.summarize(one) and "without the best name" in s.summarize(one)
    assert "nothing to measure" in s.summarize([])
