#!/usr/bin/env python3
"""Round 745: READ-ONLY shadow study of one short-side next-day signal. It places no order, reads no database and changes no setting.

Signal (found on day S, liquid names only): the stock closed UP >= 3 % on S but in the BOTTOM 30 % of S's high-low range, price > Rs 20, average
daily turnover >= Rs 10 crore. Idea: next session (T) is shorted open -> close. 30 Dec 2026 simulation on 10 years of NSE daily data
(scripts/sims/sim_intraday.py, section 3): about +0.57 % gross, win 62 %, ~0.07 % net at 0.5 % round-trip cost, ~0.27 % net at 0.3 %.
That is a historical result with survivorship bias, NOT proof, and it is weaker lately: the same signal gave about +0.31 % gross in 2025-26 (591 signals),
which is break-even at a 0.3 % cost and negative at 0.5 %. This script checks whether anything is left in the days AFTER the study.

What it prints:
  1. WATCHLIST: the names that meet the signal on the latest day in the data (what a short on the next session would have been).
  2. SHADOW RESULTS: every earlier signal whose next session is in the data, as a cumulative CSV (eod_out/short_fade_shadow_log.csv, de-duplicated
     by signal day + symbol, so you can run it every evening). Three readings per signal:
       gross        short open -> close
       stop-aware   as gross, but a stop 1.5 % above the open ends it at -1.5 % when the day's high reaches it (the stop is assumed filled)
       limit +0.3 % a SELL limit 0.3 % above the open: filled only when the high reaches it, then the same stop and close
  3. VERDICT in the same spirit as the gate rules, from signals on or after --forward-from (default 2026-12-30, the study date) only, because
     earlier days are in-sample: needs >= 3 sessions and >= 60 distinct names; the mean after cost must be above zero
     AND stay above zero without the single best name. Anything less = KEEP SHADOW. It never changes live trading by itself.

Usage:
    python3 scripts/short_fade_shadow.py ~/eod2_data/daily                (the daily folder of github.com/BennyThadikaran/eod2_data)
    python3 scripts/short_fade_shadow.py ~/eod2_data/daily --days 60 --out eod_out/short_fade_shadow_log.csv
The data folder is only as fresh as that repository: the last date it reaches is printed first."""
from __future__ import annotations

import argparse
import csv
import os
import sys
from typing import Dict, List, Optional

import pandas as pd

MIN_RISE = 0.03          # the signal day closed up at least 3 %
MAX_POS = 0.30           # ... in the bottom 30 % of its range
MIN_TURNOVER = 1e8       # average daily turnover, Rs 10 crore
MIN_PRICE = 20.0
STOP = 0.015             # short stop 1.5 % above the entry
LIMIT_UP = 0.003         # passive SELL limit 0.3 % above the open
MAX_ABS_OC = 0.20        # a bigger open -> close move is a split / circuit artefact in daily data
COSTS = (0.003, 0.005)   # round-trip cost: passive limit entry / market entry
NOT_STOCKS = ("nifty", "bees", "etf", "liquid", "gold", "silver")
LOG_COLS = ["signal_day", "trade_day", "symbol", "rise", "pos", "open", "high", "low", "close", "gross", "stop_aware", "limit_filled", "limit_result"]
NEED_SESSIONS, NEED_NAMES = 3, 60


def _skip(name: str) -> bool:
    n = name.lower()
    return " " in n or any(k in n for k in NOT_STOCKS) or n.endswith("_sme")


def load_daily(folder: str, keep_rows: int) -> pd.DataFrame:
    frames = []
    for f in sorted(os.listdir(folder)):
        if not f.endswith(".csv") or _skip(f[:-4]):
            continue
        try:
            df = pd.read_csv(os.path.join(folder, f), usecols=lambda c: c in ("Date", "Open", "High", "Low", "Close", "Volume", "Series"), parse_dates=["Date"])
        except Exception:
            continue
        if "Series" in df.columns:
            df = df[df["Series"].isna() | (df["Series"] == "EQ")]
        df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"]).tail(keep_rows)
        if len(df) < 25:
            continue
        df = df.copy()
        df["symbol"] = f[:-4].upper()
        frames.append(df)
    if not frames:
        raise SystemExit(f"no daily csv files read from {folder}")
    return pd.concat(frames, ignore_index=True).sort_values(["symbol", "Date"]).reset_index(drop=True)


