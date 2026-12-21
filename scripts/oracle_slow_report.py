#!/usr/bin/env python3
"""oracle_slow_report.py - round 736: READ-ONLY summary of the "oracle slow" warning lines (oracle_compat._record) and DPY-4024 timeouts in saved or live container logs.

  python3 scripts/oracle_slow_report.py                                  # every ~/stockky-logs/*.log
  python3 scripts/oracle_slow_report.py FILE [FILE ...]                  # chosen files
  docker compose logs --timestamps --no-color real-trade-service position-stocks-service market-data-service | python3 scripts/oracle_slow_report.py -
  python3 scripts/oracle_slow_report.py --days 5                         # only the last N IST days that appear in the input

Why: the 21 Dec review showed 'oracle slow' warnings in the open window growing (17 Dec 10 / 0, 18 Dec 61 / 22, 21 Dec 121 / 54 for real-trade / position-stocks) with a
11.7 s INSERT INTO trade_swing_ledger, but a bare grep cannot say WHICH statement, WHICH hour, WHICH service. This prints that, per IST day.

HONEST LIMITS (printed again at the end of the report):
 - oracle_compat logs at most ONE slow line per kind (exec / connect) per 5 s per process, so a line count is a floor, not the number of slow calls. The true counters are in
   /ops/db-latency (exec_slow_n, connect_slow_n); check_1530.sh prints that summary.
 - the statement text in the log is cut at 100 characters.
 - the time of a line is the docker --timestamps stamp (UTC, converted to IST) when the line has one, else the application's own 'YYYY-MM-DD HH:MM:SS' read as UTC;
   a line with neither is counted in the totals but not in a day / hour table.
Nothing is written, no container is touched, no trading rule is read or changed.
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

IST_OFFSET = timedelta(hours=5, minutes=30)
OPEN_WINDOW = (9 * 60, 11 * 60)          # 09:00-11:00 IST, the window the daily review counts
LINE = re.compile(r"oracle slow (exec|connect) (\d+(?:\.\d+)?) ms \(engine=([^)]*)\):\s*(.*)$")
SERVICE = re.compile(r"^([A-Za-z0-9_.-]+?)\s+\|\s")
DOCKER_TS = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(?:\.\d+)?Z")
APP_TS = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")
DML = re.compile(r"\b(INSERT\s+INTO|UPDATE|MERGE\s+INTO|DELETE\s+FROM)\s+\"?([A-Za-z_][\w$#]*)", re.I)
FROM = re.compile(r"\bFROM\s+\"?([A-Za-z_][\w$#]*)", re.I)
SEL_COL = re.compile(r"^SELECT\s+\"?([A-Za-z_][\w$#]*)\.", re.I)
DDL = re.compile(r"^(CREATE(?:\s+OR\s+REPLACE)?\s+\w+|ALTER\s+\w+|DROP\s+\w+)\s+(?:\w+\s+)?\"?([A-Za-z_][\w$#]*)", re.I)


def fingerprint(kind: str, what: str) -> str:
    """One short label per statement: 'INSERT trade_audit_log', 'SELECT trade_decisions', 'connect' ... (table level, so values and column lists do not split a group)."""
    w = " ".join((what or "").split())
    if kind == "connect":
        return "connect: " + (w[:40] or "new physical connection")
    m = DML.search(w)
    if m:
        verb = m.group(1).split()[0].upper()
        return f"{verb} {m.group(2).lower()}"
    if w.upper().startswith("SELECT"):
        t = FROM.search(w)
        if t:
            return "SELECT " + t.group(1).lower()
        c = SEL_COL.match(w)       # the text is cut at 100 chars: a SQLAlchemy column list may hide FROM, its first column still names the table
        return "SELECT " + (c.group(1).lower() if c else "?")
    d = DDL.match(w)
    if d:
        return (d.group(1).split()[0].upper() + " " + d.group(2).lower())
    return (w[:40] or "?")


def parse_time(line: str) -> Optional[datetime]:
    """IST datetime of a log line (docker UTC stamp first, else the application stamp read as UTC); None when the line has neither."""
    for pat in (DOCKER_TS, APP_TS):
        m = pat.search(line)
        if m:
            try:
                return datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S") + IST_OFFSET
            except ValueError:
                return None
    return None


def parse_lines(lines: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
    """{'slow': [event...], 'timeout': [event...]}; an event = {t (IST datetime or None), service, kind, ms, engine, what, fp}. A DPY-4024 line is a timeout event."""
    out: Dict[str, List[Dict[str, Any]]] = {"slow": [], "timeout": []}
    for raw in lines:
        if "oracle slow" not in raw and "DPY-4024" not in raw:
            continue
        sm = SERVICE.match(raw)
        svc = sm.group(1) if sm else "?"   # a plain dump has no compose prefix: the service is unknown, not guessed
        t = parse_time(raw)
        m = LINE.search(raw)
        if m:
            kind, ms, eng, what = m.group(1), float(m.group(2)), m.group(3), m.group(4).strip()
            out["slow"].append({"t": t, "service": svc, "kind": kind, "ms": ms, "engine": eng, "what": what, "fp": fingerprint(kind, what)})
        elif "DPY-4024" in raw:
            out["timeout"].append({"t": t, "service": svc})
    return out


def _pct(vals: List[float], q: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))] if s else 0.0


def _in_open(t: Optional[datetime]) -> bool:
    return t is not None and OPEN_WINDOW[0] <= t.hour * 60 + t.minute < OPEN_WINDOW[1]


def _short_svc(s: str) -> str:
    s = re.sub(r"-\d+$", "", s)
    return s.replace("-service", "")


def build_report(ev: Dict[str, List[Dict[str, Any]]], days: Optional[int] = None, top: int = 12) -> str:
    slow, tmo = list(ev["slow"]), list(ev["timeout"])
    if days:
        all_days = sorted({e["t"].date() for e in slow + tmo if e["t"]})
        keep = set(all_days[-days:])
        slow = [e for e in slow if e["t"] is None or e["t"].date() in keep]
        tmo = [e for e in tmo if e["t"] is None or e["t"].date() in keep]
    L = ["ORACLE SLOW REPORT (read-only; times in IST)", f"{len(slow)} 'oracle slow' line(s), {len(tmo)} DPY-4024 line(s)"]
    if not slow and not tmo:
        L += ["nothing to report: no 'oracle slow' or DPY-4024 line in the input (0 here proves nothing for a day the log does not cover)", ""]
        return "\n".join(L + _limits())
    untimed = sum(1 for e in slow + tmo if e["t"] is None)
    if untimed:
        L.append(f"({untimed} line(s) carry no time: in the totals, not in the day / hour tables)")

    L += ["", "PER IST DAY (lines; open = inside 09:00-11:00; timeouts = DPY-4024)", f"{'day':<12}{'lines':>7}{'open':>7}{'exec':>7}{'connect':>9}{'slowest ms':>12}{'timeouts':>10}"]
    days_all = sorted({e["t"].date() for e in slow + tmo if e["t"]})
    for d in days_all:
        s = [e for e in slow if e["t"] and e["t"].date() == d]
        L.append(f"{d.isoformat():<12}{len(s):>7}{sum(1 for e in s if _in_open(e['t'])):>7}{sum(1 for e in s if e['kind'] == 'exec'):>7}{sum(1 for e in s if e['kind'] == 'connect'):>9}"
                 f"{max((e['ms'] for e in s), default=0):>12.0f}{sum(1 for e in tmo if e['t'] and e['t'].date() == d):>10}")

    by_svc: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for e in slow:
        by_svc[_short_svc(e["service"])].append(e)
    if by_svc:
        L += ["", "PER SERVICE", f"{'service':<22}{'lines':>7}{'open':>7}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}{'timeouts':>10}"]
        for svc, es in sorted(by_svc.items(), key=lambda kv: -len(kv[1])):
            ms = [e["ms"] for e in es]
            L.append(f"{svc[:21]:<22}{len(es):>7}{sum(1 for e in es if _in_open(e['t'])):>7}{_pct(ms, 0.5):>9.0f}{_pct(ms, 0.95):>9.0f}{max(ms):>9.0f}{sum(1 for t in tmo if _short_svc(t['service']) == svc):>10}")

    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for e in slow:
        groups[e["fp"]].append(e)
    tot_ms = sum(e["ms"] for e in slow) or 1.0
    L += ["", f"BY STATEMENT (top {top} by total slow time; table level)", f"{'statement':<36}{'lines':>6}{'p50 ms':>8}{'p95 ms':>8}{'max ms':>8}{'share %':>9}{'days':>6}{'open %':>8}"]
    ranked = sorted(groups.items(), key=lambda kv: -sum(e["ms"] for e in kv[1]))
    for fp, es in ranked[:top]:
        ms = [e["ms"] for e in es]
        nd = len({e["t"].date() for e in es if e["t"]})
        op = round(100.0 * sum(1 for e in es if _in_open(e["t"])) / len(es))
        L.append(f"{fp[:35]:<36}{len(es):>6}{_pct(ms, 0.5):>8.0f}{_pct(ms, 0.95):>8.0f}{max(ms):>8.0f}{round(100.0 * sum(ms) / tot_ms, 1):>9}{nd:>6}{op:>8}")

    hours: Counter = Counter(e["t"].hour for e in slow if e["t"])
    if hours:
        L += ["", "BY IST HOUR (lines)"]
        for h in sorted(hours):
            L.append(f"  {h:02d}:00  {hours[h]:>5}  " + "#" * min(60, hours[h]))

    L += ["", "10 SLOWEST CALLS"]
    for e in sorted(slow, key=lambda e: -e["ms"])[:10]:
        when = e["t"].strftime("%d %b %H:%M:%S") if e["t"] else "no time"
        L.append(f"  {e['ms']:>8.0f} ms  {when:<17}{_short_svc(e['service'])[:18]:<19}{e['kind']:<8}{e['what'][:60]}")

    L += ["", "READ"]
    L += _read(slow, tmo, ranked, tot_ms)
    return "\n".join(L + _limits())


def _read(slow, tmo, ranked, tot_ms) -> List[str]:
    out: List[str] = []
    if not slow:
        return ["  no slow line: only the timeouts above are known."]
    conn = sum(e["ms"] for e in slow if e["kind"] == "connect")
    if conn / tot_ms >= 0.4:
        out.append(f"  connect time is {round(100 * conn / tot_ms)}% of the slow time: the cost is getting a connection (pool / network / DB listener), not one query.")
    if ranked:
        fp, es = ranked[0]
        share = 100.0 * sum(e["ms"] for e in es) / tot_ms
        if share >= 50 and not fp.startswith("connect"):
            out.append(f"  one statement group, '{fp}', is {round(share)}% of the slow time: look at that table first (index, row count, retention, lock on it).")
        elif share < 50:
            out.append(f"  the slow time is spread (top group '{fp}' only {round(share)}%): a general DB or network slowdown fits better than one bad query.")
    op = sum(1 for e in slow if _in_open(e["t"])) / len(slow)
    if op >= 0.6:
        out.append(f"  {round(100 * op)}% of the lines are inside 09:00-11:00 IST: the load of the entry rush (many writers at once) is the likely trigger.")
    days = sorted({e["t"].date() for e in slow if e["t"]})
    if len(days) >= 3:
        per = [sum(1 for e in slow if e["t"] and e["t"].date() == d) for d in days]
        out.append("  lines per day over the input: " + ", ".join(f"{d.strftime('%d %b')} {n}" for d, n in zip(days, per)) + " (a line count is a floor, see the limits).")
    if len(tmo) > 2 * max(1, len(days)):
        out.append(f"  {len(tmo)} DPY-4024 timeouts over {max(1, len(days))} day(s): above the target of 2 per market day.")
    return out or ["  nothing stands out in this input."]


def _limits() -> List[str]:
    return ["", "LIMITS: one warning per kind per 5 s per process (a count is a floor; the true counters are /ops/db-latency exec_slow_n / connect_slow_n), statement text cut at 100 chars,",
            "a line without a docker timestamp is read as UTC. This report describes; it changes no setting. Raising a DB limit, adding an index or moving a retention is a separate, tested change.", ""]


def read_inputs(paths: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    ev: Dict[str, List[Dict[str, Any]]] = {"slow": [], "timeout": []}
    for p in paths:
        try:
            fh = sys.stdin if p == "-" else open(p, "r", errors="replace")
        except OSError as e:
            print(f"cannot read {p}: {e}", file=sys.stderr)
            continue
        try:
            part = parse_lines(fh)
        finally:
            if fh is not sys.stdin:
                fh.close()
        ev["slow"] += part["slow"]
        ev["timeout"] += part["timeout"]
    return ev


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="read-only summary of 'oracle slow' / DPY-4024 lines")
    ap.add_argument("files", nargs="*", help="log files, or - for stdin (default: ~/stockky-logs/*.log)")
    ap.add_argument("--days", type=int, default=None, help="only the last N IST days found in the input")
    ap.add_argument("--top", type=int, default=12)
    a = ap.parse_args(argv)
    paths = a.files or sorted(glob.glob(os.path.expanduser("~/stockky-logs/*.log")))
    if not paths:
        print("no input: pass log files, '-' for stdin, or put the dumps in ~/stockky-logs/*.log", file=sys.stderr)
        return 2
    print(build_report(read_inputs(paths), days=a.days, top=a.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
