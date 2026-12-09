#!/usr/bin/env python3
"""exit_outcome_dhan.py - round 720: what did the price do AFTER an early exit? Uses Dhan 1-minute candles (read-only).

The gate reads (gate_outcome_dhan.py) price names that were REFUSED. Nothing priced names that were SOLD EARLY: failed_entry_exit, stagnation_exit:*,
stop_breach_exit, stop_hit. This script does that, so a change to those rules rests on evidence instead of a guess. Run INSIDE the market-data container:

  docker compose exec -T market-data-service python - --exits "2026-12-04:CUB:10:10:stop_breach_exit 2026-12-04:IREDA:10:30:failed_entry_exit" < scripts/exit_outcome_dhan.py

--exits is a space separated list of DAY:SYMBOL:HH:MM:REASON (exit time IST; REASON may itself contain ':', e.g. stagnation_exit:no_followthrough). A SHORT position is written
SYMBOL@SHORT (round 723): every number is then read from the position's side, so + always means "holding would have paid" (for a short that is the price FALLING after the exit).
scripts/exit_outcome_report.py builds that line from the trade records, so normally you do not type it.

Price at the exit = close of the 1-minute candle that starts at the exit minute. For each exit: the move (percent of that price, in the position's favour) after +15, +30, +60 minutes and at the
day's last candle; the best / worst price of the next 60 minutes; and which came first inside 60 minutes, +--target % or -(--stop) % in the position's favour (a candle that
touches both counts as the stop first). A horizon that runs past the last candle of the day is left empty, never guessed. A symbol Dhan has no candles for is printed as no_data.

Reading (--help-pct 0.3, in the position's favour): at +60 min the position would be worse off by that much or more = HELPED (selling spared a further loss), better off by that much or more = COST
(the sale gave up a rise), else FLAT. Per reason the summary says HELPED / COST / UNCLEAR once there are --min-n exits (fewer = "few").
What it does NOT know: the trade's own stop and target. `worst %` says whether the original stop would have fired first. One day proves nothing: read several sessions.
Writes nothing, places no order. Stdlib only apart from the container's own dhan_data module.
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

HORIZONS = (15, 30, 60)


def parse_exits(text: str) -> Tuple[List[Dict[str, str]], List[str]]:
    """'DAY:SYM:HH:MM:REASON ...' -> (exits, bad tokens). REASON is everything after the fourth ':' and may contain ':'."""
    out, bad = [], []
    for tok in (text or "").split():
        parts = tok.split(":", 4)
        try:
            day, sym, hh, mm = parts[0], parts[1], int(parts[2]), int(parts[3])
            datetime.strptime(day, "%Y-%m-%d")
            if not sym or not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError(tok)
        except (ValueError, IndexError):
            bad.append(tok)
            continue
        reason = parts[4] if len(parts) > 4 and parts[4] else "-"
        sym, _, side = sym.partition("@")
        if not sym or side.upper() not in ("", "SHORT", "S", "LONG", "L"):
            bad.append(tok)
            continue
        out.append({"day": day, "symbol": sym, "hhmm": f"{hh:02d}:{mm:02d}", "reason": reason, "side": "SHORT" if side.upper() in ("SHORT", "S") else "LONG"})
    return out, bad


def outcome_after(candles: List[Dict[str, Any]], hhmm: str, target_pct: float = 1.5, stop_pct: float = 1.0, help_pct: float = 0.3, side: str = "LONG") -> Optional[Dict[str, Any]]:
    """candles: [{date:'YYYY-MM-DD HH:MM', open, high, low, close}] ascending. None when the exit minute is not covered.
    Every percentage is from the POSITION's side (round 723): for a SHORT a falling price is +, so best = the lowest low, worst = the highest high, and HELPED / COST mean the same
    thing for both sides."""
    idx = next((i for i, c in enumerate(candles) if str(c["date"])[11:16] >= hhmm), None)
    if idx is None:
        return None
    px0 = float(candles[idx]["close"])
    if px0 <= 0:
        return None
    short = str(side or "").upper() in ("SHORT", "S")
    sgn = -1.0 if short else 1.0

    def _pv(price: float) -> float:
        return sgn * (price / px0 - 1.0) * 100.0

    def _mv(i: int) -> Optional[float]:
        return _pv(float(candles[i]["close"])) if i < len(candles) else None

    moves = {h: _mv(idx + h) for h in HORIZONS}
    last = _pv(float(candles[-1]["close"])) if len(candles) > idx + 1 else None
    win = candles[idx + 1: idx + 61]

    def _fav(c: Dict[str, Any]) -> float:                    # the candle's best price for the position, as a percentage
        return _pv(float(c["low"])) if short else _pv(float(c["high"]))

    def _adv(c: Dict[str, Any]) -> float:                    # the candle's worst price for the position
        return _pv(float(c["high"])) if short else _pv(float(c["low"]))

    best = max(_fav(c) for c in win) if win else None
    worst = min(_adv(c) for c in win) if win else None
    first = "neither"
    for c in win:                                   # stop wins a tie: a candle that touches both is not credited as a target
        if _adv(c) <= -abs(stop_pct):
            first = "stop"
            break
        if _fav(c) >= abs(target_pct):
            first = "target"
            break
    m60 = moves[60]
    if m60 is None:
        verdict = "n/a"
    elif m60 <= -abs(help_pct):
        verdict = "HELPED"
    elif m60 >= abs(help_pct):
        verdict = "COST"
    else:
        verdict = "FLAT"
    return {"px0": px0, "m15": moves[15], "m30": moves[30], "m60": m60, "close": last, "best": best, "worst": worst, "first": first, "verdict": verdict, "side": "SHORT" if short else "LONG"}


def _mean(xs: List[Optional[float]]) -> Optional[float]:
    v = [x for x in xs if x is not None]
    return sum(v) / len(v) if v else None


def trimmed_mean(vals: List[float], k: int = 2) -> Optional[float]:
    """Round 731: the mean of the +60m moves with the `k` most extreme values IN THE DIRECTION OF THE MEAN removed (a mean above zero loses its k highest values, below zero its k
    lowest). Like the gate scorecard's loo: a reading that is only a few exits is not a reading. None when too few values are left."""
    v = sorted(x for x in vals if x is not None)
    if len(v) <= k + 2:
        return None
    m = sum(v) / len(v)
    w = v[:-k] if m > 0 else v[k:]
    return sum(w) / len(w)


