#!/usr/bin/env python3
"""db_stall_watch.py - round 742: READ-ONLY database stall logger. Two parts in one file:

  WATCH (runs INSIDE a service container, the service's own db.py engine, wallet and call timeout; started by scripts/db_stall_watch.sh):
      docker compose exec -T position-stocks-service python3 - < scripts/db_stall_watch.py
      env: WATCH_SERVICE (label), WATCH_SECONDS (default 23400 = 6.5 h, max 43200), WATCH_INTERVAL_S (default 5, 1..60), WATCH_STALL_MS (default 1000),
           WATCH_CONNECT_EVERY (a fresh connect every N ticks, default 12 = once a minute, 0 = never)
  REPORT (runs on the host, plain python3):
      python3 scripts/db_stall_watch.py --report gates_out/db_stall_2026-12-29.txt [--tz-offset 5.5]

Why: the 24 and 28 Dec reviews showed DPY-4024 call timeouts (39 on 28 Dec against a target of 2), 'oracle slow' time spread over every table, and slow connects on a Saturday and a
Sunday with no trading at all. The application logs only the calls the application itself makes. This watcher makes ONE tiny call every few seconds, whatever the application is doing,
and writes a line only when that call was slow or failed, so the question 'is the database / the line to it stalling, and when, and in both services at the same minute?' gets a
timeline that does not depend on trading load.

What it does (all inside THIS process only; the running service is not touched, its own pool lives in another process):
  - one connection, `select 1 from dual` every WATCH_INTERVAL_S; a call slower than WATCH_STALL_MS is written as a STALL line, an error as an ERROR line (and the connection is re-opened);
  - every WATCH_CONNECT_EVERY ticks a FRESH physical connection is timed too (CONNECT line when slow or failed);
  - a BEAT line every 60 s (ticks, max ms in that minute) proves the watcher was alive, so a quiet stretch can be told apart from a dead watcher.
No write, no DDL, no order. One connection held open (two for a moment during a fresh-connect probe)."""
from __future__ import annotations

import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

SECONDS_MAX, INTERVAL_MIN, INTERVAL_MAX = 43200.0, 1.0, 60.0