def find_signals(d: pd.DataFrame) -> pd.DataFrame:
    """One row per (symbol, signal day) with the next session's bar (NaN when that session is not in the data yet)."""
    g = d.groupby("symbol", sort=False)
    d = d.copy()
    d["prev_close"] = g["Close"].shift(1)
    d["rise"] = d["Close"] / d["prev_close"] - 1
    rng = d["High"] - d["Low"]
    d["pos"] = (d["Close"] - d["Low"]) / rng.where(rng > 0)
    d["turnover20"] = (d["Close"] * d["Volume"]).groupby(d["symbol"]).transform(lambda x: x.rolling(20).mean())
    for col in ("Date", "Open", "High", "Low", "Close"):
        d["n_" + col] = g[col].shift(-1)
    sig = d[(d["rise"] >= MIN_RISE) & (d["pos"] <= MAX_POS) & (d["turnover20"] >= MIN_TURNOVER) & (d["Close"] > MIN_PRICE)]
    return sig.rename(columns={"Date": "signal_day"})


def outcome(row) -> Optional[Dict[str, object]]:
    """Result of shorting the next session; None when that session is missing or looks like a data artefact."""
    o, h, c = row["n_Open"], row["n_High"], row["n_Close"]
    if pd.isna(o) or pd.isna(row["n_Date"]) or o <= 0:
        return None
    oc = c / o - 1
    if abs(oc) > MAX_ABS_OC:
        return None
    gross = -oc
    stop_aware = -STOP if h >= o * (1 + STOP) else gross
    lim = o * (1 + LIMIT_UP)
    filled = bool(h >= lim)
    if filled:
        limit_result = -STOP if h >= lim * (1 + STOP) else -(c / lim - 1)
    else:
        limit_result = 0.0
    return {"signal_day": row["signal_day"].strftime("%Y-%m-%d"), "trade_day": row["n_Date"].strftime("%Y-%m-%d"), "symbol": row["symbol"],
            "rise": round(float(row["rise"]), 5), "pos": round(float(row["pos"]), 4), "open": float(o), "high": float(h), "low": float(row["n_Low"]),
            "close": float(c), "gross": round(float(gross), 5), "stop_aware": round(float(stop_aware), 5), "limit_filled": int(filled),
            "limit_result": round(float(limit_result), 5)}


def read_log(path: str) -> List[Dict[str, str]]:
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def merge_log(path: str, new_rows: List[Dict[str, object]]) -> List[Dict[str, str]]:
    have = {(r["signal_day"], r["symbol"]): r for r in read_log(path)}
    for r in new_rows:
        have.setdefault((r["signal_day"], r["symbol"]), {k: str(v) for k, v in r.items()})
    rows = sorted(have.values(), key=lambda r: (r["trade_day"], r["symbol"]))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, LOG_COLS)
        w.writeheader()
        w.writerows(rows)
    return rows


