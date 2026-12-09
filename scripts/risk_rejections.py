"""Round 714 (E736): the risk engine's own rejections for one trading day, read in ONE command (read-only).

Why: on 1 Dec 2026 the biggest reason a long was not entered (max_entries_per_day, 6 already opened; cash about 25 more) was a WAIT row with NO gate tag, so
scripts/gates_daily.sh (which reads WAIT rows by gate_tag) never showed it. The reason lives in trade_risk_events (check_name, verdict, detail).

Run inside the real-trade container (gates_daily.sh does this for you):
  docker compose exec -T real-trade-service python - --day 2026-12-02 < scripts/risk_rejections.py
Prints, for the IST day: rejections by check (count, distinct symbols, first / last time) and the time the entry cap first said no. Writes nothing.
"""
import argparse
import re
from datetime import datetime, timedelta

IST = timedelta(hours=5, minutes=30)


def window_utc(day):
    d = datetime.strptime(day, "%Y-%m-%d")
    return d + timedelta(hours=3, minutes=45), d + timedelta(hours=10)


def summarise(rows):
    """rows: [(symbol, check_name, verdict, detail, occurred_utc)] -> (printable lines, number of rejected rows). Pure, so it can be tested."""
    rej = [r for r in rows if str(r[2] or "").lower() == "rejected"]
    out = [f"{'check':<30}{'rejected':>9}{'symbols':>9}{'first':>7}{'last':>7}"]
    by = {}
    for sym, chk, _v, _d, ts in rej:
        by.setdefault(chk or "-", []).append((sym, ts))
    for chk, items in sorted(by.items(), key=lambda kv: -len(kv[1])):
        times = sorted(t for _, t in items if t)
        first = (times[0] + IST).strftime("%H:%M") if times else "?"
        last = (times[-1] + IST).strftime("%H:%M") if times else "?"
        out.append(f"{chk:<30}{len(items):>9}{len({s for s, _ in items}):>9}{first:>7}{last:>7}")
    cap = [t for _s, chk, _v, _d, t in rej if chk == "max_entries_per_day" and t]
    if cap:
        out.append("")
        out.append(f"entry cap (max_entries_per_day) first said no at {(min(cap) + IST).strftime('%H:%M')} IST: no new entry after that time, whatever the gates said")
    return out, len(rej)


def cap_names(rows, check="max_entries_per_day", top=40):
    """Round 732: the names the risk engine turned down for `check` (default the entry cap) with the time of their FIRST rejection and how many times, earliest first, at most `top`.
    A name with any row that was NOT rejected that day was let through at some point (it was entered), so it is not a name the cap kept out and is left out. Pure.
    Returns [(symbol, 'HH:MM' IST, count)]."""
    ok = {str(r[0]) for r in rows if str(r[2] or "").lower() != "rejected"}
    by = {}
    for sym, chk, v, _d, ts in rows:
        if str(v or "").lower() == "rejected" and chk == check and ts and sym and str(sym) not in ok and re.match(r"^[A-Z0-9&\-]+$", str(sym)):
            by.setdefault(str(sym), []).append(ts)
    out = [(sym, (min(ts) + IST).strftime("%H:%M"), len(ts)) for sym, ts in by.items()]
    out.sort(key=lambda x: (x[1], x[0]))
    return out[:max(1, top)]


def cap_block(day, names, check="max_entries_per_day"):
    """The lines gates_daily.sh saves for the P2 rule check: same shape as a gate's BLOCKED NAMES table plus the ready --syms line (gate name cap_<check>)."""
    if not names:
        return [f"no names turned down by {check} on {day}"]
    L = [f"BLOCKED NAMES  day {day}  turned down by {check}  ({len(names)} symbols, first rejection per name, earliest first)", "", f"{'symbol':<12}{'waits':>5} {'1st block':>9}  {'source_tab':<22}  label"]
    for sym, hhmm, n in names:
        L.append(f"{sym:<12}{n:>5} {hhmm:>9}  {'risk_engine':<22}  {check}")
    L += ["", "symbols by source_tab: risk_engine %d" % len(names), "", "Dhan outcome (run in market-data container, <= 25 names per call):", '--syms "%s"' % " ".join(f"{s}:{h}" for s, h, _ in names)]
    return L


def fetch(day, mode):
    import db  # the service's own module; only present inside the container
    from sqlalchemy import MetaData, Table, select
    s = db.get_session_factory()()
    t = Table("trade_risk_events", MetaData(), autoload_with=s.get_bind())
    lo, hi = window_utc(day)
    q = select(t.c["symbol"], t.c["check_name"], t.c["verdict"], t.c["detail"], t.c["occurred_at"]).where(t.c["mode"] == mode, t.c["occurred_at"] >= lo, t.c["occurred_at"] < hi)
    return [tuple(r) for r in s.execute(q)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", required=True)
    ap.add_argument("--mode", default="REAL")
    ap.add_argument("--names-for", default="", help="round 732: print the names turned down by this check (e.g. max_entries_per_day) as a BLOCKED NAMES table + --syms line, instead of the summary")
    ap.add_argument("--top", type=int, default=40, help="with --names-for: at most this many names (earliest first)")
    a = ap.parse_args()
    rows = fetch(a.day, a.mode)
    if a.names_for:
        print("\n".join(cap_block(a.day, cap_names(rows, a.names_for, a.top), a.names_for)))
        return
    lines, n = summarise(rows)
    print(f"RISK-ENGINE REJECTIONS  day {a.day}  mode {a.mode}  ({n} rejected of {len(rows)} checks)\n")
    if not n:
        print("no rejected risk checks for that day")
        return
    print("\n".join(lines))


if __name__ == "__main__":
    main()
