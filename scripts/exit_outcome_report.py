#!/usr/bin/env python3
"""exit_outcome_report.py - round 720: the host side of exit_outcome_dhan.py. Reads the closed trades, builds the --exits line and runs the Dhan read inside the
market-data container. Run from ~/stockky-v2 on the VM:

  python3 scripts/exit_outcome_report.py --days 5 --login [--reasons failed_entry,stagnation,stop] [--include-swing] [--out exit_outcome.txt]
  python3 scripts/exit_outcome_report.py --rt-file rt.json --ps-file ps.json --tokens-only        # offline: just print the --exits line

Trades come from the same two read-only GETs as daily_trade_report.py (real-trade /positions/REAL/records, position-stocks /trades/history); swing / overnight
trades are left out unless --include-swing (their exit is not an intraday exit). --reasons keeps only exits whose reason contains one of the comma separated words
(default: every exit, so the table can compare early exits with eod_squareoff / target_hit). `docker compose exec -T market-data-service python - ...` then reads
Dhan 1-minute candles: nothing is written, no order is placed. Needs the market-data container to be up. TOKEN may be set in the environment instead of --login.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daily_trade_report as d  # noqa: E402


def build_tokens(rows: List[Dict[str, Any]], reasons: Optional[List[str]] = None, include_swing: bool = False) -> List[str]:
    """One DAY:SYMBOL:HH:MM:REASON token per closed trade (exit time in IST; a short position is SYMBOL@SHORT). Oldest first. Swing trades are left out by default."""
    words = [w.strip().lower() for w in (reasons or []) if w.strip()]
    out = []
    for r in sorted(rows, key=lambda x: x["exit"]):
        if r.get("swing") and not include_swing:
            continue
        reason = str(r.get("reason") or "-").replace(" ", "_")
        if words and not any(w in reason.lower() for w in words):
            continue
        sym = str(r["symbol"]).replace(" ", "").replace(":", "")
        if not sym or sym == "?":
            continue
        if str(r.get("side") or "").upper() == "SHORT":
            sym += "@SHORT"                                  # round 723 (E743): exit_outcome_dhan reads the move from the position's side
        out.append(f"{r['day']}:{sym}:{r['exit'].strftime('%H:%M')}:{reason}")
    return out


def run_in_container(tokens: List[str], extra: List[str], root: Path, runner: Callable[..., Any] = subprocess.run, timeout: int = 3600) -> subprocess.CompletedProcess:
    cmd = ["docker", "compose", "exec", "-T", "market-data-service", "python", "-", "--exits", " ".join(tokens)] + extra
    with open(root / "scripts" / "exit_outcome_dhan.py", "rb") as fh:
        return runner(cmd, stdin=fh, capture_output=True, text=True, cwd=str(root), timeout=timeout)


def load_rows(a: argparse.Namespace, notes: List[str]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if a.rt_file:
        for f in a.rt_file:
            rows += d.rows_from_rt(json.load(open(f, encoding="utf-8")), "all")
    elif not a.no_rt:
        try:
            if not a.token:
                notes.append("real-trade: no admin token (--login / TOKEN), skipped")
            else:
                rows += d.rows_from_rt(d._get(f"{a.rt_url.rstrip('/')}/positions/REAL/records?days={max(1, min(a.days, 60))}&limit=1000&include_imported=true", a.token), "all")
        except Exception as e:  # noqa: BLE001
            notes.append(f"real-trade: could not read ({type(e).__name__}: {e})")
    if a.ps_file:
        for f in a.ps_file:
            rows += d.rows_from_ps(json.load(open(f, encoding="utf-8")))
    elif not a.no_ps:
        try:
            rows += d.rows_from_ps(d._get(f"{a.ps_url.rstrip('/')}/trades/history?limit=1000"))
        except Exception as e:  # noqa: BLE001
            notes.append(f"position-stocks: could not read ({type(e).__name__}: {e})")
    return d.dedupe(rows)


def main(argv: Optional[List[str]] = None, runner: Callable[..., Any] = subprocess.run) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--rt-url", default=os.environ.get("REAL_TRADE_URL", "http://127.0.0.1:8005"))
    ap.add_argument("--ps-url", default=os.environ.get("POSITION_STOCKS_URL", "http://127.0.0.1:8006"))
    ap.add_argument("--token", default=os.environ.get("TOKEN", ""))
    ap.add_argument("--login", action="store_true", help="ask for the admin username and password (hidden) and log in to real-trade-service")
    ap.add_argument("--rt-file", action="append", default=[])
    ap.add_argument("--ps-file", action="append", default=[])
    ap.add_argument("--no-rt", action="store_true")
    ap.add_argument("--no-ps", action="store_true")
    ap.add_argument("--reasons", default="", help="comma separated words; keep exits whose reason contains one (default: all)")
    ap.add_argument("--include-swing", action="store_true")
    ap.add_argument("--max-exits", type=int, default=150, help="newest N exits only (Dhan is asked 1 name per --pause seconds)")
    ap.add_argument("--target", type=float, default=1.5)
    ap.add_argument("--stop", type=float, default=1.0)
    ap.add_argument("--help-pct", type=float, default=0.3)
    ap.add_argument("--min-n", type=int, default=8)
    ap.add_argument("--pause", type=float, default=2.0)
    ap.add_argument("--tokens-only", action="store_true", help="print the --exits line and stop (no docker)")
    ap.add_argument("--out", default="")
    ap.add_argument("--as-of", default="", help="treat this ISO time as 'now' (tests)")
    a = ap.parse_args(argv)
    if a.login and not a.token and not a.rt_file and not a.no_rt:
        a.token = d._login(a.rt_url)
    notes: List[str] = []
    rows = load_rows(a, notes)
    now = (d.parse_ts(a.as_of) or d.datetime.now(d.IST)).astimezone(d.IST)
    rows = [r for r in rows if r["exit"] >= now - timedelta(days=max(1, a.days)) and (not a.as_of or r["exit"] <= now)]   # round 724
    tokens = build_tokens(rows, [w for w in a.reasons.split(",") if w.strip()], a.include_swing)
    if len(tokens) > a.max_exits:
        notes.append(f"{len(tokens)} exits found, only the newest {a.max_exits} are priced (--max-exits)")
        tokens = tokens[-a.max_exits:]
    for n in notes:
        print(f"NOTE: {n}", file=sys.stderr)
    if not tokens:
        print("no closed trades to price in the window (check --days / --reasons / login)")
        return 1
    if a.tokens_only:
        print(" ".join(tokens))
        return 0
    extra = ["--target", str(a.target), "--stop", str(a.stop), "--help-pct", str(a.help_pct), "--min-n", str(a.min_n), "--pause", str(a.pause)]
    try:
        p = run_in_container(tokens, extra, HERE.parent, runner)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"could not run docker compose exec ({type(e).__name__}: {e}); is the market-data container up and are you in the repo root?")
        return 3
    text = (p.stdout or "") + (("\n" + p.stderr) if p.stderr and p.returncode else "")
    print(text)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    return 0 if p.returncode == 0 else 3


if __name__ == "__main__":
    sys.exit(main())
