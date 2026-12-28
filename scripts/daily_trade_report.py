#!/usr/bin/env python3
"""daily_trade_report.py - group 442: every closed trade of both services, per IST day, with entry time, exit time, hold time and profit / loss.

  python3 scripts/daily_trade_report.py [--days 10] [--rt-url http://127.0.0.1:8005] [--ps-url http://127.0.0.1:8006] [--login | --token T | TOKEN=T]
                                        [--origin all|system|imported] [--min-n 8] [--out daily_trades.txt] [--csv daily_trades.csv]
  python3 scripts/daily_trade_report.py --rt-file rt_2026-10-18.json --ps-file ps_hist.json        # offline, from saved exports

Sources (read-only GETs):
  real-trade-service      GET /positions/REAL/records?days=N&limit=1000&include_imported=true   (admin bearer token; the same record as records_report.py)
  position-stocks-service GET /trades/history?limit=1000                                       (settled trades only: a real exit price and P&L)
Rows: one per closed trade -> day (IST close date), service, symbol, entry HH:MM, exit HH:MM, held, P&L (NET of charges for both services; E231: position-stocks' realized P&L is before charges, so its row's own charges are subtracted),
return %, exit reason. Then totals per day and, over the whole period, by entry hour, exit hour, hold length and exit reason, with the best and worst trades.
A bucket under --min-n trades is marked "(few)": a negative hour with 3 trades is not a finding. Nothing here changes a setting or a trade.
Round 595: a FAILED-ENTRY EXITS block (entry time against 09:20 / 09:45) and a NOTE line for records left out (origin / unbooked / no time).
Exit 0 = report written; 1 = no trades found. Stdlib only.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

IST = timezone(timedelta(hours=5, minutes=30))
HOLD_BUCKETS = (("< 15 min", 0, 15), ("15-60 min", 15, 60), ("1-3 h", 60, 180), ("3 h - close", 180, 24 * 60), ("overnight+", 24 * 60, 10 ** 9))


def parse_ts(v: Any) -> Optional[datetime]:
    """ISO string (with or without a zone; no zone = UTC, as the services store it) -> aware datetime."""
    if not v:
        return None
    try:
        s = str(v).strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def num(v: Any) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _row(service: str, tid: Any, sym: Any, opened: Any, closed: Any, pnl: Any, ret: Any, reason: Any, qty: Any = None, origin: str = "system", ret_basis: Optional[str] = None, swing: bool = False, setup: Any = None, feat: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    o, c = parse_ts(opened), parse_ts(closed)
    p = num(pnl)
    if o is None or c is None or p is None:
        return None
    o, c = o.astimezone(IST), c.astimezone(IST)
    return {"service": service, "id": tid, "symbol": str(sym or "?"), "entry": o, "exit": c, "day": c.date().isoformat(),
            "held_min": max(0.0, (c - o).total_seconds() / 60.0), "pnl": p, "ret": num(ret), "reason": str(reason or "-"), "qty": num(qty), "origin": origin, "ret_basis": ret_basis, "swing": bool(swing), "setup": setup, "feat": feat or {}}


def is_unbooked(r: Dict[str, Any]) -> bool:
    """2026-10-20: a record with P&L exactly 0 and no return % has no real fill behind it (reconcile / ghost close, e.g. HDFCLIFE closed at
    08:57 before the open). It is not a trade: counting it as a non-losing day reset the losing streak and flipped service_advice."""
    pnl = r.get("net_pnl") if r.get("net_pnl") is not None else r.get("gross_pnl")
    return num(pnl) == 0.0 and num(r.get("return_pct")) is None


_FEAT_NUM = ("conviction", "entry_slippage_pct", "entry_vs_catalyst_pct", "imbalance_5", "tier")
_FEAT_CAT = ("source_tab", "decision_label", "catalyst_type", "stop_basis", "entry_bucket_ist")


def _entry_feat(r: Dict[str, Any]) -> Dict[str, Any]:
    """Round 742: the entry-time fields of a records row (known when the order was sent), kept on the report row for the failed-entry features table. Missing = absent."""
    f: Dict[str, Any] = {}
    for k in _FEAT_NUM:
        v = num(r.get(k))
        if v is not None:
            f[k] = v
    for k in _FEAT_CAT:
        v = r.get(k)
        if v not in (None, ""):
            f[k] = str(v)
    return f


def rows_from_rt(doc: Any, origin: str = "all", drops: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
    """`drops` (round 595, optional): filled with how many records were left out and why (origin filter, unbooked, no time / P&L), so a count that differs
    from another screen can be explained instead of guessed."""
    recs = doc.get("records") if isinstance(doc, dict) else doc
    out = []
    for r in recs or []:
        if not isinstance(r, dict):
            continue
        og = str(r.get("origin") or "system")
        if origin != "all" and og != origin:
            if drops is not None:
                drops["origin"] = drops.get("origin", 0) + 1
                drops.setdefault("origin_names", {})
                drops["origin_names"][og] = drops["origin_names"].get(og, 0) + 1
            continue
        if is_unbooked(r):
            if drops is not None:
                drops["unbooked"] = drops.get("unbooked", 0) + 1
            continue
        pnl = r.get("net_pnl") if r.get("net_pnl") is not None else r.get("gross_pnl")
        # round 714 (E736): the swing lane (E132) holds positions overnight on purpose; mark its trades so one carried position does not read as an intraday day.
        # `setup` is the records feed's setup stamp (None = the entry carried no matched setup, or an import): the failed-entry table shows it.
        _sw = (str(r.get("source_tab") or "").lower() == "swing"
               or str(r.get("decision_label") or r.get("entry_decision_label") or "").upper() == "SWING_MOMENTUM")
        x = _row("real-trade", r.get("position_id"), r.get("symbol"), r.get("opened_at"), r.get("closed_at"), pnl, r.get("return_pct"), r.get("exit_reason"),
                 r.get("quantity"), og, r.get("return_basis"), _sw, r.get("setup"), _entry_feat(r))
        if x:
            out.append(x)
        elif drops is not None:
            drops["no_time_or_pnl"] = drops.get("no_time_or_pnl", 0) + 1
    return out


def drops_note(drops: Dict[str, Any]) -> Optional[str]:
    """Round 595: one NOTE line for the records rows_from_rt left out (None when nothing was dropped)."""
    parts = []
    if drops.get("origin"):
        names = ", ".join(f"{k} {v}" for k, v in sorted((drops.get("origin_names") or {}).items()))
        parts.append(f"{drops['origin']} by --origin ({names})")
    if drops.get("unbooked"):
        parts.append(f"{drops['unbooked']} unbooked (P&L 0, no return %)")
    if drops.get("no_time_or_pnl"):
        parts.append(f"{drops['no_time_or_pnl']} with no open / close time or P&L")
    return ("real-trade: records left out: " + "; ".join(parts) + " (rerun with --origin all to see the origin ones)") if parts else None


_PS_BAD = ("ERROR", "REJECTED", "PENDING_RECONCILE", "OPEN", "PENDING")


def rows_from_ps(doc: Any) -> List[Dict[str, Any]]:
    trades = doc.get("trades") if isinstance(doc, dict) else doc
    out = []
    for r in trades or []:
        if not isinstance(r, dict):
            continue
        st = str(r.get("status") or "").upper()
        if st in _PS_BAD or r.get("exit_price") is None or r.get("realized_pnl") is None:
            continue
        if str(r.get("window_source") or "").upper() == "PROBE":
            continue   # E257: the 1-share Dhan SELL probe is a wiring test, not a trade; counted, it adds a fake row to wins, losses and the on/off sample
        ep, xp = num(r.get("entry_price")), num(r.get("exit_price"))
        ret = ((xp - ep) / ep * 100.0) if ep and xp is not None else None
        if ret is not None and str(r.get("side") or "").upper() in ("SHORT", "SELL"):
            ret = -ret   # E257: a short earns when the price falls; the return column was computed as if every row were a long
        # E231: position-stocks' realized_pnl is GROSS (before charges) while real-trade's net_pnl is net; the two were summed as if alike. Subtract the row's
        # own round-trip charges (null on an unbookable row -> left as is). Win / loss is counted on this net figure.
        ch = num(r.get("charges"))
        pnl = num(r.get("realized_pnl"))
        if pnl is not None and ch is not None:
            pnl = round(pnl - ch, 2)
        reason = r.get("exit_reason") or st.lower()
        rule = str(r.get("exit_rule") or "").strip().lower()
        if st == "STAGNATION_EXIT" and rule:
            reason = f"{reason}:{rule}"   # E231: stagnation_exit:flat_band | stagnation_exit:no_followthrough (older rows carry no rule)
        x = _row("position-stocks", r.get("id"), r.get("symbol"), r.get("opened_at"), r.get("closed_at"), pnl, ret,
                 reason, r.get("quantity"))
        if x:
            x["side"] = "SHORT" if str(r.get("side") or "").upper() in ("SHORT", "SELL") else "LONG"   # round 723 (E743): exit_outcome_report prices a short the other way round
            out.append(x)
    return out


def dedupe(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen, out = set(), []
    for r in rows:
        k = (r["service"], r["id"], r["symbol"], r["entry"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


# ---------------------------------------------------------------- stats
def stats(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(rows)
    pn = [r["pnl"] for r in rows]
    wins = sum(1 for x in pn if x > 0)
    losses = sum(1 for x in pn if x < 0)
    rets = [r["ret"] for r in rows if r["ret"] is not None]
    return {"n": n, "wins": wins, "losses": losses, "win_pct": round(100.0 * wins / n, 1) if n else None, "net": round(sum(pn), 2),
            "avg": round(sum(pn) / n, 2) if n else None, "avg_ret": round(sum(rets) / len(rets), 3) if rets else None}


def group(rows: List[Dict[str, Any]], keyf) -> Dict[Any, Dict[str, Any]]:
    d: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        d[keyf(r)].append(r)
    return {k: stats(v) for k, v in d.items()}


# round 570: the exits that ARE the stop. The flag used to know three spellings (stop_hit, STOP_HIT, STOP_BREACH_EXIT) and missed broker_stop (the stop order at Dhan, which is how
# most real stops fill while BROKER_STOP is on), emergency_gap_down and trail_stop_approx. real-trade's own list is trade_records.STOP_REASONS (group 394); time_stop is NOT a price stop.
STOP_FAMILY = frozenset({"stop", "stop_hit", "stop_loss", "stop_breach_exit", "broker_stop", "emergency_gap_down", "trail_stop_approx"})


def is_stop_reason(reason: Any) -> bool:
    return str(reason or "").strip().lower().split(":")[0] in STOP_FAMILY


def hold_bucket(minutes: float) -> str:
    for name, lo, hi in HOLD_BUCKETS:
        if lo <= minutes < hi:
            return name
    return HOLD_BUCKETS[-1][0]


def fmt_hold(m: float) -> str:
    if m < 90:
        return f"{m:.0f}m"
    if m < 24 * 60:
        return f"{m / 60:.1f}h"
    return f"{m / 1440:.1f}d"


def money(x: Optional[float]) -> str:
    return "-" if x is None else f"{x:+,.0f}"


def pct(x: Optional[float]) -> str:
    return "-" if x is None else f"{x:+.2f}"


def _table(title: str, g: Dict[Any, Dict[str, Any]], order, min_n: int, label: str) -> List[str]:
    L = [title, f"{label:<14}{'trades':>7}{'win %':>8}{'net P&L':>12}{'avg P&L':>10}{'avg ret %':>11}", "-" * 62]
    for k in order:
        s = g[k]
        few = " (few)" if s["n"] < min_n else ""
        L.append(f"{str(k):<14}{s['n']:>7}{(s['win_pct'] if s['win_pct'] is not None else '-')!s:>8}{money(s['net']):>12}{money(s['avg']):>10}{pct(s['avg_ret']):>11}{few}")
    return L + [""]


def is_failed_entry(reason: Any) -> bool:
    """Round 595: the failed-entry exit in any spelling (failed_entry_exit, Failed entry exit, FAILED_ENTRY)."""
    t = str(reason or "").lower().replace("_", " ").replace("-", " ")
    return "failed entry" in t


def failed_entry_section(rows: List[Dict[str, Any]], cuts: tuple = ("09:20", "09:45")) -> List[str]:
    """Round 595: every failed-entry exit with its entry time, then a count by entry time against the round 591 / 589 clock cuts (before 09:20 / 09:20 to 09:45 / after),
    and what the other trades of the same service did in the same entry minute window (so one batch that mostly failed but partly won is visible). Empty list when none."""
    fe = [r for r in rows if is_failed_entry(r["reason"])]
    if not fe:
        return []
    def mins(r): return r["entry"].hour * 60 + r["entry"].minute
    c1, c2 = (int(x[:2]) * 60 + int(x[3:5]) for x in cuts)
    L = ["", "=" * 100, "FAILED-ENTRY EXITS (entry time against the 09:20 / 09:45 cuts)", "=" * 100]
    L.append(f"  {'service':<16}{'symbol':<14}{'entry':>6}{'exit':>7}{'held':>7}{'P&L':>10}  setup")
    for r in sorted(fe, key=lambda r: r["entry"]):
        L.append(f"  {r['service']:<16}{r['symbol']:<14}{r['entry'].strftime('%H:%M'):>6}{r['exit'].strftime('%H:%M'):>7}{fmt_hold(r['held_min']):>7}{money(r['pnl']):>10}  {setup_word(r)}")   # round 714: matched setup or none
    buckets = (("before " + cuts[0], lambda m: m < c1), (f"{cuts[0]} to {cuts[1]}", lambda m: c1 <= m < c2), ("from " + cuts[1], lambda m: m >= c2))
    L.append("")
    for name, f in buckets:
        b = [r for r in fe if f(mins(r))]
        L.append(f"  entered {name:<14} {len(b):>3} failed entries  net {money(sum(r['pnl'] for r in b))}")
    sibs = [r for r in rows if not is_failed_entry(r["reason"]) and any(r["service"] == x["service"] and abs(mins(r) - mins(x)) <= 5 for x in fe)]
    if sibs:
        L.append("  same service, entered within 5 min of a failed entry, did not fail: " + ", ".join(f"{r['symbol']} {r['entry'].strftime('%H:%M')} {money(r['pnl'])} ({r['reason']})" for r in sibs))
    return L


# round 735: SHADOW reads (description only, no rule is changed and nothing is replayed live). The 16 Dec review showed 55 trades entered in the 10:00 hour for -231 (win 30.9%) and
# many closes inside the zone where charges (about 0.25-0.30 % a round trip) decide the sign. These two tables put those two questions next to each other every day so that a
# rule change can be judged on many sessions, not on one. A cut here is a "what if no trade had been entered before HH:MM": it removes trades, it cannot show what a later entry
# would have done (the price at 10:30 is not the price at 10:00).
SHADOW_CUTS = ("09:45", "10:00", "10:15", "10:30", "11:00")
SHADOW_SLICE_MIN = 30
RET_ZONES = (("<= -1.0", None, -1.0), ("-1.0..-0.3", -1.0, -0.3), ("-0.3..+0.3 *", -0.3, 0.3), ("+0.3..+1.0", 0.3, 1.0), (">= +1.0", 1.0, None))


def _entry_min(r: Dict[str, Any]) -> int:
    return r["entry"].hour * 60 + r["entry"].minute


def _hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def _ret_zone(x: float) -> str:
    for name, lo, hi in RET_ZONES:
        if (lo is None or x > lo) and (hi is None or x <= hi):
            return name
    return RET_ZONES[-1][0]


def shadow_section(rows: List[Dict[str, Any]], min_n: int = 8) -> List[str]:
    """Round 735: (1) entries by 30-minute slice and the "no entries before HH:MM" what-if, (2) closes by return zone. Intraday rows only (the caller passes them). Empty when no rows."""
    rows = [r for r in rows if r.get("entry") is not None]
    if not rows:
        return []
    L = ["=" * 100, "SHADOW READS (description only: no rule changes from one session; see the evidence conditions in the gate summary)", "=" * 100, ""]
    g = group(rows, lambda r: (_entry_min(r) // SHADOW_SLICE_MIN) * SHADOW_SLICE_MIN)
    L += _table(f"Entries by {SHADOW_SLICE_MIN}-minute slice (IST)", {f"{_hhmm(k)}-{_hhmm(k + SHADOW_SLICE_MIN)}": v for k, v in g.items()},
                [f"{_hhmm(k)}-{_hhmm(k + SHADOW_SLICE_MIN)}" for k in sorted(g)], min_n, "entered")
    tot = stats(rows)
    L += ["What if no trade had been ENTERED before the time below (the removed trades only; a later entry is not simulated):",
          f"{'no entry before':<17}{'removed':>8}{'removed net':>13}{'kept':>7}{'kept net':>11}{'kept win %':>12}", "-" * 68]
    for c in SHADOW_CUTS:
        cm = int(c[:2]) * 60 + int(c[3:5])
        gone = [r for r in rows if _entry_min(r) < cm]
        kept = [r for r in rows if _entry_min(r) >= cm]
        ks = stats(kept)
        few = " (few)" if len(gone) < min_n else ""
        L.append(f"{c:<17}{len(gone):>8}{money(sum(r['pnl'] for r in gone)):>13}{ks['n']:>7}{money(ks['net']):>11}{(ks['win_pct'] if ks['win_pct'] is not None else '-')!s:>12}{few}")
    L += [f"{'(all trades)':<17}{0:>8}{money(0.0):>13}{tot['n']:>7}{money(tot['net']):>11}{(tot['win_pct'] if tot['win_pct'] is not None else '-')!s:>12}", ""]
    zr = [r for r in rows if r.get("ret") is not None and r["ret"] == r["ret"] and abs(r["ret"]) != float("inf")]   # a nan / inf return belongs in no zone
    if zr:
        gz = group(zr, lambda r: _ret_zone(r["ret"]))
        L += _table("Closes by return % (* = the zone where about 0.25-0.30 % of round-trip charges decides win or loss)", gz, [z[0] for z in RET_ZONES if z[0] in gz], min_n, "return %")
        skipped = len(rows) - len(zr)
        if skipped:
            L.append(f"({skipped} trade(s) without a return % left out of the zone table)")
    L += ["Shadow reads describe what already happened. A cut stays a candidate only after 3 sessions / 60 trades and a clear gain; it never loosens a gate and never changes live trading by itself.", ""]
    return L



def is_swing_row(r: Dict[str, Any]) -> bool:
    """Round 714 (E736): a swing-lane trade (labelled by the records feed), or any Real Trade position that was carried past its entry day (the lane's overnight hold)."""
    if r.get("swing"):
        return True
    return r.get("service") == "real-trade" and r["entry"].date() != r["exit"].date()


def setup_word(r: Dict[str, Any]) -> str:
    """Round 715: what the Real Trade record's setup stamp says. Real Trade stamps EVERY entry LEGACY_SHORTLIST (it has no setup walk), so the id alone tells nothing:
    show the stamp's trigger (the shortlist label, e.g. 'BUY NOW (no setup)') instead. '-' for a service that sends no stamp, 'no stamp' when the record has none."""
    if r.get("service") != "real-trade":
        return "-"
    st = r.get("setup")
    if not (isinstance(st, dict) and st):
        return "no stamp"
    sid, trig = str(st.get("id") or ""), str(st.get("trigger") or "").strip()
    if sid == "LEGACY_SHORTLIST":
        return ("trigger: " + trig[:40]) if trig else "legacy shortlist, no trigger"
    return ("matched " + (sid or trig or "setup"))[:48]


def trigger_key(r: Dict[str, Any]) -> str:
    """Round 717 (E737): one label per Real Trade entry for the trigger split: the stamp's trigger text (BUY NOW / PREPARE TO BUY ...), 'matched <id>' for a real setup id,
    'no stamp' when the record has none. Same reading as setup_word, without its 'trigger: ' prefix, so the groups are comparable."""
    w = setup_word(r)
    return w[len("trigger: "):] if w.startswith("trigger: ") else w


def trigger_split_section(rows: List[Dict[str, Any]]) -> List[str]:
    """Round 717 (E737): ALL Real Trade trades (swing left out) grouped by entry trigger, with how many of each group ended as a failed entry. Until now the trigger was shown only
    next to failed entries, so 'were the failures the no-setup entries?' could not be answered: the other trades had no label to compare with. Empty list without Real Trade rows."""
    base = [r for r in rows if r.get("service") == "real-trade" and not is_swing_row(r)]
    if not base:
        return []
    g: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in base:
        g[trigger_key(r)].append(r)
    L = ["", "=" * 100, "REAL TRADE BY ENTRY TRIGGER (every trade, swing left out; stamp = entry reason of the record)", "=" * 100]
    L.append(f"  {'trigger':<30}{'trades':>7}{'win %':>8}{'net P&L':>10}{'failed entry':>14}{'failed net':>12}")
    for k in sorted(g, key=lambda k: -len(g[k])):
        b = g[k]
        st = stats(b)
        f = [r for r in b if is_failed_entry(r["reason"])]
        L.append(f"  {k[:29]:<30}{st['n']:>7}{st['win_pct']:>8}{money(st['net']):>10}{len(f):>14}{money(sum(r['pnl'] for r in f)):>12}")
    st = stats(base)
    L.append(f"  {'ALL':<30}{st['n']:>7}{st['win_pct']:>8}{money(st['net']):>10}")
    L.append("  (small groups are noise: read it over several days before moving any rule)")
    return L


# round 736: FAILED-ENTRY FINGERPRINT. Real Trade failed entries (11 in the 15-21 Dec window, 0 % win, -180) were 14 of 32 intraday trades by count and nearly the whole window loss, but
# the report only listed them. This puts failed and other Real Trade entries side by side on what is known at ENTRY time (entry minute, order of the entry inside its day), so a
# pattern (for example "the later the entry in the batch, the more fail") can be seen over several sessions. Description only: no rule, gate or order is touched.
FP_ORDER_BUCKETS = (("1st-3rd entry of the day", 1, 3), ("4th-6th entry of the day", 4, 6), ("7th entry or later", 7, None))
FP_WINDOWS = (("before 09:50", None, 9 * 60 + 50), ("09:50-10:00", 9 * 60 + 50, 10 * 60), ("10:00-10:10", 10 * 60, 10 * 60 + 10), ("10:10 or later", 10 * 60 + 10, None))


def _median_hhmm(rs: List[Dict[str, Any]]) -> str:
    import statistics
    return _hhmm(int(statistics.median([_entry_min(r) for r in rs]))) if rs else "-"


def _median_held(rs: List[Dict[str, Any]]) -> str:
    import statistics
    return fmt_hold(statistics.median([r["held_min"] for r in rs])) if rs else "-"


def failed_entry_features_section(rows: List[Dict[str, Any]], min_n: int = 8) -> List[str]:
    """Round 742 (read-only): Real Trade intraday failed entries against the rest on what was known at entry: the mean of each numeric field and the count of each category.
    Shows '(few)' under 3 trades in a group and says so under min_n failed entries: it is a table to read over several days, not a rule. Empty list without a failed entry."""
    base = [r for r in rows if r.get("service") == "real-trade" and not is_swing_row(r) and r.get("entry") is not None]
    fe = [r for r in base if is_failed_entry(r["reason"])]
    ot = [r for r in base if not is_failed_entry(r["reason"])]
    if not fe:
        return []
    def mean(rs, k):
        v = [r["feat"][k] for r in rs if k in (r.get("feat") or {})]
        return (sum(v) / len(v), len(v)) if len(v) >= 3 else None
    L = ["", "=" * 100, "REAL TRADE FAILED-ENTRY FEATURES (known at entry; failed vs the rest)", "=" * 100]
    L.append(f"  trades: failed entry {len(fe)}, all others {len(ot)}" + (f"   (only {len(fe)} failed entries: read over more days, never as a rule)" if len(fe) < min_n else ""))
    L.append(f"  {'numeric field (mean, n)':<30}{'failed entry':>20}{'all others':>20}")
    for k in _FEAT_NUM:
        a, b = mean(fe, k), mean(ot, k)
        if a is None and b is None:
            continue
        fmt = lambda x: "(few)" if x is None else f"{x[0]:+.2f}  n={x[1]}"
        L.append(f"  {k:<30}{fmt(a):>20}{fmt(b):>20}")
    for k in _FEAT_CAT:
        ca = Counter(r["feat"][k] for r in fe if k in (r.get("feat") or {}))
        cb = Counter(r["feat"][k] for r in ot if k in (r.get("feat") or {}))
        if not ca and not cb:
            continue
        L.append(f"  {k}:")
        for v in sorted(set(ca) | set(cb), key=lambda x: -(ca[x] + cb[x]))[:6]:
            L.append(f"    {v:<28}failed {ca[v]:>3}   others {cb[v]:>3}")
    return L


def failed_fingerprint_section(rows: List[Dict[str, Any]], min_n: int = 8) -> List[str]:
    """Round 736: Real Trade intraday trades, failed entries against the rest: size, win %, net, median entry time and hold, then the failed share by order of entry inside its day
    and by entry window. Empty list without a Real Trade failed entry."""
    base = [r for r in rows if r.get("service") == "real-trade" and not is_swing_row(r) and r.get("entry") is not None]
    if not any(is_failed_entry(r["reason"]) for r in base):
        return []
    rank: Dict[int, int] = {}
    for day in {r["entry"].date() for r in base}:
        for i, r in enumerate(sorted((x for x in base if x["entry"].date() == day), key=lambda x: (x["entry"], str(x["symbol"]))), 1):
            rank[id(r)] = i
    L = ["", "=" * 100, "REAL TRADE FAILED-ENTRY FINGERPRINT (failed vs the rest; what is known at entry only)", "=" * 100]
    L.append(f"  {'group':<14}{'trades':>7}{'win %':>8}{'net P&L':>10}{'avg ret %':>11}{'median entry':>14}{'median held':>13}")
    for name, rs in (("failed entry", [r for r in base if is_failed_entry(r["reason"])]), ("all others", [r for r in base if not is_failed_entry(r["reason"])])):
        if not rs:
            continue
        st = stats(rs)
        rets = [r["ret"] for r in rs if r.get("ret") is not None and r["ret"] == r["ret"] and abs(r["ret"]) != float("inf")]
        avg = f"{sum(rets) / len(rets):+.2f}" if rets else "-"
        L.append(f"  {name:<14}{st['n']:>7}{st['win_pct']:>8}{money(st['net']):>10}{avg:>11}{_median_hhmm(rs):>14}{_median_held(rs):>13}")

    def block(title: str, buckets) -> None:
        L.append("")
        L.append(f"  {title:<28}{'trades':>7}{'failed':>8}{'failed %':>10}{'net P&L':>10}")
        for name, lo, hi in buckets:
            b = [r for r in base if (lo is None or key(r) >= lo) and (hi is None or key(r) <= hi)]
            if not b:
                continue
            f = [r for r in b if is_failed_entry(r["reason"])]
            few = " (few)" if len(b) < min_n else ""
            L.append(f"  {name:<28}{len(b):>7}{len(f):>8}{round(100.0 * len(f) / len(b), 1):>10}{money(sum(r['pnl'] for r in b)):>10}{few}")

    key = lambda r: rank[id(r)]   # noqa: E731
    block("order of entry in its day", FP_ORDER_BUCKETS)
    key = _entry_min   # noqa: F811
    block("entry window (IST)", tuple((n, lo, None if hi is None else hi - 1) for n, lo, hi in FP_WINDOWS))
    L += ["", "  (read it over 3+ sessions: a failed % that stays high in one row is a lead for the exit / entry audit, not a rule. Whether the names recovered after the exit: exit_outcome_report, row failed_entry_exit.)"]
    return L


_OR_PATTERNS = {"real-trade": re.compile(r"REAL (\S+) ENTRY_GATE_OR"), "position-stocks": re.compile(r"entry: (\S+) ENTRY_GATE_OR")}


def or_symbols_from_logs(texts: Dict[str, str]) -> Dict[str, set]:
    """Round 714 (E736): {service: {symbols}} that logged an ENTRY_GATE_OR line (the round 709 OR group let them pass although a gate refused) in the given log text."""
    out: Dict[str, set] = {}
    for svc, pat in _OR_PATTERNS.items():
        out[svc] = set(pat.findall(texts.get(svc, "") or ""))
    return out


_DOCKER_TS = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d+)?Z")