def _mean(xs: List[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def summarize(rows: List[Dict[str, str]], verdict: bool = True) -> str:
    out: List[str] = []
    if not rows:
        return "no signal with a finished next session yet: nothing to measure" + (" (KEEP SHADOW)" if verdict else "")
    gross = [float(r["gross"]) for r in rows]
    sa = [float(r["stop_aware"]) for r in rows]
    lim = [float(r["limit_result"]) for r in rows]
    filled = [r for r in rows if r["limit_filled"] == "1"]
    sessions = len({r["trade_day"] for r in rows})
    names = len({r["symbol"] for r in rows})
    stopped = sum(1 for a, b in zip(sa, gross) if a != b)
    out.append(f"signals measured {len(rows)}   sessions {sessions}   distinct names {names}   first {rows[0]['trade_day']}  last {rows[-1]['trade_day']}")
    out.append(f"short open->close: mean gross {100*_mean(gross):+.2f}%   win {100*sum(1 for x in gross if x > 0)/len(gross):.0f}%   stop 1.5% would have fired on {stopped} of {len(rows)}")
    out.append(f"stop-aware mean {100*_mean(sa):+.2f}%   after cost 0.3% {100*(_mean(sa)-0.003):+.2f}%   after cost 0.5% {100*(_mean(sa)-0.005):+.2f}%")
    best = max(range(len(sa)), key=lambda i: sa[i])
    rest = sa[:best] + sa[best + 1:]
    out.append(f"without the single best name ({rows[best]['symbol']} {rows[best]['trade_day']} {100*sa[best]:+.2f}%): stop-aware mean {100*_mean(rest):+.2f}%   after 0.5% {100*(_mean(rest)-0.005):+.2f}%")
    out.append(f"limit +0.3% entry: filled {len(filled)} of {len(rows)} ({100*len(filled)/len(rows):.0f}%)   mean over ALL signals {100*_mean(lim):+.2f}%   after 0.3% on the filled ones "
               f"{100*(_mean([float(r['limit_result']) for r in filled]) - 0.003):+.2f}%" if filled else "limit +0.3% entry: never filled")
    if not verdict:
        out.append("(in-sample reference: no verdict is drawn from days the idea was already studied on)")
        return "\n".join(out)
    reasons = []
    if sessions < NEED_SESSIONS:
        reasons.append(f"only {sessions} session(s), need {NEED_SESSIONS}")
    if names < NEED_NAMES:
        reasons.append(f"only {names} distinct names, need {NEED_NAMES}")
    if _mean(sa) - 0.005 <= 0:
        reasons.append(f"stop-aware mean {100*_mean(sa):+.2f}% does not beat cost 0.5% (a passive entry would need 0.3%: {100*(_mean(sa)-0.003):+.2f}%)")
    if _mean(rest) - 0.005 <= 0:
        reasons.append("without the best name the mean does not beat cost 0.5%")
    out.append("VERDICT: " + ("KEEP SHADOW - " + "; ".join(reasons) if reasons else "CANDIDATE - the evidence conditions are met; a live trial is a separate, explicit decision"))
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", help="eod2_data/daily")
    p.add_argument("--days", type=int, default=60, help="how many recent sessions of each file to read (default 60)")
    p.add_argument("--out", default=os.path.join("eod_out", "short_fade_shadow_log.csv"))
    p.add_argument("--forward-from", default="2026-12-30", help="only signals on or after this day count for the verdict (the study date); earlier ones are in-sample reference")
    a = p.parse_args(argv)
    d = load_daily(a.folder, max(a.days + 25, 45))
    last = d["Date"].max()
    print(f"SHORT-FADE SHADOW (read only, no order is ever placed)   data reaches {last.date()}   symbols {d['symbol'].nunique()}")
    sig = find_signals(d)
    sessions = sorted(d["Date"].unique())
    sig = sig[sig["signal_day"] >= sessions[max(0, len(sessions) - a.days)]]     # files with sparse rows would otherwise reach back years
    fresh = sig[sig["signal_day"] == last]
    print(f"\n=== WATCHLIST for the next session after {last.date()} ({len(fresh)} names) ===")
    for _, r in fresh.sort_values("rise", ascending=False).iterrows():
        print(f"  {r['symbol']:<12} rose {100*r['rise']:+5.1f}%  closed at {100*r['pos']:3.0f}% of its range  close {r['Close']:.2f}")
    done = [o for o in (outcome(r) for _, r in sig[sig["signal_day"] < last].iterrows()) if o]
    rows = merge_log(a.out, done)
    hist = [r for r in rows if r["signal_day"] < a.forward_from]
    fwd = [r for r in rows if r["signal_day"] >= a.forward_from]
    print(f"\n=== IN-SAMPLE REFERENCE: signals before {a.forward_from} (log {a.out}: {len(rows)} rows, {len(done)} read now) ===")
    print(summarize(hist, verdict=False))
    print(f"\n=== FORWARD SHADOW: signals from {a.forward_from} on (this is what counts) ===")
    print(summarize(fwd))
    print("\nThis describes what already happened. It never loosens a gate and never changes live trading by itself.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
