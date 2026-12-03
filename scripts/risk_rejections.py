"""Round 714 (E736): the risk engine's own rejections for one trading day, read in ONE command (read-only).

Why: on 1 Dec 2026 the biggest reason a long was not entered (max_entries_per_day, 6 already opened; cash about 25 more) was a WAIT row with NO gate tag, so
scripts/gates_daily.sh (which reads WAIT rows by gate_tag) never showed it. The reason lives in trade_risk_events (check_name, verdict, detail).

Run inside the real-trade container (gates_daily.sh does this for you):
  docker compose exec -T real-trade-service python - --day 2026-12-02 < scripts/risk_rejections.py
Prints, for the IST day: rejections by check (count, distinct symbols, first / last time) and the time the entry cap first said no. Writes nothing.
"""
import argparse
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
    a = ap.parse_args()
    rows = fetch(a.day, a.mode)
    lines, n = summarise(rows)
    print(f"RISK-ENGINE REJECTIONS  day {a.day}  mode {a.mode}  ({n} rejected of {len(rows)} checks)\n")
    if not n:
        print("no rejected risk checks for that day")
        return
    print("\n".join(lines))


if __name__ == "__main__":
    main()
