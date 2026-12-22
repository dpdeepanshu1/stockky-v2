#!/usr/bin/env python3
"""db_probe.py - round 740: READ-ONLY timing probe of the Oracle connection, run INSIDE a service container (the service's own db.py engine, wallet and settings):

  docker compose exec -T real-trade-service python3 - < scripts/db_probe.py
  bash scripts/db_probe.sh                       # real-trade-service and position-stocks-service, appended to gates_out/db_probe_<DAY>.txt

Why: the 22 Dec read showed 'oracle slow' time spread over the whole database (no single bad query), `new physical connection` up to 48.7 s, and slow connects at 00:00-02:00 IST on
weekend nights with no trading load. A query fix cannot cure that; the open question is VM-to-database network / listener against database load. Run this once in the open window
(09:30-10:30 IST) and once at night: the same numbers at both times point at the network or the database service level, numbers that only rise in the open window point at load.

What it does (all inside THIS process only, the running service is not touched; its own pool lives in another process):
  1. NEW CONNECT x N  : dispose this process's pool, open a fresh physical connection, `select 1 from dual`, close. Times the connect and the first statement separately.
  2. WARM select 1 x M : the same connection, repeated `select 1 from dual` (round trip only).
  3. READ trade_decisions : one cheap `select 1 from trade_decisions fetch first 1 rows only` x M (the statement that was 30 % of the slow time), skipped on any error.
Env: PROBE_N (fresh connects, default 8, max 30), PROBE_M (warm round trips, default 20, max 100), PROBE_GAP_S (pause between fresh connects, default 1, max 10).
No write, no DDL, no order. At most N+1 short connections are opened."""
from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

N_MAX, M_MAX, GAP_MAX = 30, 100, 10.0


def _env_num(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def pct(vals: List[float], q: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(q * (len(s) - 1))))] if s else 0.0


def summarize(label: str, vals: List[float], errors: int = 0) -> Dict[str, object]:
    return {"label": label, "n": len(vals), "errors": errors, "p50": pct(vals, 0.5), "p95": pct(vals, 0.95), "max": max(vals) if vals else 0.0}


def run_probe(connect: Callable[[], object], dispose: Callable[[], None], ping: Callable[[object], None], read: Optional[Callable[[object], None]] = None,
              n: int = 8, m: int = 20, gap_s: float = 1.0, clock: Callable[[], float] = time.perf_counter, sleep: Callable[[float], None] = time.sleep) -> List[Dict[str, object]]:
    """Pure core (testable with fakes). connect() returns a connection object with close(); ping(conn) runs select 1; read(conn) runs the trade_decisions read."""
    conn_ms: List[float] = []
    first_ms: List[float] = []
    errs = 0
    last = None
    for i in range(n):
        if i and gap_s > 0:
            sleep(gap_s)
        try:
            dispose()
            t0 = clock()
            c = connect()
            t1 = clock()
            ping(c)
            t2 = clock()
            conn_ms.append((t1 - t0) * 1000.0)
            first_ms.append((t2 - t1) * 1000.0)
            if last is not None:
                try:
                    last.close()
                except Exception:  # noqa: BLE001
                    pass
            last = c
        except Exception:  # noqa: BLE001
            errs += 1
    out = [summarize("new physical connect", conn_ms, errs), summarize("first select 1 on it", first_ms)]
    warm: List[float] = []
    werr = 0
    if last is not None:
        for _ in range(m):
            try:
                t0 = clock()
                ping(last)
                warm.append((clock() - t0) * 1000.0)
            except Exception:  # noqa: BLE001
                werr += 1
        out.append(summarize("warm select 1", warm, werr))
        if read is not None:
            rd: List[float] = []
            rerr = 0
            for _ in range(min(m, 20)):
                try:
                    t0 = clock()
                    read(last)
                    rd.append((clock() - t0) * 1000.0)
                except Exception:  # noqa: BLE001
                    rerr += 1
                    break                       # one failure (no table / no rights) is enough: do not hammer
            out.append(summarize("read trade_decisions", rd, rerr))
        try:
            last.close()
        except Exception:  # noqa: BLE001
            pass
    return out


def read_lines(res: List[Dict[str, object]]) -> List[str]:
    """Plain words from the numbers. A probe has no verdict: it says which of connect / round trip / table read is the slow part."""
    by = {str(r["label"]): r for r in res}
    c, w, t = by.get("new physical connect"), by.get("warm select 1"), by.get("read trade_decisions")
    out: List[str] = []
    if c and c["n"] == 0:
        return ["  no connection could be opened in this probe (errors above): that is itself the finding; check the database service and the network first."]
    if c and c["p50"] >= 1000:
        out.append(f"  a fresh connect takes {c['p50']:.0f} ms at the median: the cost is reaching the database (network / listener / service level), not a query.")
    elif c and c["p95"] >= 1500:
        out.append(f"  connects are usually fine (p50 {c['p50']:.0f} ms) but the slow ones reach {c['p95']:.0f} ms: an intermittent network or listener delay; repeat at a busy and a quiet time.")
    if w and w["n"] and w["p50"] >= 100:
        out.append(f"  a bare `select 1` round trip is {w['p50']:.0f} ms at the median: the line to the database is slow (distance / VPN / throttled network), whatever the statement.")
    if w and w["n"] and t and t["n"] and t["p50"] >= 5 * max(w["p50"], 1.0) and t["p50"] >= 200:
        out.append(f"  the trade_decisions read ({t['p50']:.0f} ms) is much slower than a bare round trip ({w['p50']:.0f} ms): look at that table (size, index, retention).")
    return out or ["  all three timings are low at this moment: if the service still logs slow calls, run it again when they happen (09:40-10:05 IST), then compare with the night run."]


def render(service: str, res: List[Dict[str, object]], now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    ist = now.astimezone(timezone(timedelta(hours=5, minutes=30)))
    L = [f"DB PROBE {service}  {ist.strftime('%Y-%m-%d %H:%M IST')}  (read-only; fresh connects are made in this probe process only)",
         f"  {'timing':<24}{'n':>4}{'err':>5}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}"]
    for r in res:
        L.append(f"  {str(r['label']):<24}{r['n']:>4}{r['errors']:>5}{r['p50']:>9.1f}{r['p95']:>9.1f}{r['max']:>9.1f}")
    L += ["READ"] + read_lines(res)
    return "\n".join(L)


def main() -> int:
    sys.path.insert(0, "/app")
    try:
        import db  # the service's own module (same engine, wallet, call timeout)
        from sqlalchemy import text
    except Exception as e:  # noqa: BLE001
        print("db_probe: run it inside a service container: docker compose exec -T real-trade-service python3 - < scripts/db_probe.py  (" + str(e)[:100] + ")")
        return 2
    n = int(_env_num("PROBE_N", 8, 1, N_MAX))
    m = int(_env_num("PROBE_M", 20, 1, M_MAX))
    gap = _env_num("PROBE_GAP_S", 1.0, 0.0, GAP_MAX)
    eng = db.get_engine()

    def connect():
        return eng.connect()

    def ping(c):
        c.execute(text("select 1 from dual")).scalar()

    def read(c):
        c.execute(text("select 1 from trade_decisions fetch first 1 rows only")).fetchall()

    res = run_probe(connect, eng.dispose, ping, read, n=n, m=m, gap_s=gap)
    print(render(os.environ.get("PROBE_SERVICE", "service"), res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