def reading(n: int, helped: int, cost: int, mean60: Optional[float], min_n: int, trim60: Optional[float] = None) -> str:
    """HELPED / COST need the mean beyond 0.15 and a majority of exits the same way; round 731: when `trim60` is given it must stay on the same side of zero, otherwise two
    or three big moves made the mean and the reading is UNCLEAR."""
    if n < min_n:
        return "few"
    if mean60 is None:
        return "n/a"
    if mean60 <= -0.15 and helped > cost:
        return "HELPED" if (trim60 is None or trim60 < 0) else "UNCLEAR"
    if mean60 >= 0.15 and cost > helped:
        return "COST" if (trim60 is None or trim60 > 0) else "UNCLEAR"
    return "UNCLEAR"


def summarise(rows: List[Dict[str, Any]], min_n: int = 8) -> List[Dict[str, Any]]:
    """One dict per exit reason (priced rows only), plus an ALL row."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        if r.get("res"):
            groups.setdefault(r["reason"], []).append(r["res"])
            groups.setdefault("ALL", []).append(r["res"])
    out = []
    for reason, rs in sorted(groups.items(), key=lambda kv: (kv[0] == "ALL", -len(kv[1]), kv[0])):
        h = sum(1 for x in rs if x["verdict"] == "HELPED")
        c = sum(1 for x in rs if x["verdict"] == "COST")
        f = sum(1 for x in rs if x["verdict"] == "FLAT")
        m60 = _mean([x["m60"] for x in rs])
        trim = trimmed_mean([x["m60"] for x in rs])
        n60 = sum(1 for x in rs if x["m60"] is not None)      # round 728: an exit after ~14:30 has no +60m (the session ends); it is counted in n but cannot carry the reading
        out.append({"reason": reason, "n": len(rs), "n60": n60, "trim60": trim, "helped": h, "flat": f, "cost": c, "m30": _mean([x["m30"] for x in rs]), "m60": m60,
                    "close": _mean([x["close"] for x in rs]), "tgt": sum(1 for x in rs if x["first"] == "target"), "stp": sum(1 for x in rs if x["first"] == "stop"),
                    "reading": reading(n60, h, c, m60, min_n, trim)})
    return out


def _f(x: Optional[float], w: int = 7) -> str:
    return f"{x:>{w}.2f}" if x is not None else " " * (w - 1) + "-"


def render(rows: List[Dict[str, Any]], args_note: str, min_n: int = 8, bad: Optional[List[str]] = None) -> str:
    L = [f"DHAN 1-MIN EXIT OUTCOMES ({args_note})", "percent of the price at the exit minute, from the position's side: + = holding would have paid (a short, marked (S), gains when the price falls)", ""]
    L.append(f"{'day':<11}{'symbol':<12}{'exit':>6}{'price':>10}{'+15m':>7}{'+30m':>7}{'+60m':>7}{'close':>7}{'best60':>7}{'worst60':>8}  {'first':<9}{'read':<7} reason")
    for r in rows:
        x = r.get("res")
        if x:
            L.append(f"{r['day']:<11}{(r['symbol'] + (' (S)' if x.get('side') == 'SHORT' else '')):<12}{r['hhmm']:>6}{x['px0']:>10.2f}{_f(x['m15'])}{_f(x['m30'])}{_f(x['m60'])}{_f(x['close'])}{_f(x['best'])}{_f(x['worst'], 8)}  {x['first']:<9}{x['verdict']:<7} {r['reason']}")
        else:
            L.append(f"{r['day']:<11}{r['symbol']:<12}{r['hhmm']:>6}{'':>10}  {r.get('note') or 'no_data'}  {r['reason']}")
    if bad:
        L.append("")
        L.append(f"skipped {len(bad)} bad token(s) (want DAY:SYMBOL:HH:MM:REASON): {' '.join(bad[:5])}")
    summ = summarise(rows, min_n)
    L += ["", "BY EXIT REASON (HELPED = at +60 min the price was lower by the --help-pct or more, COST = higher by that much)",
          f"{'reason':<36}{'n':>4}{'HELP':>6}{'FLAT':>6}{'COST':>6}{'avg+30':>8}{'avg+60':>8}{'avgclose':>9}{'trim60':>8}{'tgt1st':>7}{'stp1st':>7}  reading"]
    for s in summ:
        L.append(f"{s['reason']:<36}{s['n']:>4}{s['helped']:>6}{s['flat']:>6}{s['cost']:>6}{_f(s['m30'], 8)}{_f(s['m60'], 8)}{_f(s['close'], 9)}{_f(s.get('trim60'), 8)}{s['tgt']:>7}{s['stp']:>7}  {s['reading']}")
    L += ["", f"'few' = fewer than {min_n} exits: noise. HELPED / COST need the average move at +60 min of at least 0.15 points the same way as the majority of exits, and trim60 (the average with the 2 biggest moves in that direction removed) must stay on the same side of zero.",
          "The price after an exit is not a price you could have held at: the trade's own stop would often have fired first (see worst60). One day proves nothing: read 3+ sessions together."]
    return "\n".join(L)


def run(exits: List[Dict[str, str]], fetch: Callable[[str, str], List[Dict[str, Any]]], target_pct: float, stop_pct: float, help_pct: float,
        pause: float = 1.5, sleep: Callable[[float], None] = time.sleep) -> List[Dict[str, Any]]:
    """Fetch candles once per (day, symbol); a transient failure (timeout / 429) is asked once more after the pass. Returns the exits with `res` or `note`."""
    cache: Dict[Tuple[str, str], Any] = {}
    retry: List[Tuple[str, str]] = []

    def _transient(e: Exception) -> bool:
        t = f"{type(e).__name__} {e}".lower()
        return "timeout" in t or "network" in t or "429" in t or "ratelimit" in t or "connection" in t

    for ex in exits:
        k = (ex["day"], ex["symbol"])
        if k in cache or k in retry:
            continue
        try:
            cache[k] = fetch(*k)
        except Exception as e:  # noqa: BLE001 - report, never guess
            if _transient(e):
                retry.append(k)
            else:
                cache[k] = f"no_data ({type(e).__name__}: {str(e)[:70]})"
        sleep(max(0.0, pause))
    if retry:
        sleep(max(3.0, pause * 2))
    for k in retry:
        try:
            cache[k] = fetch(*k)
        except Exception as e:  # noqa: BLE001
            cache[k] = f"no_data ({type(e).__name__}: {str(e)[:70]})"
        sleep(max(3.0, pause * 2))
    out = []
    for ex in exits:
        v = cache.get((ex["day"], ex["symbol"]))
        row = dict(ex)
        if isinstance(v, list) and v:
            res = outcome_after(v, ex["hhmm"], target_pct, stop_pct, help_pct, ex.get("side", "LONG"))
            if res:
                row["res"] = res
            else:
                row["note"] = "no_data (exit minute not in the candles)"
        else:
            row["note"] = v if isinstance(v, str) else "no_data"
        out.append(row)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--exits", required=True, help="space separated DAY:SYMBOL:HH:MM:REASON")
    ap.add_argument("--target", type=float, default=1.5, help="percent up that counts as the target inside 60 minutes")
    ap.add_argument("--stop", type=float, default=1.0, help="percent down that counts as the stop inside 60 minutes")
    ap.add_argument("--help-pct", type=float, default=0.3, help="the +60 min move that separates HELPED / COST from FLAT")
    ap.add_argument("--min-n", type=int, default=8)
    ap.add_argument("--pause", type=float, default=1.5, help="seconds between names (Dhan answers HTTP 429 when asked too fast)")
    a = ap.parse_args(argv)
    exits, bad = parse_exits(a.exits)
    if not exits:
        print("no valid exits (want DAY:SYMBOL:HH:MM:REASON)")
        return 2
    from dhan_data import history, scrip_master  # only present inside the market-data container
    loaded = scrip_master.ensure_loaded(block=True)   # a fresh python process starts with an EMPTY symbol map
    print("dhan scrip master:", scrip_master.status(), "(loaded)" if loaded else "(NOT loaded: nothing below can be trusted)")

    def fetch(day: str, sym: str) -> List[Dict[str, Any]]:
        d = datetime.strptime(day, "%Y-%m-%d")
        frm, to = d.replace(hour=9, minute=15), d.replace(hour=15, minute=30)
        try:
            return history.fetch_intraday(sym, "1m", frm, to)
        except Exception as e1:
            if "429" not in str(e1) and "RateLimit" not in type(e1).__name__:
                raise
            time.sleep(5)
            return history.fetch_intraday(sym, "1m", frm, to)

    rows = run(exits, fetch, a.target, a.stop, a.help_pct, a.pause)
    print(render(rows, f"{len(exits)} exits, target {a.target}% / stop {a.stop}% inside 60 min, help {a.help_pct}%", a.min_n, bad))
    return 0


if __name__ == "__main__":
    sys.exit(main())