def _env_num(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def watch(service: str, ping: Callable[[], None], fresh_connect: Callable[[], None], reopen: Callable[[], None], emit: Callable[[str], None],
          seconds: float, interval_s: float = 5.0, stall_ms: float = 1000.0, connect_every: int = 12,
          clock: Callable[[], float] = time.perf_counter, wall: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> Dict[str, int]:
    """Pure core (testable with fakes). ping() runs one `select 1`; fresh_connect() opens, uses and closes one new physical connection; reopen() replaces the held connection after an error.
    Returns counters. Never raises: an error is a line, not a crash."""
    n_ticks = n_stall = n_err = n_conn_slow = 0
    beat_max, beat_n, beat_t = 0.0, 0, wall()
    end = clock() + seconds
    emit(f"START {_iso(wall())} svc={service} interval_s={interval_s:g} stall_ms={stall_ms:g} connect_every={connect_every}")
    while clock() < end:
        t0 = clock()
        n_ticks += 1
        beat_n += 1
        try:
            ping()
            ms = (clock() - t0) * 1000.0
            beat_max = max(beat_max, ms)
            if ms >= stall_ms:
                n_stall += 1
                emit(f"STALL {_iso(wall())} svc={service} kind=ping ms={ms:.0f}")
        except Exception as e:  # noqa: BLE001
            ms = (clock() - t0) * 1000.0
            beat_max = max(beat_max, ms)
            n_err += 1
            emit(f"ERROR {_iso(wall())} svc={service} kind=ping ms={ms:.0f} err={type(e).__name__}:{str(e).splitlines()[0][:90] if str(e) else ''}")
            try:
                reopen()
            except Exception:  # noqa: BLE001
                pass
        if connect_every and n_ticks % connect_every == 0:
            t1 = clock()
            try:
                fresh_connect()
                cms = (clock() - t1) * 1000.0
                if cms >= stall_ms:
                    n_conn_slow += 1
                    emit(f"STALL {_iso(wall())} svc={service} kind=connect ms={cms:.0f}")
            except Exception as e:  # noqa: BLE001
                cms = (clock() - t1) * 1000.0
                n_err += 1
                emit(f"ERROR {_iso(wall())} svc={service} kind=connect ms={cms:.0f} err={type(e).__name__}:{str(e).splitlines()[0][:90] if str(e) else ''}")
        if wall() - beat_t >= 60.0:
            emit(f"BEAT {_iso(wall())} svc={service} ticks={beat_n} max_ms={beat_max:.0f}")
            beat_n, beat_max, beat_t = 0, 0.0, wall()
        spent = clock() - t0
        if interval_s > spent:
            sleep(interval_s - spent)
    emit(f"END {_iso(wall())} svc={service} ticks={n_ticks} stalls={n_stall} connect_slow={n_conn_slow} errors={n_err}")
    return {"ticks": n_ticks, "stalls": n_stall, "connect_slow": n_conn_slow, "errors": n_err}


# ----------------------------------------------------------------------------------------------- report
_LINE = re.compile(r"^(START|STALL|ERROR|BEAT|END) (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})Z svc=(\S+)(.*)$")
_KV = re.compile(r"(\w+)=(\S+)")


def parse(text: str) -> List[Dict[str, object]]:
    """Log text -> events {tag, t (UTC datetime), svc, kind, ms, ticks}. Lines that do not match are ignored (a docker prefix or a stray message must not break the report)."""
    out: List[Dict[str, object]] = []
    for raw in (text or "").splitlines():
        m = _LINE.search(raw.strip())
        if not m:
            continue
        tag, ts, svc, rest = m.groups()
        kv = dict(_KV.findall(rest))
        try:
            t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        def _f(k):
            try:
                return float(kv[k])
            except (KeyError, ValueError):
                return None
        out.append({"tag": tag, "t": t, "svc": svc, "kind": kv.get("kind"), "ms": _f("ms"), "ticks": _f("ticks"), "max_ms": _f("max_ms")})
    return out


def _local(t: datetime, off_h: float) -> datetime:
    return t.astimezone(timezone(timedelta(hours=off_h)))


def render(events: List[Dict[str, object]], tz_offset_h: float = 5.5, together_s: int = 60) -> str:
    if not events:
        return "DB STALL REPORT: no watcher lines found in this file (is the watcher running? bash scripts/db_stall_watch.sh status)"
    bad = [e for e in events if e["tag"] in ("STALL", "ERROR")]
    beats = [e for e in events if e["tag"] == "BEAT"]
    svcs = sorted({str(e["svc"]) for e in events})
    L = ["DB STALL REPORT (read-only watcher; times IST unless --tz-offset says otherwise)"]
    t_lo, t_hi = min(e["t"] for e in events), max(e["t"] for e in events)
    L.append(f"watched {_local(t_lo, tz_offset_h).strftime('%Y-%m-%d %H:%M')} to {_local(t_hi, tz_offset_h).strftime('%H:%M')}; services: {', '.join(svcs)}; "
             f"beats {len(beats)} (one per minute of coverage), stalls/errors {len(bad)}")
    L += ["", "PER SERVICE", f"  {'service':<26}{'beats':>7}{'stalls':>8}{'errors':>8}{'connect':>9}{'worst ms':>10}{'p50 ms':>8}"]
    for s in svcs:
        b = [e for e in beats if e["svc"] == s]
        st = [e for e in bad if e["svc"] == s and e["tag"] == "STALL"]
        er = [e for e in bad if e["svc"] == s and e["tag"] == "ERROR"]
        cn = [e for e in bad if e["svc"] == s and e["kind"] == "connect"]
        ms = sorted(float(e["ms"]) for e in bad if e["svc"] == s and e["ms"] is not None)
        L.append(f"  {s:<26}{len(b):>7}{len(st):>8}{len(er):>8}{len(cn):>9}{(ms[-1] if ms else 0):>10.0f}{(ms[len(ms) // 2] if ms else 0):>8.0f}")
    hours = Counter(_local(e["t"], tz_offset_h).strftime("%H:00") for e in bad)
    if hours:
        L += ["", "STALLS + ERRORS BY HOUR"]
        top = max(hours.values())
        for h in sorted(hours):
            L.append(f"  {h}  {hours[h]:>4}  {'#' * max(1, int(40 * hours[h] / top))}")
    # the same minute in two or more services: the strongest sign of the database or the line to it
    per_min: Dict[str, set] = defaultdict(set)
    for e in bad:
        per_min[_local(e["t"], tz_offset_h).strftime("%Y-%m-%d %H:%M")].add(str(e["svc"]))
    both = sorted(m for m, s in per_min.items() if len(s) >= 2)
    L += ["", f"MINUTES WITH A STALL IN 2+ SERVICES AT ONCE: {len(both)} of {len(per_min)} stalled minutes"]
    for m in both[:12]:
        L.append(f"  {m}  {', '.join(sorted(per_min[m]))}")
    worst = sorted((e for e in bad if e["ms"] is not None), key=lambda e: -float(e["ms"]))[:10]
    if worst:
        L += ["", "10 WORST"]
        for e in worst:
            L.append(f"  {float(e['ms']):>8.0f} ms  {_local(e['t'], tz_offset_h).strftime('%d %b %H:%M:%S')}  {str(e['svc']):<24}{e['tag']} {e['kind'] or ''}")
    L += ["", "READ"]
    if not bad:
        L.append("  no stall or error was seen: the line to the database answered every probe quickly while the watcher ran.")
    else:
        share = (len(both) / len(per_min)) if per_min else 0.0
        if len(svcs) >= 2 and share >= 0.5:
            L.append(f"  {len(both)} of {len(per_min)} stalled minutes hit two services together: the database or the network to it stalls, whatever either service does.")
        elif len(svcs) >= 2:
            L.append("  most stalled minutes hit only one service: look at that service's own load (CPU throttle, a long statement) before the database.")
        else:
            L.append("  only one service was watched: run it for both to tell a database stall from one service's own problem.")
        if any(e["kind"] == "connect" for e in bad):
            L.append("  fresh connects stalled too: a listener / network cost, not a slow statement.")
        if any(e["tag"] == "ERROR" for e in bad):
            L.append("  ERROR lines mean the connection was dropped (DPY-4011 style): a firewall / NAT idle timeout or a database-side disconnect fits better than load.")
    L.append("  coverage: a stretch with no BEAT lines means the watcher itself was not running, not that the database was fine.")
    return "\n".join(L)


# ----------------------------------------------------------------------------------------------- main
def _run_watch() -> int:
    sys.path.insert(0, "/app")
    try:
        import db  # the service's own module (same engine, wallet, call timeout)
        from sqlalchemy import text
    except Exception as e:  # noqa: BLE001
        print("db_stall_watch: run it inside a service container: docker compose exec -T position-stocks-service python3 - < scripts/db_stall_watch.py  (" + str(e)[:100] + ")", flush=True)
        return 2
    eng = db.get_engine()
    held = {"c": None}

    def _open():
        if held["c"] is not None:
            try:
                held["c"].close()
            except Exception:  # noqa: BLE001
                pass
            held["c"] = None
        held["c"] = eng.connect()

    def ping():
        if held["c"] is None:
            _open()
        held["c"].execute(text("select 1 from dual")).scalar()

    def fresh_connect():
        c = eng.connect()
        try:
            c.execute(text("select 1 from dual")).scalar()
        finally:
            c.close()

    def emit(line: str) -> None:
        print(line, flush=True)

    watch(os.environ.get("WATCH_SERVICE", "service"), ping, fresh_connect, _open, emit,
          seconds=_env_num("WATCH_SECONDS", 23400, 10, SECONDS_MAX), interval_s=_env_num("WATCH_INTERVAL_S", 5, INTERVAL_MIN, INTERVAL_MAX),
          stall_ms=_env_num("WATCH_STALL_MS", 1000, 100, 60000), connect_every=int(_env_num("WATCH_CONNECT_EVERY", 12, 0, 1000)))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--report" in argv:
        i = argv.index("--report")
        paths = [a for a in argv[i + 1:] if not a.startswith("--")]
        off = 5.5
        if "--tz-offset" in argv:
            try:
                off = float(argv[argv.index("--tz-offset") + 1])
            except (IndexError, ValueError):
                pass
        text_all = ""
        for p in paths:
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    text_all += f.read() + "\n"
            except OSError as e:
                print(f"db_stall_watch: cannot read {p}: {e}", file=sys.stderr)
        print(render(parse(text_all), off))
        return 0
    return _run_watch()


if __name__ == "__main__":
    sys.exit(main())