def or_events_from_logs(texts: Dict[str, str]) -> Dict[str, Dict[str, List[datetime]]]:
    """Round 722 (E742): {service: {symbol: [UTC times]}} of the ENTRY_GATE_OR lines that carry a `docker compose logs --timestamps` stamp (UTC, 'Z'). A line without that stamp
    (saved before round 722) still counts as the NAME having passed (or_symbols_from_logs) but has no time here, and the application's own asctime is NOT used: its zone is the container's, not known."""
    out: Dict[str, Dict[str, List[datetime]]] = {}
    for svc, pat in _OR_PATTERNS.items():
        per: Dict[str, List[datetime]] = {}
        for line in (texts.get(svc, "") or "").splitlines():
            m = pat.search(line)
            t = _DOCKER_TS.search(line) if m else None
            if m and t:
                try:
                    per.setdefault(m.group(1), []).append(datetime.strptime(f"{t.group(1)} {t.group(2)}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc))
                except ValueError:
                    continue
        out[svc] = per
    return out


_OR_FILE = re.compile(r"^or_(real-trade|position-stocks)-service_(\d{4}-\d{2}-\d{2})\.txt$")


def saved_or_texts(gates_dir: str, since_day: str = "") -> Dict[str, str]:
    """Round 717 (E737): the ENTRY_GATE_OR lines gates_daily.sh saved to gates_out/or_<service>-service_<day>.txt (docker logs are lost whenever a container is recreated).
    Only files of `since_day` (YYYY-MM-DD) or later are read. {} entries for services with no file; never raises on a missing directory."""
    out: Dict[str, str] = {}
    try:
        names = sorted(os.listdir(gates_dir))
    except OSError:
        return out
    for n in names:
        m = _OR_FILE.match(n)
        if not m or (since_day and m.group(2) < since_day):
            continue
        try:
            with open(os.path.join(gates_dir, n), encoding="utf-8", errors="replace") as fh:
                out[m.group(1)] = out.get(m.group(1), "") + fh.read() + "\n"
        except OSError:
            continue
    return out


def merge_or_texts(*parts: Dict[str, str]) -> Dict[str, str]:
    """Round 717 (E737): join several {service: log text} maps (live docker logs + saved files)."""
    out: Dict[str, str] = {}
    for p in parts:
        for k, v in (p or {}).items():
            out[k] = out.get(k, "") + (v or "") + "\n"
    return out


def or_log_hours(or_hours: int, days: int, cutoff: datetime, real_now: datetime) -> int:
    """Round 727: hours of docker log to read for the OR split. `--or-hours` wins. Otherwise the log must reach back to the window's START: with --as-of (eod_review's catch-up
    run for a past day) the cutoff is days before the as-of time, not before the real now, so 24 x days from now (the old value) missed the oldest days' OR lines."""
    if or_hours:
        return int(or_hours)
    need = int((real_now - cutoff).total_seconds() // 3600) + 1
    return max(24 * max(1, days), need)


def read_or_logs(hours: int, cwd: Optional[str] = None, run=subprocess.run) -> Dict[str, str]:
    """docker compose logs of both services for the last `hours` hours. Raises on failure so the caller can say so in a NOTE; never guesses."""
    texts: Dict[str, str] = {}
    for svc, name in (("real-trade", "real-trade-service"), ("position-stocks", "position-stocks-service")):
        p = run(["docker", "compose", "logs", "--timestamps", "--since", f"{max(1, int(hours))}h", name], capture_output=True, text=True, timeout=90, cwd=cwd)
        if p.returncode != 0:
            raise RuntimeError(f"docker compose logs {name} failed: {(p.stderr or '').strip()[:120]}")
        texts[svc] = (p.stdout or "") + (p.stderr or "")
    return texts


def or_split_section(rows: List[Dict[str, Any]], or_syms: Dict[str, set], or_events: Optional[Dict[str, Dict[str, List[datetime]]]] = None, window_min: int = 20) -> List[str]:
    """Round 714 (E736): the closed trades split into 'passed the OR group at least once in the log window' and 'did not', per service, swing trades left out (they do not use the group).
    An OR line means the NAME passed the group at some point, not that this exact entry did: read it as a pointer, not as proof."""
    base = [r for r in rows if not is_swing_row(r)]
    if not base:
        return []
    n_timed = [0, 0]                                                           # rows judged by time / by name only

    def has(r):
        # round 722 (E742): with time-stamped OR lines a row counts as "OR line seen" only when a line of ITS name is in [entry - window, entry + 1 min]; a name whose lines
        # have no stamp (saved before round 722) is judged by name as before. Only a name WITH stamped lines is judged by time.
        ev = ((or_events or {}).get(r["service"], {}) or {}).get(r["symbol"])
        if ev:
            lo, hi = r["entry"] - timedelta(minutes=max(1, window_min)), r["entry"] + timedelta(minutes=1)
            return any(lo <= e <= hi for e in ev)
        return r["symbol"] in or_syms.get(r["service"], set())

    def _mode(r):
        return bool(((or_events or {}).get(r["service"], {}) or {}).get(r["symbol"]))
    for r in base:
        n_timed[0 if _mode(r) else 1] += 1
    L = ["", "=" * 100, "OR GROUP SPLIT (round 709 group: order_flow / structure / time_machine; swing trades left out)", "=" * 100]
    L.append(f"  {'service':<16}{'group':<22}{'trades':>7}{'win %':>8}{'net P&L':>10}")
    for svc in sorted({r["service"] for r in base}):
        for name, f in (("OR line seen", has), ("no OR line", lambda r: not has(r))):
            b = [r for r in base if r["service"] == svc and f(r)]
            if not b:
                continue
            st = stats(b)
            L.append(f"  {svc:<16}{name:<22}{st['n']:>7}{st['win_pct']:>8}{money(st['net']):>10}")
    a, b = [r for r in base if has(r)], [r for r in base if not has(r)]
    L.append(f"  {'ALL':<16}{'OR line seen':<22}{len(a):>7}{(stats(a)['win_pct'] if a else '-'):>8}{money(sum(r['pnl'] for r in a)):>10}")
    L.append(f"  {'ALL':<16}{'no OR line':<22}{len(b):>7}{(stats(b)['win_pct'] if b else '-'):>8}{money(sum(r['pnl'] for r in b)):>10}")
    fe = [r for r in base if is_failed_entry(r["reason"])]
    if fe:
        L.append("  failed-entry exits: " + ", ".join(f"{r['symbol']} {r['entry'].strftime('%H:%M')} {money(r['pnl'])} ({'OR line' if has(r) else 'no OR line'})" for r in sorted(fe, key=lambda r: r["entry"])))
    for svc in sorted({r["service"] for r in base}):
        if not or_syms.get(svc):
            L.append(f"  NOTE: no ENTRY_GATE_OR line at all in the {svc} log window, so its rows above say nothing (no saved gates_out/or_{svc}-service_<day>.txt either; the container was recreated, or the OR group never fired). Check: ls gates_out/or_* ; docker compose logs --since 72h {svc}-service | grep -c ENTRY_GATE_OR")
    if n_timed[0]:
        L.append(f"  OR line seen = a time-stamped OR line of that name in the {max(1, window_min)} min before the entry (judged by time: {n_timed[0]} trade(s); by name only, no stamp on its lines: {n_timed[1]})")
    if n_timed[1]:
        L.append("  (a trade judged by name only = the name passed the OR group at least once in the log window, not proof that this exact entry did; lines saved from round 722 on carry a time)")
    return L


def _conc(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Net, the single best trade, net without it and without the best three winners (one service's rows)."""
    if not rows:
        return None
    by_pnl = sorted(rows, key=lambda r: r["pnl"], reverse=True)
    net = sum(r["pnl"] for r in rows)
    best = by_pnl[0]
    top3 = [r for r in by_pnl[:3] if r["pnl"] > 0]
    return {"n": len(rows), "net": net, "best": best, "no_best": net - best["pnl"] if best["pnl"] > 0 else net, "top3": top3,
            "no_top3": net - sum(r["pnl"] for r in top3)}


def concentration_section(rows: List[Dict[str, Any]], min_n: int = 8) -> List[str]:
    """round 720 (E740): how much of each service's result is a few trades. 3-8 Dec: position-stocks +104 net, but 7 target hits made +170 and THERMAX alone +73;
    without them the service was negative. A result that needs its best trade is not a result yet."""
    out: List[str] = []
    for svc in sorted({r["service"] for r in rows}):
        c = _conc([r for r in rows if r["service"] == svc])
        if not c or c["n"] < 2:
            continue
        b = c["best"]
        more = f"   without the best {len(c['top3'])} winners: {money(c['no_top3']):>6}" if len(c["top3"]) >= 2 else ""
        out.append(f"  {svc:<16} {c['n']:>3} trades  net {money(c['net']):>6}   without the best ({b['symbol']} {money(b['pnl'])}): {money(c['no_best']):>6}{more}")
    return (["CONCENTRATION (intraday trades; is the result more than a few trades?)"] + out) if out else []


def concentration_flags(rows: List[Dict[str, Any]], min_n: int = 8) -> List[str]:
    out = []
    for svc in sorted({r["service"] for r in rows}):
        c = _conc([r for r in rows if r["service"] == svc])
        if c and c["n"] >= min_n and c["net"] > 0 and c["no_best"] <= 0:
            out.append(f"{svc} is positive ({money(c['net'])} over {c['n']} trades) only because of one trade, {c['best']['symbol']} {money(c['best']['pnl'])}: without it {money(c['no_best'])}")
        elif c and c["n"] >= min_n and c["net"] > 0 and c["no_top3"] <= 0 and len(c["top3"]) >= 2:
            out.append(f"{svc} is positive ({money(c['net'])} over {c['n']} trades) only because of its best {len(c['top3'])} winners: without them {money(c['no_top3'])}")
    return out


def build_report(rows: List[Dict[str, Any]], days: int, min_n: int = 8, header: Optional[List[str]] = None, or_syms: Optional[Dict[str, set]] = None,
                 or_events: Optional[Dict[str, Dict[str, List[datetime]]]] = None, or_window: int = 20) -> str:
    rows = sorted(rows, key=lambda r: (r["exit"], r["entry"]))
    L: List[str] = ["DAILY TRADE REPORT - entry / exit time and profit / loss (IST)", f"generated {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')}   window: last {days} day(s)"]
    L += header or []
    tot = stats(rows)
    L += [f"TOTAL: {tot['n']} trades, {tot['wins']} wins / {tot['losses']} losses, win {tot['win_pct']}%, net {money(tot['net'])}, avg {money(tot['avg'])}", ""]
    by_svc = group(rows, lambda r: r["service"])
    for svc, s in sorted(by_svc.items()):
        L.append(f"  {svc:<16} {s['n']:>4} trades  win {s['win_pct']}%  net {money(s['net'])}")
    imp = [r for r in rows if r.get("origin") == "imported"]
    if imp:
        # round 150: --origin all mixes the bot's own entries with broker-imported holdings (their entry time is the import time, their P&L is not a bot decision);
        # service_advice judges system entries only, so the two reports disagree by exactly these rows. Say so, and give the number without them.
        sysr = [r for r in rows if r.get("origin") != "imported"]
        L.append(f"  of the above, {len(imp)} broker-imported trade(s) (net {money(sum(r['pnl'] for r in imp))}); without them: {len(sysr)} trades, net {money(sum(r['pnl'] for r in sysr))}  (service_advice counts system entries only)")
    sw = [r for r in rows if is_swing_row(r)]
    if sw:
        non = [r for r in rows if not is_swing_row(r)]
        L.append(f"  of the above, {len(sw)} swing / overnight trade(s) (net {money(sum(r['pnl'] for r in sw))}); without them: {len(non)} trades, net {money(sum(r['pnl'] for r in non))}")
    L.append("")
    days_sorted = sorted({r["day"] for r in rows}, reverse=True)
    L.append("=" * 100)
    L.append("PER DAY (newest first)")
    L.append("=" * 100)
    for d in days_sorted:
        dr = [r for r in rows if r["day"] == d]
        s = stats(dr)
        L += ["", f"{d}   {s['n']} trades   {s['wins']}W / {s['losses']}L   net {money(s['net'])}"]
        L.append(f"  {'service':<16}{'symbol':<14}{'entry':>6}{'exit':>7}{'held':>7}{'P&L':>10}{'ret %':>8}  reason")
        for r in dr:
            e_day = "" if r["entry"].date() == r["exit"].date() else f" ({r['entry'].strftime('%d %b')})"
            # a gross price move next to a NET P&L can have the opposite sign (no entry fill = no size = no net basis): say so; flag broker-imported rows
            tag = (" [ret = gross price move, not net]" if r.get("ret_basis") == "gross_price" else "") + (" [imported]" if r.get("origin") == "imported" else "") + (" [SWING]" if is_swing_row(r) else "")
            L.append(f"  {r['service']:<16}{r['symbol']:<14}{r['entry'].strftime('%H:%M'):>6}{r['exit'].strftime('%H:%M'):>7}{fmt_hold(r['held_min']):>7}"
                     f"{money(r['pnl']):>10}{pct(r['ret']):>8}  {r['reason']}{e_day}{tag}")
    L += ["", "=" * 100, "OVER THE WHOLE WINDOW", "=" * 100, ""]
    # round 720 (E740): one carried swing position (INDORAMA, -166 on 3 Dec) sat alone in the 11:00 exit hour (-219) and in the "overnight+" hold row and turned the stop-exit flag
    # into a verdict on intraday trading. The tables, best / worst and flags below are about INTRADAY trades; the swing trades are listed above and counted in the totals.
    sw_rows = [r for r in rows if is_swing_row(r)]
    intra = [r for r in rows if not is_swing_row(r)]
    if sw_rows and intra:
        L += [f"(the tables, best / worst, concentration and flags below leave out {len(sw_rows)} swing / overnight trade(s), net {money(sum(r['pnl'] for r in sw_rows))}: "
              f"{', '.join(r['symbol'] for r in sw_rows[:5])}{' ...' if len(sw_rows) > 5 else ''})", ""]
        rows = intra
        tot = stats(rows)
    g = group(rows, lambda r: r["entry"].hour)
    L += _table("By ENTRY hour (IST)", {f"{h:02d}:00": v for h, v in g.items()}, [f"{h:02d}:00" for h in sorted(g)], min_n, "hour")
    g = group(rows, lambda r: r["exit"].hour)
    L += _table("By EXIT hour (IST)", {f"{h:02d}:00": v for h, v in g.items()}, [f"{h:02d}:00" for h in sorted(g)], min_n, "hour")
    g = group(rows, lambda r: hold_bucket(r["held_min"]))
    L += _table("By HOLD length", g, [b[0] for b in HOLD_BUCKETS if b[0] in g], min_n, "held")
    g = group(rows, lambda r: r["reason"])
    L += _table("By EXIT reason", g, sorted(g, key=lambda k: g[k]["net"]), min_n, "reason")
    if rows:
        best, worst = max(rows, key=lambda r: r["pnl"]), min(rows, key=lambda r: r["pnl"])
        L += [f"Best : {best['symbol']} {best['entry'].strftime('%d %b %H:%M')} -> {best['exit'].strftime('%H:%M')}  {money(best['pnl'])}  ({best['reason']})",
              f"Worst: {worst['symbol']} {worst['entry'].strftime('%d %b %H:%M')} -> {worst['exit'].strftime('%H:%M')}  {money(worst['pnl'])}  ({worst['reason']})",
              f"Net without the best trade: {money(tot['net'] - best['pnl'])}", ""]
    _cs = concentration_section(rows, min_n)
    L += _cs + ([""] if _cs else [])
    _fe = failed_entry_section(rows)
    L += _fe + ([""] if _fe else [])
    if or_syms is not None:
        _os = or_split_section(rows, or_syms, or_events, or_window)
        L += _os + ([""] if _os else [])
    _ts = trigger_split_section(rows)
    L += _ts + ([""] if _ts else [])
    _fp = failed_fingerprint_section(rows, min_n)
    L += _fp + ([""] if _fp else [])
    _ff = failed_entry_features_section(rows, min_n)
    L += _ff + ([""] if _ff else [])
    _sh = shadow_section(rows, min_n)
    L += _sh
    # plain-words flags, only where there are enough trades
    flags: List[str] = []
    he = group(rows, lambda r: r["entry"].hour)
    for h, s in sorted(he.items()):
        if s["n"] >= min_n and s["net"] < 0 and (s["avg_ret"] or 0) < 0:
            flags.append(f"entries in the {h:02d}:00 hour lost {money(s['net'])} over {s['n']} trades (win {s['win_pct']}%): look at that hour before changing anything else")
    stop_rows = [r for r in rows if is_stop_reason(r["reason"])]            # round 570: all stop spellings together, not one reason name at a time
    ss = stats(stop_rows)
    if ss["n"] >= min_n and ss["net"] < 0:
        flags.append(f"stop exits cost {money(ss['net'])} over {ss['n']} trades")
    flags += concentration_flags(rows, min_n)
    L += ["FLAGS (only buckets with >= %d trades):" % min_n] + (["  - " + f for f in flags] if flags else ["  none"]) + [""]
    L.append("This is a description of what already happened, not a forecast. Small samples move a lot: read '(few)' rows as noise.")
    return "\n".join(L) + "\n"


def to_csv(rows: List[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["day", "service", "symbol", "entry_ist", "exit_ist", "held_min", "pnl", "return_pct", "exit_reason", "quantity", "origin"])
    for r in sorted(rows, key=lambda r: (r["exit"], r["entry"])):
        w.writerow([r["day"], r["service"], r["symbol"], r["entry"].strftime("%Y-%m-%d %H:%M"), r["exit"].strftime("%Y-%m-%d %H:%M"), round(r["held_min"], 1), r["pnl"],
                    "" if r["ret"] is None else round(r["ret"], 3), r["reason"], r["qty"] if r["qty"] is not None else "", r["origin"]])
    return buf.getvalue()


# ---------------------------------------------------------------- io
def _login(rt_url: str) -> str:
    """round 679: the same /auth/login call scripts/check_1530.sh makes. 23 Nov: 'admin token:' was typed as the PASSWORD and the server answered 401; this asks for
    username + password and fetches the token itself. Returns "" (the report then skips real-trade with its note) when the login fails."""
    import getpass
    try:
        user = input("admin username [admin]: ").strip() or "admin"
        pw = getpass.getpass("admin password: ")
        req = urllib.request.Request(rt_url.rstrip("/") + "/auth/login", data=json.dumps({"username": user, "password": pw}).encode(),
                                     headers={"Content-Type": "application/json"})
        return str(json.load(urllib.request.urlopen(req, timeout=30)).get("token", "") or "")
    except Exception as e:  # noqa: BLE001
        print(f"login failed ({type(e).__name__}): real-trade will be skipped", file=sys.stderr)
        return ""


def _get(url: str, token: str = "", timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"} if token else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - operator-supplied base URL
        return json.loads(r.read().decode("utf-8", "replace"))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--rt-url", default=os.environ.get("REAL_TRADE_URL", "http://127.0.0.1:8005"))
    ap.add_argument("--ps-url", default=os.environ.get("POSITION_STOCKS_URL", "http://127.0.0.1:8006"))
    ap.add_argument("--token", default=os.environ.get("TOKEN", ""))
    ap.add_argument("--login", action="store_true", help="round 679: ask for the admin username and password (hidden), log in to real-trade-service and use the token it returns; nothing is printed or stored")
    ap.add_argument("--rt-file", action="append", default=[])
    ap.add_argument("--ps-file", action="append", default=[])
    ap.add_argument("--origin", default="all", choices=["all", "system", "imported"])
    ap.add_argument("--min-n", type=int, default=8)
    ap.add_argument("--out", default="")
    ap.add_argument("--csv", default="")
    ap.add_argument("--or-split", action="store_true", help="round 714: split the closed trades by whether their name logged an ENTRY_GATE_OR line (reads `docker compose logs` of both services; run from the repo root on the VM)")
    ap.add_argument("--or-window-min", type=int, default=20, help="round 722: an OR line counts for a trade when it is within this many minutes before the entry (time-stamped lines only)")
    ap.add_argument("--or-hours", type=int, default=0, help="log window for --or-split in hours (default 24 x --days)")
    ap.add_argument("--or-dir", default="", help="round 717: folder with the OR lines gates_daily.sh saved (default: gates_out next to the scripts folder)")
    ap.add_argument("--no-rt", action="store_true")
    ap.add_argument("--no-ps", action="store_true")
    ap.add_argument("--as-of", default="", help="treat this ISO time as 'now' (tests / re-running an old export)")
    a = ap.parse_args(argv)
    if a.login and not a.token and not a.rt_file and not a.no_rt:
        a.token = _login(a.rt_url)
    rows: List[Dict[str, Any]] = []
    notes: List[str] = []
    drops: Dict[str, Any] = {}
    if a.rt_file:
        for f in a.rt_file:
            rows += rows_from_rt(json.load(open(f, encoding="utf-8")), a.origin, drops)
    elif not a.no_rt:
        try:
            if not a.token:
                notes.append("real-trade: no admin token given (TOKEN / --token), skipped")
            else:
                rows += rows_from_rt(_get(f"{a.rt_url.rstrip('/')}/positions/REAL/records?days={max(1, min(a.days, 60))}&limit=1000&include_imported=true", a.token), a.origin, drops)
        except Exception as e:  # noqa: BLE001
            notes.append(f"real-trade: could not read ({type(e).__name__}: {e})")
    if a.ps_file:
        for f in a.ps_file:
            rows += rows_from_ps(json.load(open(f, encoding="utf-8")))
    elif not a.no_ps:
        try:
            rows += rows_from_ps(_get(f"{a.ps_url.rstrip('/')}/trades/history?limit=1000"))
        except Exception as e:  # noqa: BLE001
            notes.append(f"position-stocks: could not read ({type(e).__name__}: {e})")
    _dn = drops_note(drops)
    if _dn:
        notes.append(_dn)
    rows = dedupe(rows)
    now = (parse_ts(a.as_of) or datetime.now(IST)).astimezone(IST)
    cutoff = now - timedelta(days=max(1, a.days))
    rows = [r for r in rows if r["exit"] >= cutoff and (not a.as_of or r["exit"] <= now)]   # round 724: with --as-of nothing after it is "known" yet
    header = [f"NOTE: {n}" for n in notes]
    if not rows:
        text = "DAILY TRADE REPORT\nNo closed trades found in the window.\n" + "\n".join(header) + "\n"
        print(text)
        if a.out:
            open(a.out, "w", encoding="utf-8").write(text)
        return 1
    or_syms = None
    or_events = None
    if a.or_split:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        live: Dict[str, str] = {}
        try:
            live = read_or_logs(or_log_hours(a.or_hours, a.days, cutoff, datetime.now(IST)), cwd=root)
        except Exception as e:  # noqa: BLE001 - saved files can still answer
            header = header + [f"NOTE: docker logs not read for the OR split ({type(e).__name__}: {e}); using the saved files only"]
        since = (now - timedelta(days=max(1, a.days))).date().isoformat()
        saved = saved_or_texts(a.or_dir or os.path.join(root, "gates_out"), since)
        if saved:
            header = header + [f"NOTE: OR split also uses saved OR lines of: {', '.join(sorted(saved))}"]
        _all = merge_or_texts(live, saved)
        or_syms = or_symbols_from_logs(_all)
        or_events = or_events_from_logs(_all)
    text = build_report(rows, a.days, a.min_n, header, or_syms, or_events, a.or_window_min)
    print(text)
    if a.out:
        open(a.out, "w", encoding="utf-8").write(text)
    if a.csv:
        open(a.csv, "w", encoding="utf-8").write(to_csv(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
