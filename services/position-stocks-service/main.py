"""
main.py — position-stocks-service FastAPI entry point.

Lifecycle:
  startup:
    1. init_tables() — create scalp_* tables (+ auto-migrate any columns
       added to an existing table, see db.py::_ensure_columns)
    2. Start Angel One WS client (feed/ws_client.py)
    3. Warn loudly if RISK_PER_TRADE_PCT_CONFIRMED=false
  background loop (every 10s during market hours) — see _run_cycle():
    4. Reconcile exits — poll Dhan's super order book for TARGET_LEG/
       STOP_LOSS_LEG fills on OPEN positions, release capital (runs
       unconditionally — regardless of service_enabled/is_armed/
       auto_pilot_enabled — so exits already in flight are never orphaned)
    5. EOD squareoff check at 3:00 PM IST — ALSO unconditional (2026-09-12
       fix: previously this only ran if gate.is_armed was True, meaning a
       disarmed service with open positions would silently skip the hard
       flat-by-3pm sweep — the exact "no exceptions" case tracking doc §3.7
       exists to prevent.)
    6. service_enabled gate — if the whole module is toggled off
       (POST /service/disable), screening + entry stop here; reconciliation
       and EOD squareoff above still ran.
    7. is_armed gate — if not armed, screening still stops here too (no
       point scanning if entries can't fire), but EOD/reconciliation above
       already ran regardless.
    8. Run screening scan (1m/5m/15m/60m windows) — this ALWAYS runs once
       armed+enabled+market-open, regardless of auto_pilot_enabled, so
       GET /candidates stays live even with auto-pilot off (session 6).
    9. Quality gate (screening/quality_gate.py) checks the top
       config.QUALITY_GATE_TOP_N ranked candidates — best-effort, fast,
       fail-open — skipping any that fail and trying the next ranked one.
   10. auto_pilot_enabled gate — only the AUTOMATIC entry attempt is gated
       by this (added session 6); the background loop stops here if it's
       off, but a manual POST /cycle/run bypasses this specific check.
   11. Attempt entry on the first candidate that clears the quality gate —
       gated by circuit_breaker.is_open() (session 30 fix: this check used
       to live in the background loop, before _run_cycle() was even
       called, which meant a tripped breaker also skipped steps 4/5 above
       — moved here so reconcile/EOD stay unconditional no matter what).
  shutdown:
    stop WS client gracefully

API endpoints:
  POST /auth/login                   — admin login (SAME username/password as
                                          real-trade-service — see auth/admin_auth.py).
                                          Returns a Bearer token; every mutating
                                          route below requires it.
  POST /auth/logout                  — confirms token validity; stateless (frontend
                                          just drops the token locally)
  GET  /health                       — liveness probe
  GET  /status                       — full state dump
  POST /arm                          — arm the service (enable real orders)
  POST /disarm                       — disarm
  POST /service/enable                — re-enable the whole module (screening+entries)
  POST /service/disable               — pause the whole module (screening+entries);
                                          exit reconciliation + EOD squareoff still run
  POST /autopilot/enable              — resume automatic entries each cycle
  POST /autopilot/disable             — stop automatic entries; screening/candidates
                                          keep running so you can watch without acting
  POST /cycle/run                    — force one scan+entry cycle right now, bypassing
                                          the 10s timer and auto_pilot_enabled (still
                                          requires is_armed + service_enabled)
  GET  /positions                    — open + recent scalp positions (buy/sell price, P&L)
  GET  /trades/history                — full trade ledger with summary stats (win rate,
                                          total P&L), paginated
  GET  /journal/notes                — E30: reason + feeling notes, win rate / P&L by feeling, manual trades without a note
  PUT  /journal/notes/{position_id}  — E30: save / remove the reason + feeling of one trade (admin)
  GET  /candidates                   — latest screener output (no entry)
  GET  /candidates/log                — recent ScalpCandidateLog rows (why a
                                          candidate was entered/skipped, incl.
                                          quality-gate scores) — audit trail
  GET  /gate-policy                  — E285 batch 5: adaptive gate policy (state per gate + the evidence behind it)
  POST /gate-policy/run              — run the policy evaluation now (admin)
  POST /gate-policy/set              — operator override of one gate (admin)
  GET  /candidates/restricted        — learned intraday-restricted symbol list
                                          (seeded from live Dhan SELL rejections,
                                          filtered out of candidates every cycle)
  GET  /ledger                       — capital ledger state
  GET  /charges/cumulative           — brokerage + charges since the first booked trade (survives 3-day retention)
  GET  /charges/trades               — per-trade charges split + gross/net P&L of one day (stored ledger rows)
  POST /ledger/sync                  — force sync from Dhan
  POST /ledger/reset-daily            — manual/emergency reset of today's P&L
                                          + kill switch (normal case is handled
                                          automatically by the lazy daily reset)
  POST /kill                         — manual kill switch (like /disarm + kill)
  GET  /ws-status                    — WebSocket feed status
  GET  /dhan/ip-status                — E285 round 95: is this host's IP the one Dhan has registered (Dhan's getIP) + the IP guard counters
  GET  /dhan/live-orders              — raw live Dhan super-order book for this
                                          service's tagged orders (broker-side truth)
  GET  /dhan/account                  — Dhan connection/token status + live funds,
                                          same shared account real-trade-service owns
  POST /reconcile                    — force an exit-reconciliation pass now
  POST /breakeven-stop/enable         — turn on breakeven stop management
                                          (orders/breakeven.py) — moves an OPEN
                                          position's stop to entry once
                                          unrealized gain crosses its recorded
                                          trigger %; off by default
  POST /breakeven-stop/disable        — turn off breakeven stop management
"""
from __future__ import annotations

# group442: stored switch overrides (Real Money Calibration page) go into os.environ BEFORE config is read. Never blocks boot.
import control.boot  # noqa: F401

import asyncio
import notifier
import logging
import os
from env_util import env_float_safe  # E503: a typo / blank setting must not stop the import
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta, time as dt_time
from typing import Optional

import config

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
logger = logging.getLogger("position-stocks-main")

# 2026-10-04 (log noise): httpx logs every outbound request at INFO and uvicorn logs every /health probe
# (container healthchecks + the browser's api.ping()) -- together most of the log volume. httpx -> WARNING
# (HTTPX_LOG_LEVEL=INFO restores it); successful /health access lines are dropped (ACCESS_LOG_HEALTH=1 restores
# them; a non-200 /health still logs).
def _quiet_noisy_loggers() -> None:
    import re as _re
    import logging as _lg
    import os as _os
    _lvl = getattr(_lg, (_os.getenv("HTTPX_LOG_LEVEL") or "WARNING").strip().upper(), _lg.WARNING)
    if not isinstance(_lvl, int):
        _lvl = _lg.WARNING
    for _n in ("httpx", "httpcore"):
        _lg.getLogger(_n).setLevel(_lvl)
    if (_os.getenv("ACCESS_LOG_HEALTH") or "").strip().lower() in ("1", "true", "yes"):
        return
    _pat = _re.compile(r'"GET \S*/health(\?\S*)? HTTP/[\d.]+" 200')

    class _NoHealthAccess(_lg.Filter):
        def filter(self, record):  # noqa: A003
            try:
                return not _pat.search(record.getMessage())
            except Exception:  # noqa: BLE001
                return True

    _acc = _lg.getLogger("uvicorn.access")
    if not any(getattr(f, "_stockky_health_filter", False) for f in _acc.filters):
        _flt = _NoHealthAccess()
        _flt._stockky_health_filter = True
        _acc.addFilter(_flt)


_quiet_noisy_loggers()

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as SATimeoutError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session

import db as _db
import pipeline_status
from auth.admin_auth import (
    require_admin, verify_admin_password, issue_session_token, AdminAuthError,
)
from auth import dhan_credentials_ro
from capital import ledger, shared_order_budget, shared_symbol_lock
from execution import dhan_client
from feed import ws_client
from models import ScalpCandidateLog, ScalpGateState, ScalpIntradayRestrictedSecurity, ScalpPosition, ScalpTradeJournal
from orders import breakeven, eod_squareoff, event_hook, momentum_hook, overnight_stop, reconcile, stop_watchdog, tape_hook, trailing
from orders import adaptive, plain_short, pullback_rearm, scaleout
from orders import calendar_gate, charges_ledger, excursion, journal_notes, review_stats, trade_stats, window_health
from orders.entry import (
    attempt_entry, attempt_manual_entry, log_quality_reject,
    ManualEntryRejected, InsufficientCapitalSkip,
    reset_last_skip, last_skip_reason, is_symbol_specific_skip,
)
from orders.eod_squareoff import close_position_now, ManualCloseRejected
from resilience import circuit_breaker
from screening import intraday_eligibility, quality_gate, scan_hits, scan_why, shortlist, trade_gates
from screening.engine import scan, on_tick_hook as _engine_tick_hook
from tz_utils import (
    ist_today_str, ist_time_at_or_after, is_market_open_ist, parse_hhmm, iso_utc,
    ist_now, as_aware, IST,
)


def _ist_midnight_today_utc() -> datetime:
    """this session — start of the current IST calendar day, as a
    tz-aware UTC datetime, for /trades/history?range=today. Mirrors the
    IST-calendar-date convention the frontend's own closedToday filter and
    ist_today_str() already use."""
    today_ist = ist_now().date()
    midnight_ist = datetime.combine(today_ist, dt_time.min, tzinfo=IST)
    return midnight_ist.astimezone(timezone.utc)


# ── Startup / shutdown ───────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    try:  # session72 (#2): classify why the previous process ended; never fatal
        import boot_forensics
        boot_forensics.record_boot("position-stocks-service")
    except Exception as _bf:
        logger.debug("boot_forensics unavailable: %s", _bf)
    try:
        from auth.admin_auth import log_auth_config
        log_auth_config("position-stocks-service")
    except Exception as _ac:
        logger.debug("auth config check failed: %s", _ac)
    # Init DB tables
    _db.init_tables()

    # BUG FIX (Issue #4): clear any stale symbol locks left from a previous
    # run where release() was never called (e.g. dead-entry path in reconcile.py
    # before that fix, or a crash mid-exit). Safe at startup — any genuinely
    # open position still has its OPEN/EXIT_LEGS_REJECTED status row.
    _startup_session_factory = _db.get_session_factory()
    with _startup_session_factory() as _startup_db:
        released = shared_symbol_lock.cleanup_stale(_startup_db)
        if released:
            logger.warning(
                "position-stocks-service startup: cleaned up %d stale symbol lock(s): %s",
                len(released), released,
            )

    # E238: warm the /board/shadow-report cache once after boot (days=30, the value strategy_readout asks for) so the first call is a
    # cache hit. Background thread, never fatal, skipped when the board or the cache is off.
    if config.BOARD_ENABLED and config.BOARD_REPORT_CACHE_S > 0 and _board_report_claim(30):
        threading.Thread(target=_board_report_refresh_bg, args=(30,), daemon=True, name="board-report-warm").start()

    # E285 round 96: build the learned volume curve now, in the background, so it is ready before 09:45 (it was built on the first liquidity check). Never fatal.
    try:
        from orders import volume_profile as _vp
        _vp.warm()
    except Exception as _vpe:  # noqa: BLE001
        logger.debug("volume profile warm-up skipped: %s", _vpe)

    if not config.RISK_PER_TRADE_PCT_CONFIRMED:
        # BUG FIX (session112 round 20 — found while adding lifespan()
        # coverage): the old message had a bare, unescaped `%` in
        # "<your chosen %>" — with %-style logging that's an invalid format
        # spec once `config.RISK_PER_TRADE_PCT` is substituted in for the
        # first `%.1f%%`, so `logger.warning(...)` raised inside stdlib
        # logging's own formatter every time this branch actually fired
        # (RISK_PER_TRADE_PCT_CONFIRMED unset/false at startup). Python's
        # default StreamHandler.emit() swallows that via handleError() —
        # so it never crashed the process — but the intended warning was
        # silently replaced by a bare "Logging error" traceback on stderr,
        # every single startup, for exactly the misconfiguration this
        # warning exists to flag. Escaped the stray `%` as `%%`.
        logger.warning(
            "⚠️  RISK_PER_TRADE_PCT_CONFIRMED is not set — using placeholder "
            "RISK_PER_TRADE_PCT=%.1f%%. Set RISK_PER_TRADE_PCT_CONFIRMED=true and "
            "RISK_PER_TRADE_PCT=<your chosen %%> in env before going live.",
            config.RISK_PER_TRADE_PCT,
        )

    import session_keys as _sk
    if not config.ADMIN_PASSWORD_HASH or not _sk.can_sign("position-stocks", config.SESSION_SECRET):
        logger.warning(
            "⚠️  ADMIN_PASSWORD_HASH and/or SESSION_SECRET_POSITION_STOCKS (or legacy SESSION_SECRET) is not set — every "
            "arm/disarm/enable/kill/etc. request will 401 until the SAME "
            "ADMIN_PASSWORD_HASH (or _B64) / SESSION_SECRET already used by "
            "real-trade-service's .env is present for this service too."
        )

    # Start the Angel One WebSocket feed
    await ws_client.start()
    # BUG FIX (session48 followup): on_tick_hook was defined in screening/engine.py
    # but never registered with ws_client — so _volume_accum stayed 0 for every symbol
    # and the volume-floor check in scan() filtered ALL candidates on every tick.
    # Wire it up here at startup so tick activity counts are live from the first frame.
    ws_client.register_on_tick(_engine_tick_hook)
    logger.info("position-stocks-service: ready on port %d", config.PORT)

    # round 741: load the Dhan security list in the background so the first entry of the day does not wait for the download
    # (23 Dec: 36.5 s in security_id). Non-fatal; DHAN_SECURITY_WARM_ENABLED=0 turns it off.
    try:
        from execution import dhan_client as _dhan_client_warm
        _dhan_client_warm.start_security_warm_task()
    except Exception as _we:  # noqa: BLE001
        logger.debug("startup Dhan security warm-up not started (non-fatal): %s", _we)

    # group305: Market Board (display + shadow logging only). Never fatal: a failure here must not stop the scalper.
    _board_task = None
    if config.BOARD_ENABLED:
        try:
            from feed import bar_store as _bar_store, fno_list as _fno_list
            from screening import board_runner as _board_runner
            _bar_store.install()
            _fno_list.refresh_in_background()
            _board_task = asyncio.create_task(_board_runner.loop(), name="position-stocks-board-loop")
        except Exception as _be:  # noqa: BLE001
            logger.warning("position-stocks-service: Market Board not started (%s: %s)", type(_be).__name__, _be)

    # group356/372 (WS-6): background evaluator that fills in what each stored structure observation did over the next 1/5/10/20 sessions.
    # Read-only evidence; history HTTP + DB run on a worker thread; never raises into boot; STRUCTURE_OBS_ENABLED=false starts nothing.
    _struct_obs_task = None
    if getattr(config, "STRUCTURE_OBS_ENABLED", True):
        try:
            from orders import structure_observation as _struct_obs
            _struct_obs_task = asyncio.create_task(_struct_obs.run_loop(_db.get_session_factory()), name="position-stocks-structure-obs-loop")
        except Exception as _se:  # noqa: BLE001
            logger.warning("position-stocks-service: structure observation loop not started (%s: %s)", type(_se).__name__, _se)

    # Start background trading loop
    _bg_task = asyncio.create_task(_trading_loop(), name="position-stocks-trading-loop")
    # BUG FIX (session47): independent fast reconcile/EOD loop — see the
    # BUG FIX comment above _FAST_RECONCILE_INTERVAL_S.
    _reconcile_task = asyncio.create_task(_fast_reconcile_loop(), name="position-stocks-fast-reconcile-loop")
    # group280 (plan C1): read-only Dhan order-update WebSocket; only when DHAN_ORDER_WS_ENABLED=1.
    global _order_ws_listener
    _order_ws_task = None
    if config.DHAN_ORDER_WS_ENABLED:
        from execution import order_ws

        def _order_ws_creds():
            with _db.get_session_factory()() as _s:
                return dhan_credentials_ro.get_decrypted_credentials(_s)
        _order_ws_listener = order_ws.OrderUpdateListener(_order_ws_creds)
        _order_ws_task = asyncio.create_task(_order_ws_listener.run(), name="position-stocks-order-ws")
        logger.info("position-stocks-service: Dhan order-update WebSocket listener started (read-only)")

    try:  # E115: the Time Machine live picker - worker + timer threads (idle when TM_GATE_MODE=off). Never fatal.
        from orders import tm_gate as _tm_gate_boot
        _tm_gate_boot.start()
    except Exception as _tmg:  # noqa: BLE001
        logger.warning("time machine gate did not start (%s)", _tmg)

    yield

    try:
        from orders import tm_gate as _tm_gate_boot
        _tm_gate_boot.stop()
    except Exception:  # noqa: BLE001
        pass

    # Graceful shutdown
    if _order_ws_task is not None:
        _order_ws_listener.stop()
        _order_ws_task.cancel()
        try:
            await _order_ws_task
        except asyncio.CancelledError:
            pass
    if _board_task is not None:
        _board_task.cancel()
        try:
            await _board_task
        except asyncio.CancelledError:
            pass
    if _struct_obs_task is not None:
        _struct_obs_task.cancel()
        try:
            await _struct_obs_task
        except asyncio.CancelledError:
            pass
    _bg_task.cancel()
    _reconcile_task.cancel()
    try:
        await _bg_task
    except asyncio.CancelledError:
        pass
    try:
        await _reconcile_task
    except asyncio.CancelledError:
        pass
    await ws_client.stop()
    try:
        import boot_forensics
        boot_forensics.mark_clean_shutdown()
    except Exception:
        pass
    logger.info("position-stocks-service: shutdown complete")


app = FastAPI(title="position-stocks-service", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# group442: Real Money Calibration switches (GET/POST/DELETE /control/..., admin session required). See control/kit.py.
from control import kit as _control_kit  # noqa: E402
from control.catalog import CATALOG as _CONTROL_CATALOG  # noqa: E402

try:  # a bug in the control page must never stop the trading service from booting
    _control = _control_kit.Controller("position-stocks-service", _CONTROL_CATALOG, restart_hint="docker compose restart position-stocks-service")
    _control_kit.mount(app, _control, require_admin)
except Exception as _control_err:  # noqa: BLE001
    logging.getLogger(__name__).error("group442: control routes NOT mounted (%s: %s) - the service keeps running without the Calibration page", type(_control_err).__name__, _control_err)


# group 267 (2026-10-09): a request that cannot get a DB connection within DB_POOL_TIMEOUT used to surface as an unhandled
# exception (HTTP 500 + a 100-line traceback, e.g. POST /cycle/run). It is a transient "busy" condition, not a bug in the
# route: answer 503 + Retry-After with a one-line log so the dashboard can retry instead of showing a server error.
@app.exception_handler(SATimeoutError)
async def _db_pool_busy_handler(request, exc):  # noqa: ANN001
    logger.warning("position-stocks: DB connection pool busy for %s %s - answering 503 (%s)",
                   getattr(request, "method", "?"), getattr(getattr(request, "url", None), "path", "?"),
                   str(exc).split(" (Background on this error")[0][:200])
    return JSONResponse(status_code=503, headers={"Retry-After": "5"},
                        content={"detail": "Database connection pool is busy - retry in a few seconds."})


_EOD_SQUAREOFF_TIME = parse_hhmm(config.EOD_SQUAREOFF_TIME_IST, 15, 0)
# 2026-09-19 (audit finding): pre-market CDSL eDIS check time.
_EDIS_MORNING_CHECK_TIME = parse_hhmm(config.EDIS_MORNING_CHECK_TIME_IST, 9, 0)

# session42 audit: two new time gates for entry quality.
# Before 09:15 (group 268; was 09:30, now guarded by screening/opening_gate.py): first 15 min of NSE session have extreme volatility, wide
#   spreads, and many false breakouts — tick-buffer data is also too thin
#   for meaningful range-position or momentum-consistency calculations.
# After 14:30: less than 30 min to EOD squareoff, not enough time for a
#   position to reach target before being force-flattened at a loss.
_NO_ENTRY_BEFORE = parse_hhmm(os.getenv("ENTRY_NO_BEFORE_IST", "09:15"), 9, 15)   # group 268: was 09:30; screening/opening_gate.py now guards the opening window
_NO_ENTRY_AFTER  = parse_hhmm(os.getenv("ENTRY_NO_AFTER_IST",  "14:30"), 14, 30)
_SCAN_INTERVAL_S = 10.0   # run screener every 10 seconds
_cycle_lock = asyncio.Lock()  # prevents the background loop and a manual
                               # POST /cycle/run from overlapping

# BUG FIX (session47 — "reconcile/exits should never wait behind screening"):
# _run_cycle() already runs reconcile_exits unconditionally as its FIRST
# stage every _SCAN_INTERVAL_S tick, but that stage still sits behind
# _cycle_lock together with screening/quality-gate/entry — so its real-world
# cadence is (sleep + PREVIOUS full cycle's total duration), not a clean
# 10s, whenever quality-gate's fundamental/technical checks add a few
# seconds. Adding an independent fast reconcile loop closes that gap the
# same way real-trade-service's fast-exit tick does: this loop never takes
# _cycle_lock at all (same lock-free pattern the existing manual POST
# /reconcile route already used, safely, before this change — see that
# route's docstring; reconcile.run_exit_reconciliation() only ever acts on
# Dhan's own confirmed order status per position, so a redundant concurrent
# call is a no-op for any position the other caller already closed), so it
# keeps running on its own tight interval regardless of how long screening
# is taking. _run_cycle()'s own reconcile stage stays as-is (harmless,
# idempotent, and still useful as a same-cycle catch-up) — this is purely
# additive.
_FAST_RECONCILE_INTERVAL_S = max(5.0, env_float_safe("FAST_RECONCILE_INTERVAL_S", 6))


async def _fast_reconcile_loop() -> None:
    """Independent of _trading_loop()/_cycle_lock — see the BUG FIX
    comment above _FAST_RECONCILE_INTERVAL_S. Runs only during market
    hours; never touches entry/screening, only exit reconciliation (Dhan
    order-status sync) and, if due, the EOD squareoff sweep — the same two
    "unconditional, regardless of armed/enabled" stages _run_cycle() itself
    runs first. A failure here is logged and the loop continues; it must
    never crash the process or block the slower screening loop."""
    while True:
        try:
            await asyncio.sleep(_FAST_RECONCILE_INTERVAL_S)
            factory = _db.get_session_factory()
            if factory is None:
                continue
            # BUG FIX (session73, open-issue #2): resolve_stuck_pending()
            # exists specifically to resolve PRIOR-DAY *_PENDING_RECONCILE
            # rows via dhanhq.get_trade_history — it does not touch the live
            # order book and does not need the market to be open. It was
            # previously only reachable through run_exit_reconciliation()
            # below, which is gated on is_market_open_ist(), so a position
            # stuck after Friday's EOD squareoff could never be resolved
            # until Monday's market open — it just sat on the entry-price
            # placeholder all weekend (confirmed live: INDORAMA/NAHARINDUS
            # still PENDING_RECONCILE at 2-3 days old on a Sunday). Run it
            # unconditionally here; it already self-throttles to once per
            # config.PENDING_RECONCILE_SWEEP_INTERVAL_S (default 600s)
            # internally, so this adds no meaningful extra load off-hours.
            with factory() as db:
                try:
                    await asyncio.to_thread(reconcile.resolve_stuck_pending, db)
                except Exception as e:
                    logger.error("position-stocks: off-hours stuck-pending sweep error: %s", e, exc_info=True)
            # GROUP 193: keep the shared exposure figure fresh regardless of the screening
            # loop's gates (disabled / disarmed / past entry cutoff / market closed) — see
            # ledger.publish_exposure. Throttled + change-detected inside; fail-open.
            with factory() as db:
                await asyncio.to_thread(ledger.publish_exposure, db)
            # GROUP 210 (item 14): free symbol locks that no live position backs (AVALON's lock stayed until
            # restart). Throttled inside; never raises; keeps young claims and dead-exit-SELL locks.
            with factory() as db:
                _swept = await asyncio.to_thread(shared_symbol_lock.sweep_stale, db)
                if _swept:
                    logger.warning("position-stocks: released %d stale symbol lock(s): %s", len(_swept), _swept)
            # GROUP 232: keep today's closed cards on the real fills (entry from the order book when the
            # super-order row has none). Throttled inside, idempotent, never raises, runs after the close too.
            with factory() as db:
                await asyncio.to_thread(reconcile.auto_repair_closed_entry_prices, db)
            # group 263: book every newly settled trade into the charges ledger (throttled to 1/min, never raises),
            # so the stored figures never wait for a dashboard read or the 3-day retention job.
            with factory() as db:
                await asyncio.to_thread(charges_ledger.sync_throttled, db)
            if not is_market_open_ist(honor_session_proof=False):   # group321: exit reconcile / EOD never wait on the price verdict
                continue
            with factory() as db:
                try:
                    n_closed = await asyncio.to_thread(reconcile.run_exit_reconciliation, db)
                    if n_closed:
                        logger.info("position-stocks: fast-reconcile closed %d position(s)", n_closed)
                except Exception as e:
                    logger.error("position-stocks: fast-reconcile error: %s", e, exc_info=True)
                    continue
                try:
                    # session68, OFF by default (config.STAGNATION_EXIT_ENABLED)
                    # — see orders/eod_squareoff.py::run_stagnation_exit's
                    # docstring. Runs in the same fast loop as reconcile so a
                    # stagnant position frees its capital/slot promptly
                    # rather than waiting for the slower 10s screening cycle.
                    n_stagnant = await asyncio.to_thread(eod_squareoff.run_stagnation_exit, db)
                    if n_stagnant:
                        logger.info("position-stocks: stagnation-exit closed %d position(s)", n_stagnant)
                except Exception as e:
                    logger.error("position-stocks: stagnation-exit error: %s", e, exc_info=True)
                try:
                    # 2026-10-02: record each open trade's high/low (read-only,
                    # not gated by the breakeven toggle) — orders/excursion.py.
                    await asyncio.to_thread(excursion.run_excursion_tracking, db)
                except Exception as e:
                    logger.error("position-stocks: excursion-tracking error: %s", e, exc_info=True)
                try:
                    # this session ("breakeven stop is dead code — fix it"),
                    # OFF by default (ScalpGateState.breakeven_stop_enabled)
                    # — see orders/breakeven.py::run_breakeven_stop's
                    # docstring. Same fast-loop placement as stagnation-exit
                    # just above so a position that's crossed its trigger
                    # gets its stop moved promptly, not on the next 10s
                    # screening cycle.
                    n_breakeven = await asyncio.to_thread(breakeven.run_breakeven_stop, db)
                    if n_breakeven:
                        logger.info("position-stocks: breakeven-stop moved %d stop(s)", n_breakeven)
                except Exception as e:
                    logger.error("position-stocks: breakeven-stop error: %s", e, exc_info=True)
                try:
                    # group 217: ratchet the stop up behind the peak (orders/trailing.py). Env switch
                    # TRAILING_STOP_ENABLED; runs after excursion tracking so max_price_seen is current.
                    n_trail = await asyncio.to_thread(trailing.run_trailing_stop, db)
                    if n_trail:
                        logger.info("position-stocks: trailing-stop raised %d stop(s)", n_trail)
                except Exception as e:
                    logger.error("position-stocks: trailing-stop error: %s", e, exc_info=True)
                try:
                    # E270: a reliable adverse order-flow tape pulls an open trade's stop in / trims its target to the next HVN wall (orders/tape_hook.py).
                    # After trailing, before the stop watchdog and the plain-short guard; FLOW_EXIT_MODE live | log | off.
                    n_tape = await asyncio.to_thread(tape_hook.run_tape_exit, db)
                    if n_tape:
                        logger.info("position-stocks: tape-exit tightened %d position(s)", n_tape)
                except Exception as e:
                    logger.error("position-stocks: tape-exit error: %s", e, exc_info=True)
                try:
                    # E275: momentum-health exit - 2 of 5 signals pull the stop in, 3 close a trade in profit (orders/momentum_hook.py); MOMENTUM_EXIT_MODE live | off.
                    n_mom = await asyncio.to_thread(momentum_hook.run_momentum_exit, db)
                    if n_mom:
                        logger.info("position-stocks: momentum-exit acted on %d position(s)", n_mom)
                except Exception as e:
                    logger.error("position-stocks: momentum-exit error: %s", e, exc_info=True)
                try:
                    # E272 round 11: a fresh typed event against an open Super Order trade pulls its stop in (orders/event_hook.py); EVENT_HELD_TIGHTEN_ENABLED.
                    n_ev = await asyncio.to_thread(event_hook.run_event_tighten, db)
                    if n_ev:
                        logger.info("position-stocks: event-tighten moved %d stop(s)", n_ev)
                except Exception as e:
                    logger.error("position-stocks: event-tighten error: %s", e, exc_info=True)
                try:
                    # group 340: close a position whose own stop did not fire (orders/stop_watchdog.py)
                    n_breach = await asyncio.to_thread(stop_watchdog.run_stop_watchdog, db)
                    if n_breach:
                        logger.warning("position-stocks: stop-watchdog closed %d position(s) whose stop did not fire", n_breach)
                except Exception as e:
                    logger.error("position-stocks: stop-watchdog error: %s", e, exc_info=True)
                try:
                    # E114: plain-order shorts (no Super Order): book a filled broker stop, re-place a dead one, software target, breach cover, watch unconfirmed SELLs (orders/plain_short.py)
                    n_plain = await asyncio.to_thread(plain_short.run_plain_short_guard, db)
                    if n_plain:
                        logger.warning("position-stocks: plain-short guard closed or resolved %d item(s)", n_plain)
                except Exception as e:
                    logger.error("position-stocks: plain-short guard error: %s", e, exc_info=True)
                try:
                    # E285 round 164: the kept half of a MOMENTUM_SCALEOUT split (plain long + stamp): book its half-sell, its stop fill, re-place a dead stop, target / breach exits (orders/scaleout.py)
                    n_so = await asyncio.to_thread(scaleout.run_scaleout_guard, db)
                    if n_so:
                        logger.warning("position-stocks: scale-out guard closed or resolved %d item(s)", n_so)
                except Exception as e:
                    logger.error("position-stocks: scale-out guard error: %s", e, exc_info=True)
                try:
                    # E285 round 167: alert-only - Dhan's net INTRADAY position of a stock traded today vs what the app holds (orders/residual_guard.py); RESIDUAL_GUARD_ENABLED
                    from orders import residual_guard
                    n_res = await asyncio.to_thread(residual_guard.run_residual_guard, db)
                    if n_res:
                        logger.warning("position-stocks: residual guard raised %d position-mismatch alert(s)", n_res)
                except Exception as e:
                    logger.error("position-stocks: residual guard error: %s", e, exc_info=True)
                try:
                    # short selling (E102): live shorts are covered at SHORT_SQUAREOFF_TIME_IST (14:55), before the 15:00 sweep
                    n_short_cover = await asyncio.to_thread(eod_squareoff.run_short_squareoff, db)
                    if n_short_cover:
                        logger.warning("position-stocks: short square-off sent %d cover order(s)", n_short_cover)
                except Exception as e:
                    logger.error("position-stocks: short square-off error: %s", e, exc_info=True)
                try:
                    gate = db.query(ScalpGateState).filter_by(mode="REAL").first()
                    today = ist_today_str()
                    eod_fired = gate and gate.eod_squareoff_fired_date == today
                    if ist_time_at_or_after(_EOD_SQUAREOFF_TIME) and not eod_fired:
                        logger.info("position-stocks: fast-reconcile loop caught EOD squareoff time")
                        await asyncio.to_thread(eod_squareoff.run_eod_squareoff, db)
                except Exception as e:
                    logger.error("position-stocks: fast-reconcile EOD check error: %s", e, exc_info=True)
                try:
                    # this session: trade-history retention cleanup, same
                    # once-per-IST-day pattern as the EOD check just above.
                    # Deliberately NOT gated on is_market_open_ist() the way
                    # the rest of this loop's body is — the loop already
                    # `continue`s before reaching here when the market is
                    # closed, so this still only runs during market hours in
                    # practice; that's fine since it only ever touches
                    # already-closed positions, nothing time-sensitive.
                    gate = db.query(ScalpGateState).filter_by(mode="REAL").first()
                    today = ist_today_str()
                    cleanup_done_today = gate and gate.retention_cleanup_last_run_date == today
                    if gate and not cleanup_done_today:
                        n_deleted = await asyncio.to_thread(reconcile.run_retention_cleanup, db)
                        gate.retention_cleanup_last_run_date = today
                        db.commit()
                        if n_deleted:
                            logger.info("position-stocks: retention-cleanup deleted %d row(s)", n_deleted)
                        # Batch 1 (2026-11-02): same once-a-day slot also trims scalp_candidate_log (CANDIDATE_LOG_RETENTION_DAYS).
                        from orders import candidate_log_writer as _clw
                        await asyncio.to_thread(_clw.purge_old, db)
                except Exception as e:
                    logger.error("position-stocks: retention-cleanup error: %s", e, exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("position-stocks: fast-reconcile loop error")


# Session 72 (open-issue #8): symbols recently skipped for INSUFFICIENT_CAPITAL.
# symbol -> (retry_after_monotonic, available_capital_at_skip). In-memory on
# purpose: a restart just re-tries once, which is harmless.
_capital_starved: dict = {}


def _capital_cooldown_filter(db: Session, candidates: list) -> tuple[list, list]:
    """Drop candidates still cooling down after a capital-sizing skip, unless
    available capital has grown enough (a position closed) that a retry could
    now succeed. Returns (kept, skipped_symbols)."""
    if not _capital_starved or config.CAPITAL_STARVED_COOLDOWN_S <= 0:
        return candidates, []
    now = time.monotonic()
    try:
        avail = float(ledger.get_state(db).get("available_capital") or 0.0)
    except Exception:
        avail = None
    kept, skipped = [], []
    for c in candidates:
        entry = _capital_starved.get(c.symbol)
        if entry is None:
            kept.append(c)
            continue
        until, avail_at_skip = entry
        grew = (avail is not None and
                (avail - avail_at_skip) >= max(abs(avail_at_skip) * config.CAPITAL_STARVED_RETRY_ON_GROWTH_PCT / 100.0, 50.0))
        if now >= until or grew:
            _capital_starved.pop(c.symbol, None)
            kept.append(c)
        else:
            skipped.append(c.symbol)
    return kept, skipped


def _note_capital_starved(db: Session, symbol: str) -> None:
    try:
        avail = float(ledger.get_state(db).get("available_capital") or 0.0)
    except Exception:
        avail = 0.0
    _capital_starved[symbol] = (time.monotonic() + config.CAPITAL_STARVED_COOLDOWN_S, avail)


# group163 (item 4): affordability / free-slot pre-checks that run BEFORE the
# quality gate. Both are exact lower bounds, so they never drop a candidate that
# attempt_entry() could have entered:
#   - a position needs at least 1 share, so ltp > available_capital can never be funded
#     (reserve_capital + reserve_additional together need max(position_value, qty*ltp));
#   - attempt_entry() refuses when open positions >= MAX_CONCURRENT_SCALP_POSITIONS
#     (same OPEN + EXIT_LEGS_REJECTED count).
# group345: symbol -> monotonic time until which it is left out after a price-only entry-gate reject (see config.GATE_REJECT_COOLDOWN_S).
_gate_rejected: dict = {}
_GATE_COOLDOWN_PREFIXES = ("PRICE_GUARD", "RANGE_GATE", "PENNY_STOCK", "MIN_QTY", "RR_FLOOR", "STOP_ATR_FLOOR", "MIN_PRICE", "PENNY_TICK", "MIN_NOTIONAL")   # E249: + per-symbol sizing / level rejects


def _note_gate_reject(symbol: str, skip_reason) -> None:
    if config.GATE_REJECT_COOLDOWN_S > 0 and skip_reason and str(skip_reason).startswith(_GATE_COOLDOWN_PREFIXES):
        if len(_gate_rejected) > 2000:
            _gate_rejected.clear()
        _gate_rejected[symbol] = time.monotonic() + config.GATE_REJECT_COOLDOWN_S


def _gate_cooldown_filter(candidates: list) -> tuple[list, list]:
    """Drop candidates still cooling down after a deterministic entry-gate reject. Returns (kept, skipped_symbols)."""
    if not _gate_rejected or config.GATE_REJECT_COOLDOWN_S <= 0:
        return candidates, []
    now = time.monotonic()
    kept, skipped = [], []
    for c in candidates:
        until = _gate_rejected.get(c.symbol)
        if until is None:
            kept.append(c)
        elif now >= until:
            _gate_rejected.pop(c.symbol, None)
            kept.append(c)
        else:
            skipped.append(c.symbol)
    return kept, skipped


# E185: the pick loop runs every ~15 s and a stock that fails the same entry gate fails it again each cycle, so the same "skipped" line (13 times for one
# symbol in 10 minutes) and the same "no shortlisted pick" summary buried everything else in the log. A skip is logged at INFO when the symbol's gate
# CHANGES or the line is older than this many seconds; otherwise at DEBUG. The skip itself (summary["shortlist_skips"], _mark_pick, the dashboard) is unchanged.
_SKIP_LOG_REPEAT_S = 300.0
_skip_logged: dict = {}      # symbol -> (gate code, monotonic time of the last INFO line)


def _skip_is_new(symbol: str, skip, now: Optional[float] = None) -> bool:
    """True when this symbol's skip should be logged at INFO: first time, a different gate than last time, or the last INFO line is old. Records it. Never raises."""
    try:
        now = time.monotonic() if now is None else now
        code = str(skip).split(":", 1)[0]
        last = _skip_logged.get(symbol)
        if last is not None and last[0] == code and now - last[1] < _SKIP_LOG_REPEAT_S:
            return False
        _skip_logged[symbol] = (code, now)
        return True
    except Exception:  # noqa: BLE001
        return True


def _attempt_entry_with_skip_reason(db, candidate, quality=None):
    """group335: attempt_entry plus the reason of its last SKIPPED row, read on the SAME thread (the reason is thread-local).
    Looks attempt_entry up at call time, so a patched one still works. Returns (position_or_None, skip_reason_or_None)."""
    reset_last_skip()
    res = attempt_entry(db, candidate, quality=quality)
    _reason = None if res else last_skip_reason()
    if _reason:
        _note_gate_reject(candidate.symbol, _reason)
    return res, _reason


def _attempt_rearm_entry(db, candidate, quality, hit):
    """2026-10-19: attempt_entry for a pullback re-arm trigger. Same thread-local skip handling as _attempt_entry_with_skip_reason, but a
    skip here never starts the price-gate cooldown (the symbol was already armed because of one)."""
    reset_last_skip()
    res = attempt_entry(db, candidate, quality=quality, rearm=hit)
    return res, (None if res else last_skip_reason())


async def _pullback_rearm_step(db, trigger, gate, summary, _stage):
    """2026-10-19: look at the armed pullback setups (orders/pullback_rearm.py) BEFORE the screener scan, because the screener drops a stock once
    its window return fades - exactly what a pullback does. AUTO cycles only, behind the same switches as any automatic entry (auto-pilot,
    free slot, loss brake, market filter, circuit breaker) and the same quality gate + attempt_entry gates. Returns the entered symbol or None.
    Never raises: any failure here leaves the normal scan untouched."""
    try:
        if trigger != "AUTO" or not pullback_rearm.enabled() or not gate.auto_pilot_enabled or not config.AUTO_ENTRIES_ENABLED:
            return None
        _t = time.perf_counter()
        hits = pullback_rearm.scan()
        if not hits:
            return None
        if _open_slots_full(db) is not None or circuit_breaker.is_open():
            return None
        if await asyncio.to_thread(trade_gates.loss_brake_reject, db) or await trade_gates.market_gate_reject():
            return None
        from screening.engine import Candidate as _Cand
        for hit in hits:
            pullback_rearm.consume(hit["symbol"])
            cand = _Cand(symbol=hit["symbol"], window_minutes=int(hit["window_minutes"]), pct_change=float(hit["pct_change"]),
                         current_ltp=float(hit["ltp"]), tick_activity=0)
            _cache = quality_gate.get_cache_batch(db, [cand.symbol])
            quality = await quality_gate.check(cand.symbol, cached=_cache.get(cand.symbol))
            ok, reason = quality.passes()
            if not ok:
                log_quality_reject(db, cand, quality, reason)
                logger.info("position-stocks: pullback re-arm %s refused by the quality gate - %s", cand.symbol, reason)
                continue
            result, skip = await asyncio.to_thread(_attempt_rearm_entry, db, cand, quality, hit)
            if result:
                circuit_breaker.record_success()
                summary["entered_symbol"] = cand.symbol
                summary["pullback_rearm"] = True
                _stage("pullback_rearm", "Pullback Re-arm Entry", _t, symbol=cand.symbol, detail=f"ENTERED {cand.symbol} - {hit['why']}")
                return cand.symbol
            logger.info("position-stocks: pullback re-arm %s did not clear entry (%s)", cand.symbol, str(skip)[:120])
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("position-stocks: pullback re-arm step failed (normal scan continues): %s", e, exc_info=True)
        return None


_last_shortlist: dict = {"at": None, "rows": [], "evaluated": 0, "passed": 0, "entered_symbol": None, "held_by_gate": []}   # group332/337: latest best-picks shortlist, for GET /shortlist


def _mark_pick(symbol: str, outcome: str, detail: Optional[str] = None) -> None:
    """group337: record what became of one shortlisted pick (ENTERED / SKIPPED:<reason> / NOT_TRIED). Display only; never raises.
    E259: `detail` is the full skip text (e.g. OPENING_GATE:GAP_UP:+5.46% > +3.00%); the outcome keeps only the code."""
    try:
        for r in _last_shortlist["rows"]:
            if r.get("symbol") == symbol:
                r["outcome"] = outcome
                if detail:
                    r["skip_detail"] = str(detail)[:140]
        if outcome == "ENTERED":
            _last_shortlist["entered_symbol"] = symbol
    except Exception:  # noqa: BLE001
        pass
_unaffordable_logged_at: float = float("-inf")  # -inf: the first log is never suppressed, even right after boot


def _unaffordable_filter(db: Session, candidates: list) -> tuple[list, list]:
    """Drop candidates whose single-share price already exceeds the pool's
    available capital. Fail-open: any ledger read problem keeps everyone."""
    if not config.ENTRY_PRECHECK or not candidates:
        return candidates, []
    try:
        avail = float(ledger.get_state(db).get("available_capital") or 0.0)
    except Exception:
        return candidates, []
    kept, dropped = [], []
    for c in candidates:
        try:
            ltp = float(c.current_ltp)
        except (TypeError, ValueError):
            kept.append(c)
            continue
        if ltp > avail:
            dropped.append(c.symbol)
        else:
            kept.append(c)
    return kept, dropped


def _open_slots_full(db: Session) -> int | None:
    """Returns the open-position count when it already meets
    MAX_CONCURRENT_SCALP_POSITIONS (so no entry can succeed), else None.
    Fail-open on any DB error."""
    if not config.ENTRY_PRECHECK:
        return None
    try:
        n = db.query(ScalpPosition).filter(
            ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED"))
        ).count()
    except Exception:
        return None
    return n if n >= config.MAX_CONCURRENT_SCALP_POSITIONS else None


def _heal_session(db: Session, where: str) -> bool:
    """Batch 1 (2026-11-02): roll the cycle session back when an earlier stage left it in the failed-flush state.

    Several stages of _run_cycle catch their own exception as non-fatal and carry on with the SAME session. When that exception was a failed flush
    (for example a DPY-4024 call timeout inside an INSERT) the session stays unusable and the NEXT stage dies with "This Session's transaction has been
    rolled back due to a previous exception during flush". Acts only when db.is_active is False, so a stage that failed for another reason keeps its
    pending work. CYCLE_SESSION_HEAL=false turns it off. Never raises; True when it rolled back."""
    try:
        if ((os.getenv("CYCLE_SESSION_HEAL") or "").strip() or "true").lower() in ("0", "false", "no", "off"):
            return False
        if db.is_active:
            return False
        db.rollback()
        logger.warning("position-stocks: session was in a failed-flush state before '%s' - rolled back so the stage can run", where)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("position-stocks: session heal before '%s' failed", where, exc_info=True)
        return False


def _release_db_connection(db: Session, where: str) -> None:
    """E229: hand the pooled connection back before a slow network wait. A Session that has read anything keeps its connection checked out until
    commit/rollback, so awaiting news / VIX / Nifty calls with it open held one of the 4+4 pool slots for seconds while Oracle was slow
    ('QueuePool limit of size 4 overflow 4 reached'). Commit is the same call the cycle makes later; a failure is logged and rolled back, never raised."""
    try:
        db.commit()
    except Exception:
        logger.warning("position-stocks: connection release before %s failed", where, exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass


def _pool_status_text() -> str:
    """One line of pool numbers for the log when the pool runs dry. Never raises."""
    try:
        pool = _db.get_engine().pool
        return f"pool size={pool.size()} checked_out={pool.checkedout()} overflow={pool.overflow()}"
    except Exception:
        return "pool status unavailable"


async def _run_cycle(db: Session, trigger: str) -> dict:
    """One full cycle: reconcile → EOD check → screen → quality-gate the
    top candidates → attempt entry on the first that passes. Shared by the
    background loop (trigger="AUTO") and POST /cycle/run (trigger="MANUAL")
    so the two can never drift apart in behavior. Returns a small summary
    dict for the manual endpoint's response; the background loop ignores it.

    AUDIT ADD (this session): every stage below now records its own
    wall-clock duration (time.perf_counter(), ms) into summary["stages"],
    plus which symbol(s) it looked at / decided on. This was requested
    specifically for the "Run Cycle Now" button on the Position Stocks tab
    — previously a manual cycle only ever reported a 4-field tally
    (candidates_seen/entered_symbol/eod_fired/skipped_reason) with zero
    visibility into how long each stage took or which stocks were actually
    considered along the way. The background AUTO loop pays the same tiny
    bookkeeping cost (a few perf_counter() calls, no extra I/O) so the two
    triggers keep sharing one code path exactly as before."""
    cycle_started = time.perf_counter()
    summary = {
        "trigger": trigger,
        "started_at": iso_utc(datetime.now(timezone.utc)),
        "reconciled": 0, "eod_fired": False, "candidates_seen": 0,
        "entered_symbol": None, "skipped_reason": None,
        "stages": [],       # ordered list of {name, label, duration_ms, detail, ...}
        "total_duration_ms": 0.0,
    }
    # ADDED (session48 — "no live process shows and no stock name shows"):
    # mark the live snapshot running the moment a cycle starts, and update
    # it as each stage completes below (see _stage()) — see
    # pipeline_status.py's module docstring for the full reasoning.
    pipeline_status.start(trigger)

    def _stage(name: str, label: str, t0: float, **extra) -> None:
        entry = {"name": name, "label": label, "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}
        entry.update(extra)
        summary["stages"].append(entry)
        pipeline_status.set_stage(name, label, candidates=extra.get("candidates"))

    def _finalize() -> dict:
        summary["total_duration_ms"] = round((time.perf_counter() - cycle_started) * 1000, 1)
        # BUG FIX (this session — "Auto-Pilot ON but Last automatic/manual
        # run shows ~22 hours old, dashboard looks completely dead"):
        # gate.last_cycle_run_at/last_cycle_run_trigger were previously only
        # written at the very bottom of this function, on the single
        # full-success path (screening ran, quality-gated, entry attempted
        # either way). Every earlier return — SERVICE_DISABLED, NOT_ARMED,
        # PAST_EOD_TIME, BEFORE_ENTRY_WINDOW, PAST_ENTRY_CUTOFF,
        # ALL_CANDIDATES_INTRADAY_RESTRICTED, AUTO_PILOT_OFF, or simply "no
        # candidates cleared screening this tick" — skipped it entirely.
        # "No candidates this tick" is the overwhelming common case in a
        # quiet market, so _trading_loop() could be correctly ticking every
        # _SCAN_INTERVAL_S all day and the dashboard would still show a
        # stale timestamp from whenever a candidate last happened to make it
        # all the way through screening — exactly what was reported. Update
        # on every call to _finalize() (i.e. every single cycle, AUTO or
        # MANUAL, regardless of where it stopped) so "Last automatic/manual
        # run" always reflects that the loop is actually alive.
        if gate is not None:
            gate.last_cycle_run_at = datetime.now(timezone.utc)
            gate.last_cycle_run_trigger = trigger
            db.commit()
        pipeline_status.finish(summary)
        return summary

    # Reconcile exits first, and unconditionally — a position's TARGET_LEG/
    # STOP_LOSS_LEG can fill on Dhan's side whether or not this service is
    # currently armed/enabled/auto-piloting for NEW entries, and an orphaned
    # OPEN row blocks its symbol from ever being re-scanned plus keeps its
    # capital stuck reserved.
    _t = time.perf_counter()
    try:
        # AUDIT FIX (this session): run_exit_reconciliation() is a plain
        # sync function that calls dhan_client.get_super_order_list(),
        # which makes a real, blocking (synchronous requests/httpx-under-
        # the-SDK) network call to Dhan. Calling it directly here — inside
        # an `async def` that IS the single event loop this whole FastAPI
        # process runs on — freezes every other request this service is
        # handling (GET /health, GET /status, arm/disarm, etc.) for
        # however long that Dhan round trip takes, every single 10s tick.
        # Exact same "event-loop isolation" failure mode already found and
        # fixed twice earlier this session in feed/ws_client.py and
        # feed/angelone_session.py — those two calls were occasional
        # (cache-miss/login only); this one fires on every cycle.
        # Offloading to a worker thread instead, same fix shape.
        n_closed = await asyncio.to_thread(reconcile.run_exit_reconciliation, db)
        summary["reconciled"] = n_closed
        if n_closed:
            logger.info("position-stocks: reconciled %d exit(s)", n_closed)
        _stage("reconcile_exits", "Reconcile Exits", _t,
               detail=f"{n_closed} position(s) closed via Dhan fill" if n_closed else "No exits to reconcile")
    except Exception as e:
        logger.error("position-stocks: reconciliation error: %s", e, exc_info=True)
        _stage("reconcile_exits", "Reconcile Exits", _t, detail=f"Error: {e}")
    _heal_session(db, "gate read")   # Batch 1: the next line reads the gate row outside any try; a failed reconcile flush must not poison it

    gate = db.query(ScalpGateState).filter_by(mode="REAL").first()
    today = ist_today_str()

    # ── eDIS morning check (2026-09-19, audit finding) ──────────────────────
    # Unconditional like reconciliation/EOD above — this only reads eDIS
    # status and sends a notification, it places nothing, so it should run
    # regardless of service_enabled/is_armed. Only meaningful once there's
    # at least one converted-to-CNC OPEN position (see
    # ScalpPosition.overnight_converted_to_cnc, set by orders/eod_squareoff.py's
    # carry path) — nothing to verify otherwise, since every other position
    # here sells INTRADAY and never touches CDSL.
    edis_checked_today = gate and gate.edis_check_last_run_date == today
    if not edis_checked_today and ist_time_at_or_after(_EDIS_MORNING_CHECK_TIME):
        pending_cnc = (
            db.query(ScalpPosition)
            .filter_by(status="OPEN", overnight_converted_to_cnc=True)
            .count()
        )
        if gate is not None:
            gate.edis_check_last_run_date = today
            db.commit()
        if pending_cnc:
            try:
                summary_ = await asyncio.to_thread(dhan_client.edis_verification_summary, db)
                if summary_.get("verified_today") is False:
                    pending_syms = summary_.get("pending_symbols") or []
                    notifier.notify_critical(
                        f"⚠️ CDSL eDIS not yet verified — {pending_cnc} overnight-held "
                        f"position(s) need CNC clearance today. Pending: "
                        f"{', '.join(str(s) for s in pending_syms) or 'see Dhan app'}. "
                        f"Verify holdings (TPIN) in the Dhan app before market open, "
                        f"or today's stop-loss/exit on these can be rejected."
                    )
                elif summary_.get("verified_today") is None:
                    notifier.notify_critical(
                        f"⚠️ CDSL eDIS status unknown — {pending_cnc} overnight-held "
                        f"position(s) need CNC clearance today. Could not confirm "
                        f"verification status ({summary_.get('detail', 'no detail')}). "
                        f"Check the Dhan app manually before market open."
                    )
                # verified_today True: silent, nothing to flag.
            except Exception as e:
                logger.error("position-stocks: eDIS morning check failed: %s", e, exc_info=True)

    # ── Overnight protective stop recheck (session 72 rewrite) ──────────────
    # Runs once per day pre-market (same gate as the eDIS check above). All
    # logic lives in orders/overnight_stop.py::morning_recheck: it books any
    # fill first (order book, then Dhan trade history for orders that aged out
    # of today's book), only then re-arms for the REMAINING quantity, and
    # resets the per-order fill counters on re-arm. Best-effort, never fatal.
    if not edis_checked_today and ist_time_at_or_after(_EDIS_MORNING_CHECK_TIME):
        try:
            _stop_pct = getattr(config, "OVERNIGHT_STOP_LOSS_PCT", 4.0)
            _ons = await asyncio.to_thread(overnight_stop.morning_recheck, db, _stop_pct)
            if _ons.get("checked"):
                logger.info("position-stocks: overnight stop recheck %s", _ons)
        except Exception as e:
            logger.error("position-stocks: overnight stop recheck failed: %s", e, exc_info=True)

    # short selling (E102): cover live shorts at SHORT_SQUAREOFF_TIME_IST (14:55), same unconditional rule as the EOD sweep below.
    try:
        await asyncio.to_thread(eod_squareoff.run_short_squareoff, db)
    except Exception as e:
        logger.error("position-stocks: short square-off error: %s", e, exc_info=True)

    # EOD squareoff gate — unconditional: runs regardless of
    # service_enabled/is_armed/auto_pilot_enabled, same reasoning as exit
    # reconciliation above (tracking doc §3.7: "no exceptions").
    eod_fired = gate and gate.eod_squareoff_fired_date == today
    _heal_session(db, "EOD squareoff")   # Batch 1: a swallowed failed flush earlier in this cycle must not kill this stage
    _t = time.perf_counter()
    if ist_time_at_or_after(_EOD_SQUAREOFF_TIME) and not eod_fired:
        logger.info("position-stocks: EOD squareoff time reached — running sweep")
        # AUDIT FIX (this session): same event-loop-stall bug as the
        # reconciliation call above — run_eod_squareoff() places real,
        # blocking Dhan cancel/MARKET-SELL calls per open position,
        # synchronously, inside this coroutine. With several open
        # positions this could block every other request this service
        # handles for multiple seconds at exactly 3pm — the busiest,
        # highest-stakes moment for this endpoint to be unresponsive
        # (e.g. an admin hitting /kill or checking /status right then).
        await asyncio.to_thread(eod_squareoff.run_eod_squareoff, db)
        summary["eod_fired"] = True
        _stage("eod_squareoff", "EOD Squareoff", _t, detail="3:00 PM IST reached — flattened all open positions")
        return _finalize()
    _stage("eod_squareoff", "EOD Squareoff Check", _t,
           detail="Already fired today" if eod_fired else "Not yet due")

    _t = time.perf_counter()
    if gate is None or not gate.service_enabled:
        summary["skipped_reason"] = "SERVICE_DISABLED"
        _stage("gate_checks", "Gate Checks", _t, detail="Module disabled — screening/entry stopped here")
        return _finalize()

    if not gate.is_armed:
        summary["skipped_reason"] = "NOT_ARMED"
        _stage("gate_checks", "Gate Checks", _t, detail="Not armed — screening/entry stopped here")
        return _finalize()

    # Don't enter new positions after EOD squareoff time
    if ist_time_at_or_after(_EOD_SQUAREOFF_TIME):
        summary["skipped_reason"] = "PAST_EOD_TIME"
        _stage("gate_checks", "Gate Checks", _t, detail="Past EOD squareoff time — no new entries")
        return _finalize()

    # session42 audit: no-entry time windows.
    # Before 09:30: extreme open volatility, thin tick buffer, false breakouts.
    # After 14:30: <30 min to EOD — not enough time to reach target before
    #   being force-flattened, almost guarantees an EOD-squareoff loss.
    _now_ist = ist_now()
    _now_hhmm = (_now_ist.hour, _now_ist.minute)
    # BUG FIX (session47): parse_hhmm() returns a datetime.time object, which
    # has .hour/.minute — NOT .tm_hour/.tm_min (that's the attribute name for
    # time.struct_time, a completely different type). The old code raised
    # AttributeError on every single cycle, which killed _run_cycle before it
    # could do anything (screening, exits, everything downstream), and each
    # failure tripped the circuit breaker's half-open probe, re-opening it for
    # another 60s forever. This was the root cause of the repeating
    # "trading loop error" + "re-OPENING for another 60s" log lines.
    _no_before_hhmm = (_NO_ENTRY_BEFORE.hour, _NO_ENTRY_BEFORE.minute)
    _no_after_hhmm  = (_NO_ENTRY_AFTER.hour,  _NO_ENTRY_AFTER.minute)
    if _now_hhmm < _no_before_hhmm:
        summary["skipped_reason"] = "BEFORE_ENTRY_WINDOW"
        _stage("gate_checks", "Gate Checks", _t,
               detail=f"Before {_NO_ENTRY_BEFORE.hour:02d}:{_NO_ENTRY_BEFORE.minute:02d} IST — "
                      "opening volatility window, no new entries")
        return _finalize()
    if _now_hhmm >= _no_after_hhmm:
        summary["skipped_reason"] = "PAST_ENTRY_CUTOFF"
        _stage("gate_checks", "Gate Checks", _t,
               detail=f"After {_NO_ENTRY_AFTER.hour:02d}:{_NO_ENTRY_AFTER.minute:02d} IST — "
                      "too close to EOD to enter new positions")
        return _finalize()
    # group321: the loop above now runs on the calendar alone (so exit reconcile / EOD square-off never wait on the price-based
    # closed verdict); NEW entries still honour it.
    _proof_closed = False
    if trigger == "AUTO":
        try:
            from session_proof_client import closed_for_day as _closed_for_day
            _proof_closed = bool(_closed_for_day(ist_today_str()))
        except Exception:
            _proof_closed = False        # fail open, like every other use of the verdict
    if _proof_closed:
        summary["skipped_reason"] = "MARKET_CLOSED_PRICE_PROOF"
        _stage("gate_checks", "Gate Checks", _t, detail="Price-based check says the exchange did not trade today — no new entries")
        return _finalize()
    _stage("gate_checks", "Gate Checks", _t, detail="service_enabled + armed + before EOD — cleared to screen")

    # BUG FIX (session52 audit — "why is the scalp pool always starved of
    # capital?"): ledger.sync_from_broker() (refreshes total_allocated_
    # capital/available_capital from Dhan's live balance) was ONLY ever
    # wired to the manual POST /ledger/sync admin route — never called
    # automatically. Confirmed live: the pool's numbers were over an hour
    # stale, computed from an even-thinner cash snapshot than what was
    # actually free by the time a candidate needed sizing. real-trade-
    # service already re-syncs its own equity every cycle (see
    # execution/equity_sync.py's callers) — this brings position-stocks-
    # service to the same freshness standard. Runs in a worker thread
    # (dhan_client.get_funds is a blocking network call) — same event-loop-
    # isolation fix already applied to every other Dhan call in this
    # function (reconcile_exits, eod_squareoff above).
    _heal_session(db, "capital sync")   # Batch 1: a swallowed failed flush earlier in this cycle must not kill this stage
    _t = time.perf_counter()
    try:
        new_total = await asyncio.to_thread(ledger.sync_from_broker, db)
        if new_total > 0:
            _stage("ledger_sync", "Capital Sync", _t,
                   detail=f"scalp pool synced from Dhan — scalp pool=₹{new_total:.2f}")
        else:
            # E186: sync_from_broker returns 0.0 when Dhan's funds read failed or came back <= 0; the ledger keeps its last values.
            _stage("ledger_sync", "Capital Sync", _t,
                   detail="NOT synced - Dhan's funds read failed or returned <= 0; using the last-known ledger (new entries are refused once it is 15 min old)")
    except Exception as e:
        logger.error("position-stocks: ledger sync error: %s", e, exc_info=True)
        _stage("ledger_sync", "Capital Sync", _t, detail=f"Error: {e} — using last-known ledger values")

    # Get open symbols to exclude from candidates.
    # BUG FIX (session42 audit): previously only queried status="OPEN".
    # A position in status EXIT_LEGS_REJECTED has a real Dhan holding that
    # we can't exit yet (circuit-limit / surveillance) — re-entering the same
    # symbol would double the exposure in a stock we're already struggling to
    # exit. Include it in the exclusion set until the position is fully closed.
    open_syms = {
        p.symbol
        for p in db.query(ScalpPosition)
        .filter(ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED")))
        .all()
    }

    # DECISION (session46): count toward "preferred" using the same set as
    # the entry exclusion above (OPEN + EXIT_LEGS_REJECTED) — a position
    # stuck in EXIT_LEGS_REJECTED is still real exposure, so it still counts
    # as "already have a position here" for this purpose.
    under_preferred = len(open_syms) < config.MIN_PREFERRED_SCALP_POSITIONS

    if await _pullback_rearm_step(db, trigger, gate, summary, _stage):
        return _finalize()

    _heal_session(db, "scan")   # Batch 1: a swallowed failed flush earlier in this cycle must not kill this stage
    _t = time.perf_counter()
    candidates = scan(open_symbols=open_syms, under_preferred=under_preferred)
    try:                                   # E272: event-backed names (premarket plan) join the list so S1 does not wait for a rolling window; already-listed symbols keep their own row
        from screening.engine import scan_event_candidates
        _listed = {c.symbol for c in candidates}
        candidates = candidates + [c for c in scan_event_candidates("LONG", open_syms) if c.symbol not in _listed]
    except Exception:
        logger.exception("event candidate scan failed (non-fatal)")
    scan_hits.record_scan(candidates)      # E232: every symbol the scan listed, not only the top-N that reach the quality gate (record only, never raises)
    summary["candidates_seen"] = len(candidates)
    summary["under_preferred_positions"] = under_preferred
    # Top 10 by composite score, just for visibility on the Run Cycle
    # result — the full ranked list can be much longer (every symbol that
    # cleared its window's %-change + activity floor); this is what a
    # human actually wants to eyeball, not a wall of every passer.
    _stage("scan", "Scan (all 4 windows)", _t,
           detail=(
               f"{len(candidates)} symbol(s) cleared a window's %-change + activity floor"
               + (f" (relaxed {config.MIN_PREFERRED_THRESHOLD_RELAX_PCT:.0f}% — "
                  f"{len(open_syms)}/{config.MIN_PREFERRED_SCALP_POSITIONS} preferred positions open)"
                  if under_preferred else "")
           ),
           candidates=[
               {"symbol": c.symbol, "window": c.window_label, "pct_change": round(c.pct_change, 2),
                "current_ltp": c.current_ltp, "composite_score": round(c.composite_score, 2)}
               for c in candidates[:10]
           ])
    if not candidates:
        return _finalize()

    # AUDIT FIX (2026-09-15): filter out symbols that Dhan has previously
    # rejected as "not allowed to be traded in Intraday" (T2T/ASM/GSM
    # surveillance stocks). Previously there was no such filter — this service
    # would BUY a stock that its own EOD squareoff then couldn't SELL intraday,
    # stranding the position every single day it was picked. The restricted set
    # is built entirely from real Dhan SELL rejections (eod_squareoff.py ->
    # intraday_eligibility.record_restriction()) — no static list, same
    # approach as real-trade-service's own intraday_eligibility.py (session21e).
    # Fail-open: if the DB fetch fails, restricted_syms is empty and all
    # candidates pass through — better to try a buy than block everything.
    _t = time.perf_counter()
    restricted_syms = intraday_eligibility.get_restricted_symbols(db)
    if restricted_syms:
        before = len(candidates)
        candidates = [c for c in candidates if c.symbol not in restricted_syms]
        filtered = before - len(candidates)
        _stage("intraday_filter", "Intraday Eligibility Filter", _t,
               detail=(f"Removed {filtered} known-intraday-restricted symbol(s) from {before} candidate(s)"
                       if filtered else f"No restricted symbols in {before} candidate(s)"),
               restricted_count=len(restricted_syms))
    else:
        _stage("intraday_filter", "Intraday Eligibility Filter", _t,
               detail="No known-restricted symbols on record — all candidates pass through",
               restricted_count=0)
    if not candidates:
        summary["skipped_reason"] = "ALL_CANDIDATES_INTRADAY_RESTRICTED"
        return _finalize()

    # Screening runs regardless of auto_pilot_enabled (so /candidates stays
    # live) — only the automatic ENTRY is gated by it. A manual /cycle/run
    # deliberately bypasses this one check (mirroring real-trade-service's
    # manual cycle trigger working regardless of auto-pilot state).
    if trigger == "AUTO" and not gate.auto_pilot_enabled:
        summary["skipped_reason"] = "AUTO_PILOT_OFF"
        return _finalize()

    # Round 746: the explicit master switch (POSITION_STOCKS_AUTO_ENTRIES). No candidate row, no DB write: the cycle just ends.
    if trigger == "AUTO" and not config.AUTO_ENTRIES_ENABLED:
        summary["skipped_reason"] = "AUTO_ENTRIES_OFF"
        return _finalize()

    # group163 (item 4): every slot already taken -> attempt_entry() could only answer
    # MAX_POSITIONS, so skip the market filter and quality-gate HTTP calls entirely.
    _full = _open_slots_full(db)
    if _full is not None:
        summary["skipped_reason"] = "MAX_POSITIONS_FULL"
        _stage("quality_gate", "Quality Gate", time.perf_counter(),
               detail=f"Skipped — {_full}/{config.MAX_CONCURRENT_SCALP_POSITIONS} position slots already used")
        return _finalize()

    # 2026-10-02 loss-day fix: market filter + loss brake (AUTO entries only;
    # a manual /cycle/run bypasses them like it bypasses auto-pilot). Both
    # fail open — see screening/trade_gates.py.
    if trigger == "AUTO":
        _t = time.perf_counter()
        _brake = await asyncio.to_thread(trade_gates.loss_brake_reject, db)
        if _brake:
            summary["skipped_reason"] = _brake.split(":", 1)[0]
            _stage("trade_gates", "Loss Brake", _t, detail=_brake)
            return _finalize()
        _release_db_connection(db, "market gate")      # E229: the VIX / Nifty fetch below is a network wait
        _mkt = await trade_gates.market_gate_reject()
        if _mkt:
            summary["skipped_reason"] = "VIX_HIGH" if _mkt.startswith("VIX_HIGH") else "MARKET_WEAK"   # group330
            _stage("trade_gates", "Market Filter", _t, detail=_mkt)
            return _finalize()
        _stage("trade_gates", "Market Filter + Loss Brake", _t, detail="passed")

    # Quality-gate the top few ranked candidates (fast, best-effort, fail-
    # open — see screening/quality_gate.py) and enter the first that passes.
    _heal_session(db, "quality gate")   # Batch 1: a swallowed failed flush earlier in this cycle must not kill this stage
    _t = time.perf_counter()
    # DECISION (session46): under-preferred widens how many ranked candidates
    # get checked against quality_gate.py — never lowers quality_gate's own
    # bar (MIN_FUNDAMENTAL_SCORE/MIN_TECHNICAL_SCORE/MIN_MARKET_CAP_CR are
    # untouched). More looks at real candidates, not a lower bar for any one.
    # group332: with the shortlist on, look at up to SHORTLIST_MAX ranked names so the best 3-5 passers can be compared.
    _base_top_n = max(config.QUALITY_GATE_TOP_N, config.SHORTLIST_MAX) if config.SHORTLIST_ENABLED else config.QUALITY_GATE_TOP_N
    _effective_top_n = _base_top_n + (
        config.MIN_PREFERRED_EXTRA_TOP_N if under_preferred else 0
    )
    # session72 (#8): cooled-down capital-starved symbols are dropped BEFORE
    # the top-N slice so other candidates take their place (and no quality-gate
    # HTTP calls / candidate-log rows are spent on a symbol we know we can't fund).
    # group336: candidates from a scan window that keeps losing (>= N settled trades, low win rate, net negative over the last days) are left
    # out of this cycle; the window returns by itself when those trades age out. AUTO entries only - a manual cycle looks at everything.
    if trigger == "AUTO":
        candidates, _paused = window_health.filter_candidates(db, candidates)
        summary["windows_paused"] = _paused
        if not candidates:
            summary["skipped_reason"] = "ALL_CANDIDATES_WINDOW_PAUSED"
            return _finalize()
    candidates, _cooled = _capital_cooldown_filter(db, candidates)
    summary["capital_cooldown_skipped"] = _cooled
    if not candidates:
        summary["skipped_reason"] = "ALL_CANDIDATES_CAPITAL_COOLDOWN"
        return _finalize()
    candidates, _gate_cooled = _gate_cooldown_filter(candidates)
    summary["gate_cooldown_skipped"] = _gate_cooled
    if not candidates:
        summary["skipped_reason"] = "ALL_CANDIDATES_GATE_COOLDOWN"
        return _finalize()
    candidates, _unaffordable = _unaffordable_filter(db, candidates)
    summary["unaffordable_skipped"] = _unaffordable
    if _unaffordable:
        global _unaffordable_logged_at
        _nowm = time.monotonic()
        if _nowm - _unaffordable_logged_at >= 300:
            _unaffordable_logged_at = _nowm
            logger.info("position-stocks: %d candidate(s) priced above available capital, "
                        "not quality-gated (%s)", len(_unaffordable), ", ".join(_unaffordable[:8]))
    if not candidates:
        summary["skipped_reason"] = "ALL_CANDIDATES_UNAFFORDABLE"
        return _finalize()
    # group344: the price floor runs BEFORE the quality gate (HATHWAY at Rs10.6 spent three gate calls and was only rejected later at entry).
    if config.PRICE_FLOOR_BEFORE_GATE:
        _floor = max(float(config.MIN_STOCK_PRICE or 0.0), float(getattr(config, "ENTRY_MIN_PRICE", 0.0) or 0.0))
        if _floor > 0:
            _cheap = [c for c in candidates if 0 < float(getattr(c, "current_ltp", 0.0) or 0.0) < _floor]
            if _cheap:
                _cheap_ids = {id(c) for c in _cheap}
                candidates = [c for c in candidates if id(c) not in _cheap_ids]
                summary["below_price_floor"] = [c.symbol for c in _cheap]
                if not candidates:
                    summary["skipped_reason"] = "ALL_CANDIDATES_BELOW_PRICE_FLOOR"
                    return _finalize()
    top_n = candidates[: max(1, _effective_top_n)]
    scan_hits.mark_checked([c.symbol for c in top_n])      # E232
    # E229: warm the news / earnings check of the NEXT-ranked names in the background, so a fall-through to them does not start cold.
    _pw = int(getattr(config, "QUALITY_GATE_EVENT_PREWARM_EXTRA", 0) or 0)
    if _pw > 0:
        try:
            quality_gate.prewarm_events([c.symbol for c in candidates[len(top_n): len(top_n) + _pw]])
        except Exception:  # noqa: BLE001 - a warm-up must never stop the cycle
            logger.debug("position-stocks: event pre-warm skipped", exc_info=True)
    # AUDIT FIX (session 30): quality_gate.check() was awaited one candidate
    # at a time inside a plain `for` loop. Each individual check is now
    # internally concurrent (session 29's fund/tech gather fix), but across
    # candidates it was still fully serial — worst case (the first N-1
    # candidates all reject) the cycle paid N * (single-candidate-check
    # latency) before ever reaching entry. This is exactly the "several
    # candidates each go through quality_gate.py's checks... sequentially"
    # cost flagged back in session 25 as the source of scan-to-fill price
    # drift (later corrected after the fact in sessions 25/26, never
    # shortened at the source). Fetch all top_n candidates' quality signals
    # concurrently up front, then walk the results in the SAME priority
    # order as before to pick the first passer — identical pass/fail logic
    # and "only ever try one candidate per cycle" behavior, but worst-case
    # wait drops from sum(check_i) to max(check_i) across the batch.
    # Trade-off: this now always pays for QUALITY_GATE_TOP_N HTTP round
    # trips instead of stopping early at the first pass — each call is a
    # couple-second-timeout best-effort GET (config.QUALITY_GATE_TIMEOUT_S),
    # so the extra network cost is small next to the latency win, and
    # matches this module's own "fail-open, always fast" design intent.
    # session68: batch-read last-known-good scores BEFORE the async gather
    # (synchronous DB read — never touched from inside check() itself), so
    # a live timeout this cycle can fall back to real data instead of
    # blind None. See screening/quality_gate.py's get_cache_batch/check.
    _quality_cache = quality_gate.get_cache_batch(db, [c.symbol for c in top_n])
    _release_db_connection(db, "quality gate")     # E229: the gather below waits seconds on news / fundamentals services
    quality_results = await asyncio.gather(
        *(quality_gate.check(c.symbol, cached=_quality_cache.get(c.symbol)) for c in top_n)
    )
    # Persist whatever WAS fetched live this cycle for next time's fallback.
    quality_gate.upsert_cache_batch(db, quality_results)
    # LOG FIX: release the pooled connection before the next awaits — a slow
    # Oracle round trip while the session sat checked-out starved the pool.
    try:
        db.commit()
    except Exception:
        logger.warning("position-stocks: commit after quality-cache upsert failed", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
    checked = []
    entered_candidate = None
    for candidate, quality in zip(top_n, quality_results):
        ok, reason = quality.passes()
        checked.append({
            "symbol": candidate.symbol, "window": candidate.window_label,
            "passed": ok, "reason": reason,
            "fundamental_score": quality.fundamental_score, "technical_score": quality.technical_score,
            "market_cap_cr": quality.market_cap_cr,
        })
        if not ok:
            # E187: the same top-N names are quality-gated every ~15 s cycle and a rejected one is rejected again with the same reason. The INFO line AND the
            # ScalpCandidateLog audit row (an Oracle commit each) were written every time - CENTRUM "fundamental_score 12 < floor 25" twice in 15 s. Both now happen
            # when the symbol's reason first appears, changes, or is older than _SKIP_LOG_REPEAT_S; the "checked" list in the stage detail is unchanged.
            _qnew = _skip_is_new("Q:" + candidate.symbol, reason)
            logger.log(logging.INFO if _qnew else logging.DEBUG, "position-stocks: quality gate skipped %s — %s", candidate.symbol, reason)
            try:
                if _qnew:
                    log_quality_reject(db, candidate, quality, reason)
            except Exception:   # audit-trail write is best-effort; never abort the cycle
                logger.warning("position-stocks: could not log quality reject for %s", candidate.symbol, exc_info=True)
                try:
                    db.rollback()
                except Exception:
                    pass
            continue
        entered_candidate = (candidate, quality)
        break  # only ever try one candidate per cycle, same as before
    _stage("quality_gate", "Quality Gate", _t,
           detail=f"{sum(1 for c in checked if c['passed'])}/{len(checked)} checked candidate(s) passed",
           checked=checked)

    if entered_candidate:
        _heal_session(db, "entry attempt")   # Batch 1: a swallowed failed flush earlier in this cycle must not kill this stage
        _t = time.perf_counter()
        # AUDIT FIX (session 30): circuit_breaker.is_open() now gates right
        # here — the actual real-money Dhan call — instead of gating the
        # entire _run_cycle() invocation from outside (see _trading_loop()
        # below). Previously, once the breaker tripped open, the AUTO loop
        # skipped calling _run_cycle() at all for up to _RESET_TIMEOUT_S
        # (60s, longer if the half-open probe also fails) — which meant
        # exit reconciliation and EOD squareoff, both explicitly documented
        # elsewhere in this service (tracking doc §3.7, sessions 14/18) as
        # "unconditional, no exceptions," were silently skipped too, for as
        # long as the breaker stayed open. A real position whose TARGET_LEG/
        # STOP_LOSS_LEG filled on Dhan's side during that window would sit
        # un-reconciled, and a breaker still open right at 3pm would have
        # skipped the EOD flatten-all sweep entirely — exactly the
        # safety-relevant gap this doc's "no exceptions" rule exists to
        # prevent. Gating only the entry attempt (the one call that's
        # actually failure-prone / worth protecting) preserves the
        # breaker's real purpose — stop hammering a failing Dhan
        # connection with new entry orders — without silently pausing the
        # exits/EOD sweep that must always run.
        candidate, quality = entered_candidate
        if circuit_breaker.is_open():
            cb = circuit_breaker.status()
            summary["skipped_reason"] = "CIRCUIT_BREAKER_OPEN"
            _stage("entry_attempt", "Entry Attempt", _t,
                   symbol=candidate.symbol,
                   detail=(f"Circuit breaker OPEN ({cb['consecutive_failures']} consecutive failures, "
                           f"~{cb['seconds_until_retry']:.0f}s until retry) — skipping entry, "
                           f"reconcile/EOD still ran this cycle"))
        else:
            # FIX (session70 audit): capital-starved candidates now fall
            # through to the next quality-passing candidate in rank order.
            # Previously, attempt_entry() returned None for ALL skip reasons
            # and the loop always ended on the first quality-passer — so if
            # the top candidate hit INSUFFICIENT_CAPITAL (a pool-sizing
            # problem, not a quality problem), every cheaper already-vetted
            # candidate in the pool sat unconsidered that cycle. Now
            # attempt_entry() raises InsufficientCapitalSkip specifically for
            # capital-sizing failures; we catch it here and try the next
            # quality-passing candidate. All other skip reasons (MAX_POSITIONS,
            # KILL_SWITCH, REENTRY_GUARD, SECURITY_NOT_FOUND) still end the
            # cycle immediately — those are not capital-sizing problems and
            # retrying the next candidate would not help.
            result = None
            capital_skipped: list[str] = []
            quality_passers = [(c, q) for c, q in zip(top_n, quality_results) if q.passes()[0]]
            # E259: names the opening gate refuses right now (gap, under the open, weak previous day ...) must not use up the shortlist slots
            _held_by_gate: list = []
            try:
                from screening import gate_prefilter as _gpf
                quality_passers, _held_by_gate = _gpf.partition(quality_passers)
            except Exception:  # noqa: BLE001 - fail open: keep every passer
                _held_by_gate = []
            _last_shortlist["held_by_gate"] = _held_by_gate
            for _h in _held_by_gate:
                _hn = _skip_is_new("PF:" + _h["symbol"], _h["reason"])
                logger.log(logging.INFO if _hn else logging.DEBUG,
                           "position-stocks: %s held out of the shortlist (%s)", _h["symbol"], _h["reason"])
            if config.SHORTLIST_ENABLED and quality_passers:
                # group332: best 3-5 passers on scan score + Market Board conviction + quality + zone, tried best-first.
                _ts = time.perf_counter()
                _bp = None
                try:
                    if config.BOARD_ENABLED:
                        from screening import board as _board
                        _bp = await asyncio.wait_for(
                            asyncio.to_thread(_board.build, None, None, _board_open_symbols()),
                            timeout=config.SHORTLIST_BOARD_TIMEOUT_S)
                except Exception as _e:  # noqa: BLE001 - no board = score on the remaining parts
                    logger.debug("position-stocks: shortlist board read skipped (%s)", _e)
                _n_passed = len(quality_passers)
                try:
                    from orders import tm_gate as _tm_gate
                    _tm_gate.note_picks(quality_passers, "LONG")            # E115: trigger - warm the Time Machine verdicts of the names about to be ranked (background, never waits)
                except Exception:  # noqa: BLE001
                    pass
                _sl = shortlist.build(quality_passers, _bp)
                quality_passers = [(r["cand"], r["quality"]) for r in _sl]
                # group337: every pick starts as NOT_TRIED; the entry loop below fills in what really happened to it.
                _last_shortlist.update(at=time.time(), rows=[dict(r, outcome="NOT_TRIED") for r in shortlist.public(_sl)],
                                       evaluated=len(top_n), passed=_n_passed, entered_symbol=None)
                _stage("shortlist", "Best Picks Shortlist", _ts,
                       detail="; ".join(f"#{r['pick']} {r['symbol']} {r['score']}" for r in _sl),
                       picks=shortlist.public(_sl))
            _pick_skips: list[str] = []
            _skip_news = False          # E185: True when at least one skip was logged at INFO this cycle
            for _c, _q in quality_passers:
                try:
                    result, _skip = await asyncio.to_thread(_attempt_entry_with_skip_reason, db, _c, _q)
                    candidate = _c  # track which one actually attempted
                    quality = _q
                    _mark_pick(_c.symbol, "ENTERED" if result else "SKIPPED:" + (str(_skip).split(":", 1)[0] if _skip else "NO_ENTRY"),
                               None if result else (str(_skip) if _skip else None))
                    if (not result and config.SHORTLIST_FALLTHROUGH and is_symbol_specific_skip(_skip)):
                        # group335: this symbol failed a gate that only concerns it (VWAP / liquidity / depth / circuit / ...) -
                        # the next shortlisted pick may still be fine; global skips (not armed, kill switch, budget, max positions) still stop.
                        _pick_skips.append(f"{_c.symbol}:{str(_skip).split(':', 1)[0]}")
                        _new = _skip_is_new(_c.symbol, _skip)
                        _skip_news = _skip_news or _new
                        logger.log(logging.INFO if _new else logging.DEBUG,
                                   "position-stocks: %s skipped (%s) - trying next shortlisted pick", _c.symbol, str(_skip)[:120])
                        continue
                    break  # success or non-capital skip — stop here
                except InsufficientCapitalSkip as _ics:
                    _mark_pick(_c.symbol, "SKIPPED:INSUFFICIENT_CAPITAL")
                    capital_skipped.append(_c.symbol)
                    _note_capital_starved(db, _c.symbol)
                    logger.info(
                        "position-stocks: %s — INSUFFICIENT_CAPITAL, trying next candidate (%s)",
                        _c.symbol, _ics,
                    )
                    continue  # try the next quality-passing candidate
            if _pick_skips and not result:
                summary["shortlist_skips"] = _pick_skips
                logger.log(logging.INFO if _skip_news else logging.DEBUG,
                           "position-stocks: no shortlisted pick cleared its entry gates this cycle (%s)", ", ".join(_pick_skips))
            if capital_skipped and not result:
                logger.info(
                    "position-stocks: all %d quality-passing candidate(s) hit INSUFFICIENT_CAPITAL "
                    "this cycle (%s) — no entry",
                    len(capital_skipped), ", ".join(capital_skipped),
                )
            if result:
                circuit_breaker.record_success()
                summary["entered_symbol"] = candidate.symbol
            # Note: attempt_entry logs SKIPPED reasons internally either way
            _stage("entry_attempt", "Entry Attempt", _t,
                   symbol=candidate.symbol,
                   detail=f"ENTERED {candidate.symbol}" if result else f"{candidate.symbol} did not clear entry (see logs — capital/budget/risk gate)")
    else:
        _stage("entry_attempt", "Entry Attempt", time.perf_counter(),
               detail="No candidate cleared the Quality Gate this cycle — nothing to enter")

    # last_cycle_run_at/trigger are now written inside _finalize() itself
    # (see its definition above) so every early-return path updates it too.
    return _finalize()


async def _trading_loop() -> None:
    """Background coroutine: runs _run_cycle(trigger="AUTO") every
    _SCAN_INTERVAL_S during market hours.

    AUDIT CONFIRMED (this session, per explicit request — see
    real-trade-service/main.py's _check_and_expire_gates() docstring for
    the reference behavior this was checked against): admin-session
    expiry/logout has ZERO effect on this loop. Verified by reading every
    line this loop touches:
      - This function takes no `admin`/token parameter and never calls
        auth/admin_auth.require_admin() or decode_session_token() — it
        reads gate.is_armed / gate.service_enabled / gate.auto_pilot_enabled
        straight from the DB (ScalpGateState, via _run_cycle -> _get_gate),
        every single tick, independent of any browser session.
      - Unlike real-trade-service (which HAD to explicitly decouple
        `armed` from admin_authenticated on 2026-08-28 after finding they
        were tied together), this service never had a persisted
        `admin_authenticated` gate field to begin with — auth/admin_auth.py
        is a fully stateless JWT check applied only as a FastAPI
        Depends() on the handful of routes that MUTATE state (POST
        /arm, /disarm, /service/enable|disable, /autopilot/enable|disable,
        /cycle/run, /kill, /ledger/*, /reconcile). Every GET read route
        (/status, /positions, /candidates, /candidates/log, /trades/history,
        /ledger, /ws-status) requires no auth at all.
      - grep-confirmed: the ONLY three places `gate.is_armed` is ever
        assigned are POST /arm (True), POST /disarm (False), POST /kill
        (False) — all three explicit admin actions, none reachable from a
        session simply expiring. Same for auto_pilot_enabled/service_enabled
        (POST /autopilot/enable|disable, /service/enable|disable only).
    Net effect: once armed + service enabled + auto-pilot on, this loop
    keeps screening and entering through market hours with the dashboard
    closed and nobody logged in — stopping ONLY on an explicit admin
    /disarm, /service/disable, /autopilot/disable, or /kill call (or a
    genuine gate: daily-loss kill switch, market closed). A tripped
    circuit breaker no longer stops the loop itself (see session 30 fix
    inside _run_cycle) — it only blocks the entry-attempt step; reconcile/
    EOD/scan/quality-gate still run every tick regardless of breaker
    state. This already matches real-trade-service's tested guarantee;
    nothing needed to change here."""
    while True:
        try:
            await asyncio.sleep(_SCAN_INTERVAL_S)
            # AUDIT FIX (session 30): this used to also `continue` (skipping
            # _run_cycle entirely) when circuit_breaker.is_open() — moved
            # into _run_cycle() itself, gating only the entry attempt, so a
            # tripped breaker can never silently skip the unconditional
            # exit-reconciliation / EOD-squareoff steps. See _run_cycle()'s
            # entry-attempt block for the full reasoning.
            # group330/399: 09:10 pre-market plan (best-effort, once per IST day, never blocks the loop's own work).
            try:
                from screening import preopen as _preopen
                if _preopen.due():
                    await _preopen.run()
                if _preopen.due_final():                 # E272: final read after NSE matching ends (09:12)
                    await _preopen.run_final()
            except Exception:
                logger.exception("pre-open snapshot failed (non-fatal)")
            # E285 batch 4: 08:45-09:14 background warm-up of the news / earnings check (fills the 24 h event memory before the bell; best-effort, chunked, never blocks the loop).
            try:
                if quality_gate.preopen_warm_due():
                    _wf = _db.get_session_factory()
                    if _wf is not None:
                        with _wf() as _wdb:
                            quality_gate.preopen_warm_step(lambda: quality_gate.preopen_warm_symbols(_wdb))
            except Exception:
                logger.debug("pre-open event warm-up failed (non-fatal)", exc_info=True)
            # E285 batch 5: adaptive gate policy - reload the policy table into the entry cache when stale, and run the nightly evaluation (GATE_POLICY_JOB_AT_IST) once per trading day.
            try:
                from orders import gate_policy_job as _gpj
                if _gpj.tick_due():
                    _gpf = _db.get_session_factory()
                    if _gpf is not None:
                        await asyncio.to_thread(_gpj.tick, _gpf)
            except Exception:
                logger.debug("gate policy tick failed (non-fatal)", exc_info=True)
            # E272: 08:30 to 09:20 pre-market plan (overseas cues, VIX range, typed events, sector strength); best-effort, never blocks the loop.
            try:
                from screening import premarket_plan as _pmp
                if _pmp.due():
                    await _pmp.run()
            except Exception:
                logger.exception("premarket plan failed (non-fatal)")
            # group391: 09:10 opening plan (previous-day volatility per symbol, cache reads only; once per IST day, best-effort).
            try:
                from screening import opening_plan as _oplan, preopen as _pre2
                if _oplan.due():
                    _oplan.build(_pre2._universe())
            except Exception:
                logger.exception("opening plan build failed (non-fatal)")
            if not is_market_open_ist(honor_session_proof=False):   # group321: the cycle also reconciles exits + EOD; entries re-check below
                continue

            factory = _db.get_session_factory()
            if factory is None:
                continue

            async with _cycle_lock:
                with factory() as db:
                    await _run_cycle(db, trigger="AUTO")
                    # Short selling step 5/8 (E285 round 89: the shadow recorder is gone): the short cycle follows leftover old shadow rows and, in live mode, hands candidates to orders/short_live.py
                    # (run_short_cycle swallows its own errors). With the short switch off it only closes rows left over from an earlier switch-on.
                    _heal_session(db, "short cycle")
                    try:
                        from orders import short_entry as _short_entry
                        await _short_entry.run_short_cycle(db)
                    except Exception:
                        logger.exception("short shadow cycle failed (non-fatal)")

            # AUDIT FIX (this session): record_success() was previously only
            # called from inside _run_cycle when a candidate actually cleared
            # every gate and got ENTERED — never merely because a cycle ran
            # to completion without raising. Since candidate-free cycles are
            # the overwhelming common case (most 10s ticks find nothing to
            # enter), a single earlier failure spree could leave
            # circuit_breaker.status()'s reported `state` stuck at
            # "half_open" indefinitely — is_open() itself still correctly
            # stops blocking calls once the cooldown elapses (so this was
            # never a trading-safety gap), but the dashboard's circuit-
            # breaker badge could misreport an unhealthy state forever after
            # one blip, even while the loop is running cleanly. A circuit
            # breaker's success signal should mean "the protected call
            # completed without error", not "the call's business outcome was
            # a trade" — recording success here (any cycle that reaches this
            # point without an exception) matches that standard semantic and
            # lets a healthy loop actually report "closed" again.
            circuit_breaker.record_success()

        except asyncio.CancelledError:
            break
        except Exception as e:
            _pool_err = "QueuePool" in repr(e) or "TimeoutError" in type(e).__name__
            if "DPY-4024" in str(e) and not _pool_err:
                # round 656: a single Oracle call timeout is not a dry pool (19 Nov 15:11 IST log: "DB pool exhausted ... checked_out=0" with
                # an empty pool, 3 ERROR lines + a traceback per event). One WARNING line with the real pool numbers; same 5 s back-off, no breaker trip.
                logger.warning("position-stocks trading loop: Oracle call timeout, next cycle retries (%s): %s", _pool_status_text(), str(e)[:160])
                await asyncio.sleep(5)
                continue
            logger.error("position-stocks trading loop error: %s", e, exc_info=True)
            # DB pool/timeout trouble is infrastructure, not a broker failure — don't trip the
            # trading circuit breaker on it, and back off briefly so the pool can drain.
            if _pool_err:
                logger.error("position-stocks: DB pool exhausted: %s", _pool_status_text())      # E229
                await asyncio.sleep(5)
            else:
                circuit_breaker.record_failure()


# ── FastAPI dependency ───────────────────────────────────────────────────────
def get_db():
    yield from _db.get_db()


def _get_gate(db: Session) -> ScalpGateState:
    row = db.query(ScalpGateState).filter_by(mode="REAL").first()
    if row is None:
        row = ScalpGateState(mode="REAL")
        db.add(row)
        db.commit()
        db.refresh(row)
    _maybe_lazy_reset_gate_kill_switch(db, row)
    return row


def _maybe_lazy_reset_gate_kill_switch(db: Session, gate: ScalpGateState) -> None:
    """BUG FIX (session13, found via live testing): ScalpGateState carries
    its OWN separate `daily_loss_kill_switch_tripped` column — a second,
    entirely disconnected copy of the same concept fixed on
    ScalpCapitalLedger last session. entry.py's early gate check
    (`if gate.daily_loss_kill_switch_tripped: skip`) reads THIS copy, and
    /kill sets it — but nothing ever cleared it, so one manual /kill call
    (or the field simply never having been reset since it was added)
    permanently blocks every future entry, even after re-arming, with no
    way to see why short of reading the DB directly. Confirmed live: a
    fresh deploy came up with `daily_loss_kill_switch_tripped=True` on the
    gate while the ledger's own copy was correctly `False` — the two had
    drifted. Applying the exact same lazy reset-on-date-change fix here:
    the field's own `_tripped_date` already tells us which day it was
    tripped on, so no new column is needed — if that date isn't today,
    clear it."""
    if not gate.daily_loss_kill_switch_tripped:
        return
    today = ist_today_str()
    if gate.daily_loss_kill_switch_tripped_date == today:
        return
    prev_date = gate.daily_loss_kill_switch_tripped_date
    gate.daily_loss_kill_switch_tripped = False
    gate.daily_loss_kill_switch_tripped_date = None
    db.commit()
    logger.info(
        "gate: lazy daily reset applied to gate.daily_loss_kill_switch_tripped "
        "(was tripped on %s, today is %s)",
        prev_date, today,
    )


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


# ── Routes ────────────────────────────────────────────────────────────────────
_MS_INFO_CACHE: dict = {}


def _structure_engine_info() -> dict:
    """group403: which market-structure engine this service vendors (version + code fingerprint), for /health. Computed once; never raises."""
    if not _MS_INFO_CACHE:
        try:
            from stockky_ms.info import engine_info
            info = engine_info()
            info.pop("params_hash", None)          # this service never overrides the engine's params, so a hash here would only mislead
            _MS_INFO_CACHE.update(info)
        except Exception as e:  # noqa: BLE001 - package not vendored in this image
            _MS_INFO_CACHE.update({"error": str(e)[:120]})
    return dict(_MS_INFO_CACHE)


@app.get("/health")
def health():
    return {"status": "ok", "service": "position-stocks-service", "structure_engine": _structure_engine_info()}


@app.get("/ops/db-latency")
def ops_db_latency():
    """round 675: Oracle latency of THIS service (same shape as real-trade-service and market-data-service /ops/db-latency): per-engine connect / execute
    count, avg, p50, p95, max, slow counts, the last slow statement, pool state. Read-only; a plain `def`, so FastAPI runs it in its threadpool."""
    try:
        import oracle_compat
        return oracle_compat.latency_snapshot()
    except Exception as e:  # noqa: BLE001
        return {"enabled": False, "error": str(e)[:160]}


@app.post("/auth/login")
def login(body: LoginRequest):
    """Same admin username/password as real-trade-service — verified against
    the SAME ADMIN_PASSWORD_HASH / ADMIN_USERNAME env vars. Generic 401 on
    any failure (wrong username, wrong password, or auth not configured on
    this deploy) so a caller can never distinguish which — avoids username
    enumeration, matches real-trade-service's /auth/login behavior."""
    try:
        ok = verify_admin_password(body.username, body.password)
    except AdminAuthError as e:
        logger.error("position-stocks: login attempted but auth not configured: %s", e)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    if not ok:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    token, expires_at = issue_session_token(body.username)
    logger.info("position-stocks-service: admin login (%s)", body.username)
    return {"token": token, "expires_at": expires_at}


@app.post("/auth/change-password")
def change_password(body: ChangePasswordRequest, admin: str = Depends(require_admin)):
    """group 460: change the admin password from the login page. Needs a valid session AND the current password. Stored as one DB row shared
    with position-stocks-service (auth/admin_override.py); OFF unless ADMIN_PASSWORD_CHANGE_ENABLED=true."""
    from auth import admin_override
    try:
        admin_override.change_password(admin, body.current_password, body.new_password, verify_admin_password)
    except admin_override.ChangeRejected as e:
        logger.warning("position-stocks: admin password change rejected (%s)", e.status)
        raise HTTPException(status_code=e.status, detail=e.message)
    logger.info("position-stocks-service: admin password changed (%s)", admin)
    return {"ok": True}


@app.post("/auth/logout")
def logout(admin: str = Depends(require_admin)):
    """Stateless JWT — there is no server-side session row to clear here
    (position-stocks-service doesn't persist an admin_authenticated gate
    flag the way real-trade-service does), so this just confirms the token
    was valid; the frontend drops it locally. The token remains technically
    valid until its short SESSION_IDLE_TIMEOUT_MINUTES expiry either way."""
    logger.info("position-stocks-service: admin logout (%s)", admin)
    return {"status": "logged_out"}


@app.get("/pipeline/status")
def pipeline_status_route():
    """ADDED (session48): live "what is the current/last cycle doing right
    now" snapshot — see pipeline_status.py's module docstring. No auth
    (matches every other GET read route in this file — see
    _trading_loop()'s docstring for why every read here is deliberately
    stateless/public)."""
    return pipeline_status.snapshot()


@app.get("/status")
def status(db: Session = Depends(get_db)):
    gate = _get_gate(db)
    # AUDIT ADD (this session): position-stocks-service has NO notification
    # channel at all (no Telegram/webhook — unlike real-trade-service's
    # notify_async, which posts a "closed=X sent=Y failed=Z — check
    # manually" message after its own EOD square-off). orders/eod_squareoff.py
    # marks eod_squareoff_fired_date as done for the day even when one or
    # more positions failed to flatten (E182: a possibly-transient failure
    # is first retried for 12 minutes after the sweep time; a permanent
    # rejection is not) — but with zero notification infra here, a failed
    # flatten had NO operator-facing signal beyond a server log line nobody
    # is watching. This computes the one fact the dashboard needs to make
    # that visible on its own: real, open, real-money positions still sitting
    # OPEN after the EOD sweep has already run for today.
    eod_stragglers = 0
    if gate.eod_squareoff_fired_date == ist_today_str() and ist_time_at_or_after(_EOD_SQUAREOFF_TIME):
        # BUG FIX (audit follow-up to session41b/42): this only counted
        # status="OPEN", missing EXIT_LEGS_REJECTED positions — exactly the
        # stuck-at-EOD case (circuit-limit / surveillance rejection on both
        # exit legs) that session41b introduced this status for. A position
        # stuck as EXIT_LEGS_REJECTED after the EOD sweep already ran is a
        # real, open, real-money position just like an OPEN straggler — it
        # was silently dropped from this dashboard-facing count.
        eod_stragglers = (
            db.query(ScalpPosition)
            .filter(ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED")))
            .count()
        )
    return {
        "armed": gate.is_armed,
        # AUDIT FIX (this session): every DateTime field below was returned
        # raw. tz_utils.py's own docstring is explicit that this must
        # always go through iso_utc() — a naive datetime read back from the
        # DB serializes with no UTC offset, so the browser parses it as
        # local time and every timestamp on the dashboard shows up wrong
        # by exactly +5:30 (IST). real-trade-service's main.py does this
        # correctly throughout; this service's main.py never adopted it
        # despite duplicating tz_utils.py verbatim.
        "armed_at": iso_utc(gate.armed_at),
        "service_enabled": gate.service_enabled,
        "auto_pilot_enabled": gate.auto_pilot_enabled,
        # session69: DB-backed runtime toggle for orders/eod_squareoff.py::
        # run_stagnation_exit — see POST /stagnation-exit/enable|disable.
        "stagnation_exit_enabled": gate.stagnation_exit_enabled,
        # this session: DB-backed runtime toggle for orders/breakeven.py::
        # run_breakeven_stop — see POST /breakeven-stop/enable|disable.
        "breakeven_stop_enabled": gate.breakeven_stop_enabled,
        "last_cycle_run_at": iso_utc(gate.last_cycle_run_at),
        "last_cycle_run_trigger": gate.last_cycle_run_trigger,
        "first_live_order_done": gate.first_live_order_done,
        "orders_placed_today": gate.orders_placed_today,
        # AUDIT FIX (this session — "check for any other remaining
        # issue/bug"): orders_placed_today was shown with no denominator
        # anywhere, unlike shared_order_budget (which correctly shows
        # used/budget). orders/entry.py has always enforced this service's
        # OWN daily cap (config.DAILY_ORDER_BUDGET, separate from the
        # cross-service shared_order_budget below) before every order —
        # once hit, new entries silently stop with reason
        # ORDER_BUDGET_EXHAUSTED in the candidate log, with nothing on the
        # main status card warning the operator it's approaching or has
        # hit that ceiling. Exposing the threshold, not just the count.
        "orders_placed_today_budget": config.DAILY_ORDER_BUDGET,
        "daily_loss_kill_switch": gate.daily_loss_kill_switch_tripped,
        "eod_squareoff_fired_date": gate.eod_squareoff_fired_date,
        "eod_squareoff_stragglers": eod_stragglers,
        "shared_order_budget": shared_order_budget.status(db),
        # AUDIT ADD (session60): every symbol either service currently
        # holds a claim on — surfaces the exact state that was invisible
        # before, which is what let the AEGISVOPAK double-buy go unnoticed
        # until Dhan itself rejected a mismatched SELL.
        "shared_symbol_lock": shared_symbol_lock.status(db),
        "circuit_breaker": circuit_breaker.status(),
        "ws": ws_client.ws_status(),
        "market_open": is_market_open_ist(),
        "risk_per_trade_pct": config.RISK_PER_TRADE_PCT,
        "risk_confirmed": config.RISK_PER_TRADE_PCT_CONFIRMED,
        # Read-only risk-config snapshot for the dashboard's Risk Configuration
        # card (mirrors Real Auto Trade's, but these knobs are env/config-driven
        # here, not a DB row an admin edits in-app — see config.py).
        "max_daily_loss_pct_of_pool": config.MAX_DAILY_LOSS_PCT_OF_POOL,
        "max_concurrent_scalp_positions": config.MAX_CONCURRENT_SCALP_POSITIONS,
        "scalp_pool_capital_share_pct": config.SCALP_POOL_CAPITAL_SHARE_PCT,
        # AUDIT ADD (this session): the frontend's pipeline dashboard needs
        # the actual live scan/quality-gate thresholds (screening/engine.py,
        # screening/quality_gate.py, config.py) to explain what Run Cycle /
        # Auto-Pilot are actually doing right now — hardcoding these numbers
        # into the frontend would silently drift from reality the next time
        # someone tunes an env var. Read-only, additive, no behavior change.
        "pipeline_config": {
            "scan_interval_s": _SCAN_INTERVAL_S,
            "windows": {
                "1m":  config.MIN_PCT_CHANGE_1M,
                "5m":  config.MIN_PCT_CHANGE_5M,
                "15m": config.MIN_PCT_CHANGE_15M,
                "60m": config.MIN_PCT_CHANGE_60M,
            },
            "min_avg_volume": config.MIN_AVG_VOLUME,
            "quality_gate_enabled": config.QUALITY_GATE_ENABLED,
            "quality_gate_top_n": config.QUALITY_GATE_TOP_N,
            "min_fundamental_score": config.MIN_FUNDAMENTAL_SCORE,
            "min_technical_score": config.MIN_TECHNICAL_SCORE,
            "min_market_cap_cr": config.MIN_MARKET_CAP_CR,
            "scalp_product_type": config.SCALP_PRODUCT_TYPE,
            # DECISION (session46): MIN_PREFERRED_SCALP_POSITIONS wired up —
            # see config.py's decision note for exact semantics (widens
            # candidate breadth only, never lowers quality_gate's bar).
            "min_preferred_scalp_positions": config.MIN_PREFERRED_SCALP_POSITIONS,
            "min_preferred_threshold_relax_pct": config.MIN_PREFERRED_THRESHOLD_RELAX_PCT,
            "min_preferred_extra_top_n": config.MIN_PREFERRED_EXTRA_TOP_N,
            # AUDIT ADD (this session — high/low & price-awareness fix):
            # surface the new hard range gate and same-symbol re-entry
            # cooldown so the dashboard can explain "why didn't it buy" /
            # "why didn't it re-buy" the same way it already explains the
            # quality-gate floor above.
            "max_entry_range_position": config.MAX_ENTRY_RANGE_POSITION,
            "symbol_reentry_cooldown_minutes": config.SYMBOL_REENTRY_COOLDOWN_MINUTES,
            "symbol_reentry_min_pullback_pct": config.SYMBOL_REENTRY_MIN_PULLBACK_PCT,
            # 2026-10-02 loss-day fix gates (see screening/trade_gates.py)
            "market_gate_enabled": config.MARKET_GATE_ENABLED,
            "market_gate_min_nifty_change_pct": config.MARKET_GATE_MIN_NIFTY_CHANGE_PCT,
            "market_gate_prev_close_enabled": config.MARKET_GATE_PREV_CLOSE_ENABLED,
            "market_gate_min_nifty_prev_close_pct": config.MARKET_GATE_MIN_NIFTY_PREV_CLOSE_PCT,
            "loss_brake_enabled": config.LOSS_BRAKE_ENABLED,
            "loss_brake_max_consecutive_losses": config.LOSS_BRAKE_MAX_CONSECUTIVE_LOSSES,
            "loss_brake_cooldown_minutes": config.LOSS_BRAKE_COOLDOWN_MINUTES,
            "loss_brake_daily_pct_of_pool": config.LOSS_BRAKE_DAILY_PCT_OF_POOL,
            "symbol_block_after_loss_today": config.SYMBOL_BLOCK_AFTER_LOSS_TODAY,
            "adaptive_bar_atr_enabled": config.ADAPTIVE_BAR_ATR_ENABLED,
            "adaptive_bar_stop_range_pct": [config.ADAPTIVE_BAR_STOP_MIN_PCT, config.ADAPTIVE_BAR_STOP_MAX_PCT],
            "adaptive_bar_target_rr": config.ADAPTIVE_BAR_TARGET_RR,
            # session69: tuning knobs for the stagnation-exit toggle above —
            # the on/off switch is DB-backed (gate.stagnation_exit_enabled),
            # these two stay config/env-only, same as the range-gate knobs.
            "stagnation_exit_minutes": config.STAGNATION_EXIT_MINUTES,
            "stagnation_exit_band_pct": config.STAGNATION_EXIT_BAND_PCT,
            # this session: read-only display of the breakeven-stop
            # trigger fraction (orders/adaptive.py's BREAKEVEN_FRAC — 40%
            # of target by default). The on/off switch itself is the
            # top-level breakeven_stop_enabled field above (DB-backed
            # toggle); this one number stays a code constant, same as
            # stagnation's two knobs just above.
            "breakeven_frac": adaptive.BREAKEVEN_FRAC,
        },
    }


@app.post("/arm")
def arm(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    gate = _get_gate(db)
    if gate.is_armed:
        return {"status": "already_armed"}
    gate.is_armed = True
    gate.armed_at = datetime.now(timezone.utc)
    db.commit()
    logger.warning("position-stocks-service: ARMED — real orders enabled")
    return {"status": "armed"}


@app.post("/disarm")
def disarm(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    gate = _get_gate(db)
    gate.is_armed = False
    db.commit()
    logger.warning("position-stocks-service: DISARMED")
    return {"status": "disarmed"}


class CloseAllRequest(BaseModel):
    confirm: str = ""   # must be "CLOSE ALL" (typed in the dashboard dialog)


# ── Approve-first mode (group 469) ──────────────────────────────────────────────────────────────────────────────────────────
# Off unless APPROVE_FIRST_N > 0. While on, automatic entries wait for your approval after a gate-settings change (orders/approve_first.py).
@app.get("/approvals")
async def approvals_status(admin: str = Depends(require_admin)):
    from orders import approve_first as _af
    return _af.status()


@app.post("/approvals/reset")
async def approvals_reset(admin: str = Depends(require_admin)):
    """Start a fresh round of APPROVE_FIRST_N approvals now (as if the settings had just changed)."""
    from orders import approve_first as _af
    return _af.do_reset()


@app.post("/approvals/{symbol}/approve")
async def approvals_approve(symbol: str, admin: str = Depends(require_admin)):
    from orders import approve_first as _af
    res = _af.do_approve(symbol)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=f"{symbol.upper()} is not waiting for approval")
    return res


@app.post("/approvals/{symbol}/reject")
async def approvals_reject(symbol: str, admin: str = Depends(require_admin)):
    from orders import approve_first as _af
    res = _af.do_reject(symbol)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=f"{symbol.upper()} is not waiting for approval")
    return res


@app.post("/close-all")
async def close_all_and_disarm(body: CloseAllRequest = CloseAllRequest(), admin: str = Depends(require_admin),
                               db: Session = Depends(get_db)):
    """EMERGENCY CLOSE ALL (group 466): disarm, then flatten every open scalp position through close_position_now.

    Confirm-gated: the body must carry confirm="CLOSE ALL", otherwise 400 and nothing happens. Disarms FIRST and stays disarmed
    even if the sweep fails. Waits for the background cycle lock (CLOSE_ALL_LOCK_WAIT_S) so an in-flight entry cannot slip in;
    if it is still busy the sweep runs anyway, twice, and merges the passes. The sweep runs on a worker thread (broker I/O).
    Positions already flat or with a SELL working are skipped, never double-sold. Always allowed regardless of armed state."""
    from orders import close_all as _ca
    if not _ca.confirm_ok(body.confirm):
        raise HTTPException(status_code=400, detail=f'Confirmation missing - send confirm="{_ca.CONFIRM_PHRASE}".')
    was_armed = await asyncio.to_thread(_ca.disarm, db, _get_gate)
    logger.warning("position-stocks-service: CLOSE ALL by %s (was_armed=%s)", admin, was_armed)

    try:
        wait_s = max(0.0, float(os.environ.get("CLOSE_ALL_LOCK_WAIT_S", "20") or 20))
    except ValueError:
        wait_s = 20.0
    got_lock = False
    try:
        await asyncio.wait_for(_cycle_lock.acquire(), timeout=wait_s)
        got_lock = True
    except asyncio.TimeoutError:
        logger.warning("position-stocks-service: close-all could not get the cycle lock in %.0fs - sweeping anyway", wait_s)
    try:
        first = await asyncio.to_thread(_ca.sweep, db)
        result = first
        if not got_lock:
            await asyncio.sleep(1.5)
            second = await asyncio.to_thread(_ca.sweep, db)
            result = _ca.merge(first, second)
    finally:
        if got_lock:
            _cycle_lock.release()

    text = _ca.summary(result)
    _ca.notify(admin, f"disarmed (was_armed={was_armed}); {text}")
    logger.warning("position-stocks-service: CLOSE ALL done - %s", text)
    return {
        "ok": not result.get("failed"),
        "disarmed": True,
        "was_armed": was_armed,
        "lock_busy": not got_lock,
        "found": result.get("found", 0),
        "sent": result.get("sent", 0),
        "symbols": result.get("symbols", []),
        "failed": result.get("failed", []),
        "summary": f"position-stocks disarmed; {text}",
    }


@app.post("/service/enable")
def service_enable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Re-enable the whole module (screening + entries). Independent of
    is_armed — this only controls whether the module runs at all, not
    whether it's allowed to place real orders once running."""
    gate = _get_gate(db)
    gate.service_enabled = True
    db.commit()
    logger.warning("position-stocks-service: module ENABLED (service_enabled=true)")
    return {"status": "enabled"}


@app.post("/service/disable")
def service_disable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Pause the whole module (screening + entries stop). Exit
    reconciliation and the EOD square-off sweep keep running regardless —
    open real-money positions are never left unmanaged just because the
    module is toggled off (tracking doc §3.7: "no exceptions")."""
    gate = _get_gate(db)
    gate.service_enabled = False
    db.commit()
    logger.warning("position-stocks-service: module DISABLED (service_enabled=false) — "
                    "reconciliation + EOD squareoff still active")
    return {"status": "disabled"}


@app.post("/autopilot/enable")
def autopilot_enable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Resume automatic entries each cycle. Screening keeps running either
    way once armed+service_enabled+market-open — this only controls
    whether the loop acts on what it finds."""
    gate = _get_gate(db)
    gate.auto_pilot_enabled = True
    db.commit()
    logger.warning("position-stocks-service: AUTO-PILOT ENABLED")
    return {"status": "auto_pilot_enabled"}


@app.post("/autopilot/disable")
def autopilot_disable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Stop automatic entries. Screening/candidates keep updating live so
    you can watch what the engine would do without it acting — use
    POST /cycle/run for a one-off manual push while auto-pilot is off."""
    gate = _get_gate(db)
    gate.auto_pilot_enabled = False
    db.commit()
    logger.warning("position-stocks-service: AUTO-PILOT DISABLED — screening still live")
    return {"status": "auto_pilot_disabled"}


@app.post("/stagnation-exit/enable")
def stagnation_exit_enable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """session69: turn on orders/eod_squareoff.py::run_stagnation_exit —
    a position that hasn't moved meaningfully (config.STAGNATION_EXIT_
    BAND_PCT) after config.STAGNATION_EXIT_MINUTES gets closed early
    instead of waiting for the 15:00 EOD sweep, freeing its capital/slot
    for a better candidate the same session. DB-backed (gate row), so this
    takes effect on the next fast-reconcile tick — no restart needed."""
    gate = _get_gate(db)
    gate.stagnation_exit_enabled = True
    db.commit()
    logger.warning(
        "position-stocks-service: STAGNATION-EXIT ENABLED (%.0fm / ±%.2f%%)",
        config.STAGNATION_EXIT_MINUTES, config.STAGNATION_EXIT_BAND_PCT,
    )
    return {"status": "stagnation_exit_enabled"}


@app.post("/stagnation-exit/disable")
def stagnation_exit_disable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """session69: turn off the stagnation early-exit — flat positions go
    back to waiting for target/stop or the 15:00 EOD sweep only."""
    gate = _get_gate(db)
    gate.stagnation_exit_enabled = False
    db.commit()
    logger.warning("position-stocks-service: STAGNATION-EXIT DISABLED")
    return {"status": "stagnation_exit_disabled"}


@app.post("/breakeven-stop/enable")
def breakeven_stop_enable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """this session ("breakeven stop is dead code — fix it"): turn on
    orders/breakeven.py::run_breakeven_stop — once an OPEN position's
    unrealized gain crosses its recorded breakeven_trigger_pct (40% of
    target by default, see orders/adaptive.py's BREAKEVEN_FRAC), its
    STOP_LOSS_LEG is moved to entry_price so a subsequent reversal gives
    back at most a wash instead of the full loss/gain swing. DB-backed
    (gate row), so this takes effect on the next fast-reconcile tick — no
    restart needed. Off by default — this modifies a live stop-loss order
    on a real position, so it should only start firing once explicitly
    turned on here."""
    gate = _get_gate(db)
    gate.breakeven_stop_enabled = True
    db.commit()
    logger.warning(
        "position-stocks-service: BREAKEVEN-STOP ENABLED (trigger=%.0f%% of target)",
        adaptive.BREAKEVEN_FRAC * 100,
    )
    return {"status": "breakeven_stop_enabled"}


@app.post("/breakeven-stop/disable")
def breakeven_stop_disable(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Turn off the breakeven-stop management — stops stay exactly where
    orders/entry.py originally placed them for the rest of each position's
    life (target/stop/EOD/stagnation-exit logic is entirely unaffected
    either way)."""
    gate = _get_gate(db)
    gate.breakeven_stop_enabled = False
    db.commit()
    logger.warning("position-stocks-service: BREAKEVEN-STOP DISABLED")
    return {"status": "breakeven_stop_disabled"}


@app.post("/cycle/run")
async def cycle_run(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Force one scan+entry cycle right now, bypassing the 10s timer and
    auto_pilot_enabled (still requires is_armed + service_enabled — a
    paused/disarmed service won't fire a manual cycle either, same
    reasoning as the background loop). Takes the same lock the background
    loop uses so the two can never run concurrently and double-enter."""
    gate = _get_gate(db)
    if not gate.service_enabled:
        raise HTTPException(status_code=400, detail="Module is disabled (service_enabled=false) — enable it first.")
    if not gate.is_armed:
        raise HTTPException(status_code=400, detail="Service is not armed — arm it first.")

    if _cycle_lock.locked():
        raise HTTPException(status_code=409, detail="A cycle is already running — try again shortly.")

    async with _cycle_lock:
        summary = await _run_cycle(db, trigger="MANUAL")
    return {"status": "ok", **summary}


@app.post("/kill")
def kill(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Manual kill switch: disarm + trip daily loss kill switch."""
    gate = _get_gate(db)
    gate.is_armed = False
    gate.daily_loss_kill_switch_tripped = True
    gate.daily_loss_kill_switch_tripped_date = ist_today_str()
    db.commit()
    logger.warning("position-stocks-service: MANUAL KILL SWITCH ACTIVATED")
    return {"status": "killed"}


@app.get("/positions")
def positions(db: Session = Depends(get_db)):
    """Open + recent scalp positions. Includes exit_price (added session 6)
    so the dashboard can show buy price vs. sell price side by side, not
    just the realized P&L that was derived from them.

    AUDIT FIX (session60): this endpoint had no current_price/unrealized
    P&L/target-distance fields at all — real-trade-service's own
    /positions/{mode} has carried this since an earlier session (see its
    `_live_prices` + pnl_pct/stop_distance_pct/target_distance_pct block),
    but this service's Positions tab was never given the equivalent, so a
    user watching an OPEN scalp position here saw entry price, target and
    stop as static numbers with no way to tell how close either was to
    being hit or what the position was worth right now. Mirrors
    real-trade-service's pattern but sources the live price from this
    service's own Angel One tick feed (ws_client.get_last_ltp) rather than
    market_feed.feed.get_quotes — this service was never wired to that
    module and has always used ws_client for its own live prices (see
    manual_buy() above). Best-effort only: a symbol this service's feed
    hasn't ticked yet just shows current_price=None / unrealized_pnl=None,
    exactly like real-trade-service's '—' fallback — never raises, never
    blocks the endpoint."""
    rows = db.query(ScalpPosition).order_by(ScalpPosition.opened_at.desc()).limit(50).all()
    out = []
    for r in rows:
        ltp = None
        # BUG FIX (this session): EXIT_LEGS_REJECTED is real, live exposure
        # too (shares held, no working target/stop — see _count_open_
        # positions in orders/entry.py, which already counts it as an open
        # slot) — it was excluded from live-price lookup here, so the
        # frontend's now-corrected "open positions" bucket had no current
        # price/unrealized P&L for exactly the rows that most need it.
        if r.status in ("OPEN", "EXIT_LEGS_REJECTED"):
            try:
                ltp = ws_client.get_last_ltp(r.symbol)
            except Exception as e:
                logger.warning("positions: live LTP lookup failed for %s (display-only, non-fatal): %s", r.symbol, e)
                ltp = None
            if not ltp or ltp <= 0:
                ltp = None

        unrealized_pnl = None
        unrealized_pnl_pct = None
        current_amount = None
        target_distance_pct = None
        stop_distance_pct = None
        # AUDIT FIX (2026-09-19, overnight-carry display gap): for a
        # position carried overnight (overnight_converted_to_cnc=True),
        # r.target_price/r.stop_price are the ORIGINAL intraday bracket
        # legs, which were cancelled the moment the position converted to
        # CNC (see eod_squareoff.py's carry path) — they no longer exist
        # at the broker and no longer protect anything. The real
        # protective level is a plain STOP_LOSS_MARKET order computed as
        # entry_price * (1 - OVERNIGHT_STOP_LOSS_PCT/100). Without this,
        # the dashboard silently showed a dead target/stop pair (and a
        # target_distance_pct against a target leg that will never fill)
        # for every carried position — exactly the numbers an operator
        # would check before market open.
        overnight_stop_price = None
        if r.overnight_converted_to_cnc:
            stop_pct = getattr(config, "OVERNIGHT_STOP_LOSS_PCT", 4.0)
            if stop_pct > 0 and r.entry_price:
                overnight_stop_price = round(r.entry_price * (1 - stop_pct / 100.0), 2)
        if ltp is not None and r.entry_price:
            from orders import side as _side
            unrealized_pnl = round(_side.pnl(r, r.entry_price, ltp, r.quantity), 2)
            unrealized_pnl_pct = round(_side.pnl_pct(r, r.entry_price, ltp), 2)
            current_amount = round(ltp * r.quantity, 2)
            if r.overnight_converted_to_cnc:
                # No live target leg anymore (bracket cancelled at
                # conversion) — never show a distance-to-target that
                # implies one still exists.
                target_distance_pct = None
                if overnight_stop_price:
                    stop_distance_pct = round((ltp - overnight_stop_price) / ltp * 100.0, 2)
            else:
                if r.target_price:
                    target_distance_pct = round((r.target_price - ltp) / ltp * 100.0, 2)
                if r.stop_price:
                    stop_distance_pct = round((ltp - r.stop_price) / ltp * 100.0, 2)

        out.append({
            "id": r.id,
            "symbol": r.symbol,
            "status": r.status,
            "window_source": r.window_source,
            "side": _row_side(r),                                                     # E99: LONG | SHORT (legacy NULL reads as LONG)
            "structure": _structure_view(getattr(r, "structure_json", None)),   # group354
            "order_flow": (__import__("orders.order_flow", fromlist=["parse"]).parse(getattr(r, "flow_json", None)) or None),   # group427
            "setup": _row_setup(r),                                                   # E272: the setup stamp (entry reason), else null
            "entry_price": r.entry_price,
            "exit_price": r.exit_price,
            "quantity": r.quantity,
            "target_price": r.target_price,
            "stop_price": r.stop_price,
            "adaptive_target_pct": r.adaptive_target_pct,
            "adaptive_stop_pct": r.adaptive_stop_pct,
            # this session: expose the breakeven-stop bookkeeping so the
            # dashboard can show whether/where this position's stop will
            # move (or already moved) — see orders/breakeven.py.
            "breakeven_trigger_pct": r.breakeven_trigger_pct,
            "stop_moved_to_breakeven": r.stop_moved_to_breakeven,
            "max_price_seen": r.max_price_seen,
            "min_price_seen": r.min_price_seen,
            **excursion.excursion_pcts(r),
            "realized_pnl": r.realized_pnl,
            "realized_pnl_pct": r.realized_pnl_pct,
            # Live, OPEN-position-only fields (None for closed rows/rows
            # with no tick yet — same fail-open convention as real-trade-service)
            "current_price": ltp,
            "current_amount": current_amount,
            "unrealized_pnl": unrealized_pnl,
            "unrealized_pnl_pct": unrealized_pnl_pct,
            "target_distance_pct": target_distance_pct,
            "stop_distance_pct": stop_distance_pct,
            "opened_at": iso_utc(r.opened_at),
            "closed_at": iso_utc(r.closed_at),
            "is_first_live_order": r.is_first_live_order,
            "dhan_super_order_id": r.dhan_super_order_id,
            "dhan_entry_order_id": r.dhan_entry_order_id,
            "dhan_exit_order_id": r.dhan_exit_order_id,
            # AUDIT ADD (2026-09-19): overnight-carry visibility — see the
            # comment above where overnight_stop_price is computed.
            "overnight_converted_to_cnc": r.overnight_converted_to_cnc,
            "overnight_stop_order_id": r.overnight_stop_order_id,
            "overnight_stop_price": overnight_stop_price,
            # this session: same reasoning as /trades/history's error_message
            # field — "<STATUS>_PENDING_RECONCILE..." means not yet resolved.
            "error_message": r.error_message,
        })
    return out


@app.get("/windows/health")
def windows_health(days: int = 0, db: Session = Depends(get_db)):
    """group336: per scan window (1m/5m/15m/60m) settled trades, win rate, net P&L and whether the losing-window auto-disable has it paused
    right now. `days` = look-back (default WINDOW_AUTODISABLE_DAYS). Read-only."""
    days = max(1, min(int(days or config.WINDOW_AUTODISABLE_DAYS), 30))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.query(ScalpPosition).filter(ScalpPosition.opened_at >= cutoff.replace(tzinfo=None)).all()
    return {"days": days, "enabled": config.WINDOW_AUTODISABLE_ENABLED,
            "rule": {"min_trades": config.WINDOW_AUTODISABLE_MIN_TRADES, "max_win_rate_pct": config.WINDOW_AUTODISABLE_MAX_WIN_RATE_PCT,
                     "min_net_loss_avg_trades": config.WINDOW_AUTODISABLE_MIN_NET_LOSS_AVG_TRADES,
                     "lookback_days_used_for_pausing": config.WINDOW_AUTODISABLE_DAYS},
            "windows": window_health.evaluate(rows)}


@app.get("/tuning/stop-target")
def tuning_stop_target(days: int = 14, db: Session = Depends(get_db)):
    """group336: ADVICE ONLY - stop / target width suggested by the real excursions of closed trades (nothing is applied). `days` 1-30."""
    days = max(1, min(int(days), 30))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.query(ScalpPosition).filter(ScalpPosition.opened_at >= cutoff.replace(tzinfo=None)).all()
    return {"days": days, **window_health.suggest(rows)}


@app.get("/calendar/today")
def calendar_today():
    """group336: what kind of session today is (weekly / monthly expiry, pre-holiday, Friday) and the entry rules that follow from it."""
    ctx = calendar_gate.context()
    return {**ctx, "enabled": config.CALENDAR_RULES_ENABLED, "entry_blocked_now": calendar_gate.entry_block_reason(),
            "size_mult": calendar_gate.size_mult()}


@app.get("/trades/breakdown")
def trades_breakdown(days: int = 3, db: Session = Depends(get_db)):
    """Read-only (group 167): closed trades grouped by entry time (30-min IST bucket), scan window
    and exit status, with win rate, P&L and average max gain / drawdown per group. Covers the
    last `days` days (1-30; trade rows are only retained for TRADE_HISTORY_RETENTION_DAYS)."""
    days = max(1, min(int(days), 30))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = [r for r in db.query(ScalpPosition).filter(ScalpPosition.opened_at >= cutoff.replace(tzinfo=None)).all()]
    return {"days": days, **review_stats.breakdown(rows)}


_order_ws_listener = None


@app.get("/orders/ws-status")
def order_ws_status():
    """group280 (plan C1): state of the read-only Dhan order-update WebSocket (off unless DHAN_ORDER_WS_ENABLED=1)."""
    from execution import order_ws
    if _order_ws_listener is None:
        return {"enabled": bool(config.DHAN_ORDER_WS_ENABLED), "running": False, "orders_tracked": len(order_ws.store)}
    return {"enabled": True, "running": True, **_order_ws_listener.status(), "recent": order_ws.store.recent(10)}


@app.get("/orders/events/{order_id}")
def order_events(order_id: str):
    """group280: the latest pushed state and the last transitions of one Dhan order id, or 404 when none was seen."""
    from execution import order_ws
    ev = order_ws.store.latest(order_id)
    if ev is None:
        raise HTTPException(status_code=404, detail="no order-update event seen for this order id")
    return {"latest": ev, "history": order_ws.store.history(order_id)}


@app.get("/orders/ws-compare")
def order_ws_compare(db: Session = Depends(get_db)):
    """group288: read-only. Compares the pushed order events with today's Dhan order book (status, side, filled qty,
    average price, symbol) and says whether RECONCILE_USE_ORDER_EVENTS=1 is reasonable. Changes nothing."""
    from execution import order_ws
    if not config.DHAN_ORDER_WS_ENABLED or _order_ws_listener is None:
        return {"available": False, "reason": "DHAN_ORDER_WS_ENABLED is not 1 (listener not running)"}
    try:
        book = dhan_client.get_order_list(db) or []
    except Exception as e:  # noqa: BLE001
        return {"available": False, "reason": f"order book fetch failed: {type(e).__name__}: {str(e)[:120]}"}
    return {"available": True, "connected": bool(_order_ws_listener.state.get("connected")), "book_orders": len(book),
            **order_ws.compare_with_order_book(book)}


@app.get("/trades/report")
def trades_report(days: int = 1, db: Session = Depends(get_db)):
    """Read-only (group 280, plan Phase B): expectancy and win rate by exit reason, exit hour, entry hour and scan
    window, NET of estimated charges, with average entry slippage vs the signal price. days=1 is the daily report
    (rows are only retained for TRADE_HISTORY_RETENTION_DAYS; 1-30)."""
    from orders import trade_report
    days = max(1, min(int(days), 30))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.query(ScalpPosition).filter(ScalpPosition.opened_at >= cutoff.replace(tzinfo=None)).all()
    return {"days": days, **trade_report.report(rows)}


@app.get("/review-fixes/status", dependencies=[Depends(require_admin)])
def review_fixes_status(db: Session = Depends(get_db)):
    """group479 (read-only): the effective settings of the loss-review guards (14:00 cut-off, whole-day stop-out pause, minimum shares, opening-range input),
    today's losing stop-outs and whether the pause is in force. Use it on the VM to confirm the new defaults really are live. No trading change."""
    from orders import stopout_guard, orb_shadow, trade_odds, reconcile as _rc_over
    return {
        "stop_overshoot": _rc_over.overshoot_stats(),
        "trade_odds_mode": config.TRADE_ODDS_MODE,
        "trade_odds_counters": trade_odds.stats(),
        "entry_cutoff_ist": config.SCALP_ENTRY_CUTOFF_IST,
        "entry_min_qty": config.ENTRY_MIN_QTY,
        "entry_min_qty_mode": getattr(config, "ENTRY_MIN_QTY_MODE", "cost"),
        "entry_min_reward_risk": config.ENTRY_MIN_REWARD_RISK,
        "stopout_guard": stopout_guard.status(db),
        "orb_mode": config.ORB_MODE,
        "orb_bar_range_enabled": config.ORB_BAR_RANGE_ENABLED,
        "orb_counters": orb_shadow.stats(),                  # E273 round 8: bar_ranges = ranges built from the recorded bars, ranges = quote-window fallbacks, no_range = records without a range
        "loss_brake_enabled": config.LOSS_BRAKE_ENABLED,
        "opening_pause_stopouts": config.OPENING_PAUSE_STOPOUTS,
        "stagnation_exit_minutes": config.STAGNATION_EXIT_MINUTES,
        "use_super_order": config.USE_SUPER_ORDER,
    }


def _row_exit_rule(r):
    """E231: flow_json["exit_rule"] stamped by run_stagnation_exit, or None (other exits, rows closed before E231, unreadable JSON)."""
    try:
        import json as _json
        d = _json.loads(getattr(r, "flow_json", None) or "{}")
        v = d.get("exit_rule") if isinstance(d, dict) else None
        return v if v in ("flat_band", "no_followthrough") else None
    except Exception:  # noqa: BLE001
        return None


def _row_tape(r):
    """E271: (entry tape verdict, list of tape exit moves) from flow_json, for the trade history; (None, None) when absent or unreadable. Never raises."""
    try:
        import json as _json
        d = _json.loads(getattr(r, "flow_json", None) or "{}")
        if not isinstance(d, dict):
            return None, None
        t, x = d.get("tape"), d.get("tape_exit")
        return (t if isinstance(t, dict) else None), (x if isinstance(x, list) and x else None)
    except Exception:  # noqa: BLE001
        return None, None


def _row_setup(r):
    """E272: the setup stamp of one trade (flow_json["setup"]: id, trigger, confirmations, penalties, size multiplier, slot, side) for the Entry reason
    column; None when the trade carries no stamp (opened before E272) or the JSON is unreadable. Never raises."""
    try:
        from orders import setup_stamp as _stamp
        st = _stamp.read(getattr(r, "flow_json", None))
        if not st:
            return None
        conf, pen = st.get("confirmations"), st.get("penalties")
        return {"id": st.get("id"), "trigger": st.get("trigger") or "", "confirmations": list(conf)[:10] if isinstance(conf, list) else [],
                "penalties": dict(pen) if isinstance(pen, dict) else {}, "size_mult": st.get("size_mult"), "slot": st.get("slot") or "later",
                "side": st.get("side") or "LONG"}
    except Exception:  # noqa: BLE001
        return None


def _row_charges(r):
    """E215: estimated round-trip charges of one settled trade, from the same formula the charges ledger books
    (charges_ledger.charges_for_trade), so the Trades CSV column matches /charges/trades. None when the row is not
    settled or has no usable prices/quantity; never raises."""
    try:
        if not charges_ledger._bookable(r):
            return None
        short = str(getattr(r, "side", "") or "").strip().upper() == "SHORT"
        return round(charges_ledger.charges_for_trade(r.entry_price, r.exit_price, r.quantity, short=short)["total"], 2)
    except Exception:
        return None


@app.get("/trades/history")
def trades_history(
    db: Session = Depends(get_db),
    limit: int = 200,
    status_filter: Optional[str] = None,
    range: Optional[str] = None,
):
    """Full trade ledger — every closed (and currently open) scalp position,
    with buy price, sell price, and P&L per trade, plus summary stats
    (win rate, total P&L, best/worst trade) for a proper track-record view.
    `status_filter` optionally narrows to one status (e.g. "TARGET_HIT").

    `range` (this session): "today" | "3d" | None(all — capped at whatever
    orders/reconcile.py::run_retention_cleanup() has retained, currently
    config.TRADE_HISTORY_RETENTION_DAYS days, so "all" is never more than
    a few days deep anyway). Filters on each row's own closed_at (IST
    calendar date for "today"), falling back to opened_at for OPEN rows /
    the rare closed row with no closed_at — same fallback convention the
    frontend's own closedToday filter already uses."""
    q = db.query(ScalpPosition).order_by(ScalpPosition.opened_at.desc())
    if status_filter:
        q = q.filter_by(status=status_filter.upper())
    rows = q.limit(max(1, min(limit, 1000))).all()

    if range in ("today", "3d"):
        cutoff = (
            _ist_midnight_today_utc() if range == "today"
            else datetime.now(timezone.utc) - timedelta(days=3)
        )
        rows = [
            r for r in rows
            if (ts := as_aware(r.closed_at or r.opened_at)) is not None and ts >= cutoff
        ]

    # 2026-10-06 (group207, item 12): classification lives in orders/trade_stats.py. Only SETTLED trades
    # (real exit price) count towards trades / win rate / P&L; breakevens are no longer losses, and rows
    # still waiting for their fill price (pending_reconcile) or in ERROR are counted apart, not as 0-rupee
    # losses. Entry orders Dhan rejected (group192) stay separate as rejected_entries.
    stats = trade_stats.summarize(rows)
    best, worst = stats["best"], stats["worst"]

    return {
        "summary": {
            "total_trades": stats["total_trades"],
            "rejected_entries": stats["rejected_entries"],
            "wins": stats["wins"],
            "losses": stats["losses"],
            "breakeven": stats["breakeven"],
            "pending_reconcile": stats["pending_reconcile"],
            "error_trades": stats["error_trades"],
            "win_rate_pct": stats["win_rate_pct"],
            "total_pnl": stats["total_pnl"],
            # AUDIT FIX: best/worst trade dict was missing opened_at, making
            # it impossible to correlate the dashboard's "best trade" entry
            # with an entry in the trades list without a manual search.
            "best_trade": {"symbol": best.symbol, "pnl": best.realized_pnl, "opened_at": iso_utc(best.opened_at)} if best else None,
            "worst_trade": {"symbol": worst.symbol, "pnl": worst.realized_pnl, "opened_at": iso_utc(worst.opened_at)} if worst else None,
        },
        "trades": [
            {
                "id": r.id,
                "symbol": r.symbol,
                "status": r.status,
                "window_source": r.window_source,
                "side": _row_side(r),   # E99
                "entry_price": r.entry_price,
                "exit_price": r.exit_price,
                "quantity": r.quantity,
                "realized_pnl": r.realized_pnl,
                "charges": _row_charges(r),   # E215: round-trip charges of a settled trade (same formula as the charges ledger), else null
                "realized_pnl_pct": r.realized_pnl_pct,
                "max_price_seen": r.max_price_seen,
                "min_price_seen": r.min_price_seen,
                **excursion.excursion_pcts(r),
                # group395: the levels the trade was opened with, so a ledger export can be judged against its own stop (scripts/opening_replay.py).
                # adaptive_stop_pct / adaptive_target_pct are the ORIGINAL distances (never rewritten after entry). stop_price / target_price are the
                # values last stored: breakeven, trailing and reconcile can move stop_price, and stop_moved_to_breakeven is also set by the trailing stop.
                # stop_basis says whether the stop came from live bars, the 09:10 opening plan or the legacy path (null on rows opened before group 395).
                "stop_price": r.stop_price,
                "target_price": r.target_price,
                "adaptive_stop_pct": r.adaptive_stop_pct,
                "adaptive_target_pct": r.adaptive_target_pct,
                "breakeven_trigger_pct": r.breakeven_trigger_pct,
                "stop_moved_to_breakeven": r.stop_moved_to_breakeven,
                "signal_price": r.signal_price,
                "stop_basis": r.stop_basis,
                "exit_rule": _row_exit_rule(r),   # E231: which stagnation rule closed it (flat_band | no_followthrough), else null
                "tape": _row_tape(r)[0],          # E271: the order-flow tape verdict seen at entry (record only), else null
                "tape_exit": _row_tape(r)[1],     # E271: the stop / target moves the tape made while the trade was open, else null
                "setup": _row_setup(r),           # E272: the rule that took the trade (setup stamp), else null for a trade opened before the stamp
                "opened_at": iso_utc(r.opened_at),
                "closed_at": iso_utc(r.closed_at),
                "dhan_super_order_id": r.dhan_super_order_id,
                "dhan_entry_order_id": r.dhan_entry_order_id,
                "dhan_exit_order_id": r.dhan_exit_order_id,
                # this session: exposed so a "_PENDING_RECONCILE" sentinel
                # here is visible from the API — reconcile.py clears this to
                # None once it successfully backfills the real fill price/
                # P&L (see _reconcile_eod_pending); if it still reads
                # "<STATUS>_PENDING_RECONCILE..." the row is stuck, not
                # genuinely resolved, regardless of what exit_price shows.
                "error_message": r.error_message,
            }
            for r in rows
        ],
    }


@app.get("/charges/cumulative")
def charges_cumulative(days: int = 14, db: Session = Depends(get_db)):
    """2026-10-08 (group 258): brokerage and total charges since the first booked trade (scalp_charges_ledger,
    which the 3-day trade-history retention never purges), plus the last `days` days one by one."""
    return charges_ledger.cumulative(db, recent_days=days)


@app.get("/charges/trades")
def charges_trades(day: Optional[str] = None, limit: int = 200, db: Session = Depends(get_db)):
    """2026-10-09 (group 263): per-trade charges (full split + gross / net P&L) of one IST day (default today) from the
    stored ledger rows - the Charges tab's "Per trade charges" list; survives the 3-day trade-history retention."""
    return charges_ledger.trades(db, day=day, limit=limit)


@app.post("/trades/cleanup")
def trades_cleanup(
    # FIX (session70 audit): was missing require_admin — every other
    # mutating route in this file requires it; this unauthenticated
    # destructive endpoint was a copy-paste omission. Low financial risk
    # (run_retention_cleanup() only touches CLOSED rows, never OPEN/
    # EXIT_LEGS_REJECTED live exposure) but still an unauthenticated
    # write sitting next to a dozen properly-gated ones.
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """On-demand trade-history retention cleanup (manual trigger for
    orders/reconcile.py::run_retention_cleanup(), which otherwise runs
    automatically at most once/day from the fast-reconcile loop). Deletes
    CLOSED positions older than config.TRADE_HISTORY_RETENTION_DAYS;
    never touches OPEN/EXIT_LEGS_REJECTED (live exposure)."""
    n_deleted = reconcile.run_retention_cleanup(db)
    gate = db.query(ScalpGateState).filter_by(mode="REAL").first()
    if gate:
        gate.retention_cleanup_last_run_date = ist_today_str()
        db.commit()
    return {"deleted": n_deleted, "retention_days": config.TRADE_HISTORY_RETENTION_DAYS}


@app.get("/auth/config-check")
def auth_config_check():
    """Session 72 (#9): non-secret admin-auth config snapshot (fingerprint of SESSION_SECRET, hash format).
    Compare the fingerprint across services — a mismatch means tokens don't cross services."""
    from auth.admin_auth import auth_config_diagnostics
    return auth_config_diagnostics()


@app.get("/dhan/funds")
def dhan_funds(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Session 72 (#9): parity with real-trade-service's /dhan/funds (this service only had /dhan/account, so a
    diagnostic `curl .../dhan/funds` 404'd). Admin-gated, read-only. Dhan-side failures map to 409/502 — never
    401, because the dashboard clears the admin session on ANY 401 and a broker error must not log the operator out."""
    try:
        return dhan_client.get_funds(db, release_db=True)   # group 267
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Dhan funds fetch failed: {e}")


@app.get("/dhan/ip-status")
def dhan_ip_status(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """E285 round 95: is THIS host's IP the one Dhan has registered? Dhan accepts order place / modify / cancel only from a registered static IP (one primary, one secondary, one change in 7 days) and refuses
    the rest with "Invalid IP", while reads (funds, order book) still work, so a wrong IP looks healthy until the first order. Calls Dhan's GET /v2/ip/getIP (read-only) and returns the verdict
    (OK | MISMATCH | NOT_CONFIGURED | ORDERS_NOT_ALLOWED | UNKNOWN), the IPs on file, the IP Dhan detected, whether a change is allowed today, and this service's IP-guard counters (rejections seen since start).
    Admin-gated. Dhan-side failures map to 409 / 502, never 401 (the dashboard clears the admin session on any 401)."""
    from orders import ip_guard
    try:
        out = dhan_client.get_ip_status(db)
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Dhan IP status failed: {e}")
    out["guard"] = ip_guard.status()
    return out


@app.get("/reconcile/pending")
def reconcile_pending(db: Session = Depends(get_db)):
    """Read-only diagnostic (session 72, open-issue #5): every position still
    carrying a *_PENDING_RECONCILE sentinel, its age, and how it can resolve.
    An empty list means nothing is stuck."""
    rows = reconcile.list_pending_reconcile(db)
    return {"count": len(rows), "rows": rows}


@app.post("/reconcile/pending/resolve")
def reconcile_pending_resolve(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Force the prior-day stuck-sentinel sweep now (bypasses its throttle)."""
    return reconcile.resolve_stuck_pending(db, force=True)


@app.post("/reconcile/rearm-placeholder-exits")
def reconcile_rearm_placeholder_exits(apply: bool = False, days: int = 3, admin: str = Depends(require_admin),
                                      db: Session = Depends(get_db)):
    """Group 205 (item 10): flat-SELL rows (stagnation/EOD/manual) that were left on the
    entry-price placeholder with their pending marker cleared. Dry run unless `?apply=true`;
    applying re-arms the marker so the normal reconcile passes read the real fill from Dhan."""
    return reconcile.rearm_cleared_placeholder_exits(db, apply=apply, days=days)


@app.post("/reconcile/repair-dead-entry-errors")
def reconcile_repair_dead_entry_errors(apply: bool = False, admin: str = Depends(require_admin),
                                       db: Session = Depends(get_db)):
    """Group 276 (AAATECH): today's rows marked ERROR "Entry leg REJECTED on Dhan" although the BUY and a
    SELL both traded. Dry run unless `?apply=true`."""
    return reconcile.repair_dead_entry_errors(db, apply=apply)


@app.post("/reconcile/repair-dead-sell-errors")
def reconcile_repair_dead_sell_errors(apply: bool = False, admin: str = Depends(require_admin),
                                      db: Session = Depends(get_db)):
    """Group 205 (item 11): today's rows marked ERROR (`*_SELL_DEAD`) although the position had
    exited (duplicate SELL rejected after the first exit filled). Dry run unless `?apply=true`."""
    return reconcile.repair_dead_sell_errors(db, apply=apply)


@app.post("/reconcile/repair-closed")
def reconcile_repair_closed(apply: bool = False, admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Group 164: fix today's already-closed rows whose entry price is the stale signal
    price. Dry run unless `?apply=true`; the response lists every change and every skip."""
    return reconcile.repair_closed_entry_prices(db, apply=apply)


@app.get("/scan/hits")
def scan_hits_today(limit: int = 500, side: Optional[str] = None, never_checked: bool = False):
    """E232: every symbol the scan listed today (long and short), most-seen first. `never_checked=true` = listed but never reached the quality gate
    (ranked below the shortlist every time). Record only; nothing trades from it."""
    out = scan_hits.snapshot(limit=limit, side=side, never_checked_only=never_checked)
    out["recorder"] = scan_hits.stats()
    return out


@app.get("/scan/why/{symbol}")
def scan_why_symbol(symbol: str):
    """E232: why was SYMBOL not picked - every scan check in order against the live feed, plus today's scan-hit record. Read only."""
    return scan_why.explain(symbol)


@app.get("/candidates")
def candidates():
    """Run a live scan and return the top-20 candidates without entering.

    AUDIT FIX: previously returned results (and ran the scan) even when
    the market was closed. Stale tick data from the ring buffers can
    produce non-zero pct_change values hours after close (if the last tick
    before close happened to be a move) — these show up as live candidates
    when nothing is actually moving. The market_open flag is now included
    in the response so the caller can distinguish "no candidates because
    market is closed" from "no candidates because nothing is moving"
    without needing a separate /status call. The scan still runs (same as
    before) so existing integrations get their list; the flag is additive.
    """
    market_open = is_market_open_ist()
    results = scan() if market_open else []
    return {
        "market_open": market_open,
        "count": len(results[:20]),
        "candidates": [
            {
                "symbol": c.symbol,
                "window": c.window_label,
                "pct_change": c.pct_change,
                "current_ltp": c.current_ltp,
                "composite_score": c.composite_score,
                "tick_activity": c.tick_activity,
            }
            for c in results[:20]
        ],
    }


@app.get("/candidates/log")
def candidates_log(
    db: Session = Depends(get_db),
    limit: int = 100,
    decision_filter: Optional[str] = None,
    reason_prefix: Optional[str] = None,
):
    """Recent ScalpCandidateLog rows — why a candidate was entered or
    skipped, including the session-6 quality-gate fields (fundamental/
    technical score, market cap, positive-catalyst flag). Pure DB read, no
    external calls — flagged in TRACKING.md §3.13 / STATUS.md next-steps
    as a cheap natural follow-up to the quality gate, built session 12.
    `decision_filter` optionally narrows to "ENTERED" or "SKIPPED". Round 701: "ENTERED" also returns SHORT_ENTERED (a placed short) and "SKIPPED" also returns SHORT_SKIP;
    any other value (SOFT, SHORT_ENTERED, SHORT_SKIP ...) matches exactly as before.

    AUDIT FIX (session62, issue #5 — admin visibility into what the
    quality gate is dropping): `reason_prefix` optionally narrows further
    to rows whose `reason` starts with the given text (case-sensitive,
    matching how `reason` is actually written — e.g. "QUALITY_GATE" isolates
    every candidate the quality gate itself rejected from every other skip
    reason (SERVICE_NOT_ARMED, INSUFFICIENT_CAPITAL, MAX_POSITIONS, ...)
    this same log also records. Without this, finding "what did the
    fundamental/technical/market-cap floor drop today" meant reading every
    row's reason text by eye."""
    q = db.query(ScalpCandidateLog).order_by(ScalpCandidateLog.created_at.desc())
    if decision_filter:
        _df = decision_filter.upper()
        _grp = {"ENTERED": ("ENTERED", "SHORT_ENTERED"), "SKIPPED": ("SKIPPED", "SHORT_SKIP")}.get(_df)
        q = q.filter(ScalpCandidateLog.decision.in_(_grp)) if _grp else q.filter_by(decision=_df)
    if reason_prefix:
        q = q.filter(ScalpCandidateLog.reason.like(f"{reason_prefix}%"))
    rows = q.limit(max(1, min(limit, 500))).all()
    return [
        {
            "id": r.id,
            "symbol": r.symbol,
            "window_source": r.window_source,
            "pct_change": r.pct_change,
            "composite_score": r.composite_score,
            "decision": r.decision,
            "reason": r.reason,
            "fundamental_score": r.fundamental_score,
            "technical_score": r.technical_score,
            "market_cap_cr": r.market_cap_cr,
            "has_positive_catalyst": r.has_positive_catalyst,
            "created_at": iso_utc(r.created_at),
        }
        for r in rows
    ]


@app.get("/gate-policy")
def gate_policy_state(db: Session = Depends(get_db)):
    """E285 batch 5: the adaptive gate policy. Per gate: the state its own config gives (`static`), the state in force now (`effective`) and the evidence the nightly job
    last wrote (samples, days, symbols, mean net60 after costs, bootstrap lower bound, lowest leave-one-day-out mean, the reason it stayed or moved). Pure read."""
    from orders import gate_policy as _gp
    from models import ScalpGatePolicy
    rows = {(r.gate, r.side or "LONG"): r for r in db.query(ScalpGatePolicy).all()}
    out = []
    for gate, info in _gp.snapshot().items():
        r = rows.get((gate, "LONG"))
        out.append({"gate": gate, "label": info["label"], "static": info["static"], "effective": info["effective"],
                    "moved": bool(r and r.last_change_day), "state_row": r.state if r else None, "since_day": r.since_day if r else None,
                    "last_change_day": r.last_change_day if r else None, "last_eval_day": r.last_eval_day if r else None,
                    "n": r.n_samples if r else None, "days": r.n_days if r else None, "symbols": r.n_symbols if r else None,
                    "mean_net60": r.mean_net60 if r else None, "lb_net60": r.lb_net60 if r else None, "loo_min_net60": r.loo_min_net60 if r else None,
                    "note": r.note if r else None})
    return {"mode": _gp.mode(), "soft_penalty": _gp.soft_penalty(), "gates": out}


@app.post("/gate-policy/run")
async def gate_policy_run(admin: str = Depends(require_admin)):
    """E285 batch 5: run the policy evaluation now (the first run seeds the table from the candidate log + recorded bars). Same rules as the nightly run; one step per gate per week still applies."""
    from orders import gate_policy_job as _gpj
    return await asyncio.to_thread(_gpj.run, _db.get_session_factory(), None, True)


class GatePolicySetRequest(BaseModel):
    gate: str
    state: str
    side: str = "LONG"


@app.post("/gate-policy/set")
async def gate_policy_set(req: GatePolicySetRequest, admin: str = Depends(require_admin)):
    """E285 batch 5: operator override of one gate (HARD | SOFT | OFF; the news-check gate has no OFF). Counts as the gate's step for today."""
    from orders import gate_policy_job as _gpj
    res = await asyncio.to_thread(_gpj.set_state, _db.get_session_factory(), req.gate, req.state, req.side.upper())
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "failed"))
    return res


@app.get("/candidates/restricted")
def candidates_restricted(db: Session = Depends(get_db)):
    """Learned intraday-restricted symbol list (screening/intraday_eligibility.py
    / ScalpIntradayRestrictedSecurity) — seeded entirely from live Dhan SELL
    rejections this service has actually observed (orders/eod_squareoff.py,
    orders/entry.py), then consulted every cycle to filter these symbols out
    of new candidates before capital or a Dhan call is committed to them
    (see main.py's candidate-filtering block above). This route only ever
    surfaces what's already been recorded for the Screener tab's Restricted
    Symbols panel — it never writes anything itself. Pure DB read, no
    external calls, same shape as /candidates/log."""
    rows = (
        db.query(ScalpIntradayRestrictedSecurity)
        .order_by(ScalpIntradayRestrictedSecurity.last_detected_at.desc())
        .all()
    )
    return [
        {
            "symbol": r.symbol,
            "first_detected_at": iso_utc(r.first_detected_at),
            "last_detected_at": iso_utc(r.last_detected_at),
            "hit_count": r.hit_count,
            "last_detail": r.last_detail,
        }
        for r in rows
    ]


@app.get("/ledger")
def get_ledger(db: Session = Depends(get_db)):
    return ledger.get_state(db)


@app.get("/capital/board")
def capital_board_status(admin: str = Depends(require_admin)):
    """Round 242: the three-way capital split as this service sees it (the board Real Trade writes, and the percentage this pool uses now). Read only."""
    from capital import capital_alloc
    return capital_alloc.status()


@app.post("/ledger/sync")
def sync_ledger(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    total = ledger.sync_from_broker(db)
    if total <= 0:
        # E186: 0.0 means the funds read failed or returned <= 0 and nothing was updated - this used to answer "synced".
        return {"status": "not_synced", "total_allocated_capital": total,
                "detail": "Dhan funds read failed or returned <= 0; the ledger was left as it was"}
    return {"status": "synced", "total_allocated_capital": total}


@app.post("/ledger/reset-daily")
def reset_ledger_daily(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """AUDIT FIX (prior session): capital/ledger.py's reset_daily() has
    always existed and its own docstring describes it as "an admin route
    for testing or an emergency override" — but no such route was ever
    added here. The automatic lazy reset-on-date-change (_maybe_lazy_reset_daily)
    already covers the normal midnight-rollover case, so this is only for
    the manual/emergency case the function was written for.

    AUDIT FIX (this session — real bug, not just visibility): this only
    ever called ledger.reset_daily(db), which clears ScalpCapitalLedger's
    OWN copy of daily_loss_kill_switch_tripped. But the copy that actually
    blocks new entries is ScalpGateState's separate copy — orders/entry.py
    ::attempt_entry()'s early-exit check reads `gate.daily_loss_kill_switch_
    tripped`, not the ledger's. POST /kill sets ONLY the gate's copy
    (never the ledger's); a real trading-loss trip sets the ledger's copy
    and, since a prior session's fix, syncs it to the gate's copy too — but
    nothing ever made this reset route symmetric with either trip path.
    Net effect: click Kill Switch, then click "Reset Daily Ledger" (whose
    own confirm dialog literally says "Clear today's P&L + kill switch?")
    same day, and the dashboard's kill-switch banner clears (GET /status
    reads the gate's copy... which is now correctly reset below) — but
    before this fix, every subsequent entry attempt would have kept
    silently skipping with reason=DAILY_LOSS_KILL_SWITCH regardless,
    because the gate's copy was still tripped. Same "two disconnected
    copies" class of bug main.py's _maybe_lazy_reset_gate_kill_switch and
    ledger.py's release_capital() docstrings already describe being fixed
    on the RESET-by-date-rollover and TRIP paths respectively — this was
    the remaining gap, on the manual RESET-now path. Deliberately does NOT
    touch gate.is_armed — a kill switch trip also disarms, and re-arming
    after an emergency reset stays a separate, explicit admin decision."""
    ledger.reset_daily(db)
    gate = _get_gate(db)
    if gate.daily_loss_kill_switch_tripped:
        gate.daily_loss_kill_switch_tripped = False
        gate.daily_loss_kill_switch_tripped_date = None
        db.commit()
        logger.warning(
            "position-stocks-service: manual ledger/reset-daily also cleared "
            "gate.daily_loss_kill_switch_tripped (was tripped) — new entries "
            "un-blocked; is_armed left untouched."
        )
    return {"status": "ledger_daily_reset"}


# BUG FIX (Issue #4): admin endpoint to force-release a stuck symbol lock.
# Needed when release() was not called on a previous exit (e.g. dead-entry
# before the reconcile.py fix), leaving the lock row orphaned. The startup
# cleanup_stale() handles this automatically on redeploy; this endpoint
# handles it on a running service without a restart.
@app.delete("/symbol-lock/{symbol}")
def force_release_symbol_lock(
    symbol: str,
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin-only: unconditionally release the symbol lock for `symbol`,
    regardless of which service holds it. Use to clear stuck locks visible
    in GET /status's shared_symbol_lock list. Does NOT close any open
    position — it only removes the lock row so either service can re-enter
    the symbol. Verify the underlying position is actually flat before
    calling this."""
    sym = symbol.strip().upper()
    released = shared_symbol_lock.force_release(db, sym)
    if not released:
        raise HTTPException(status_code=404, detail=f"No symbol lock found for {sym}")
    logger.warning(
        "position-stocks: admin force-released symbol lock for %s (admin=%s)", sym, admin,
    )
    return {"ok": True, "symbol": sym, "released": True}


@app.get("/ws-status")
def ws_status_route():
    return ws_client.ws_status()


# ── Market Board (group305-309): read-only. Static paths first, /board/{symbol} last (it would swallow them otherwise). ──
def _board_open_symbols() -> list:
    try:
        from feed import md_poller
        return md_poller.open_position_symbols()
    except Exception:  # noqa: BLE001
        return []


@app.get("/entry/guard-stats")
def entry_guard_stats(admin: str = Depends(require_admin)):
    """E257: how often the spike-chase and gain-room guards held, only logged, passed, or had no data (in-process, since the last restart). Read-only."""
    from orders import entry_timing, gain_room, guard_stats
    from orders import soft_gates
    return {"since_restart": True, "spike_mode": entry_timing.mode(), "gain_room_mode": gain_room.mode(), "soft_gates_mode": soft_gates.mode(), **guard_stats.snapshot()}


@app.get("/setup/stats")
def setup_stats_route(db: Session = Depends(get_db), limit: int = 1000, admin: str = Depends(require_admin)):
    """E272: win rate, average R and a 90 % lower bound per setup and time slot, from the setup stamps (flow_json["setup"]) of the settled trades still
    held (position rows are deleted after TRADE_HISTORY_RETENTION_DAYS, so this is a short window - keep the numbers elsewhere to grow a cell).
    A cell under 30 trades says NOT_ENOUGH_DATA. Read-only; never raises."""
    try:
        from orders import setup_stats as _ss
        rows = (db.query(ScalpPosition).filter(ScalpPosition.realized_pnl.isnot(None))
                .order_by(ScalpPosition.opened_at.desc()).limit(max(1, min(int(limit), 1000))).all())
        from orders import slot_ladder as _sl
        data = _sl.rows_from_positions(rows)
        _lad = _sl.from_rows(data)      # E273 round 35: the cells the entry sizes up (promoted) or down (demoted) right now
        try:
            from orders import event_stats as _es
            _events = _es.summarize(data)       # E285 round 106: follow-through per typed event type (record only; changes nothing)
        except Exception:  # noqa: BLE001
            logger.debug("setup stats: event_stats failed (omitted)", exc_info=True)
            _events = {}
        try:
            from orders import event_weights as _ew
            _ew.update(data)                    # E285 round 113: refresh the learned weights from the rows this report just read
            _ewt = _ew.snapshot()
        except Exception:  # noqa: BLE001
            _ewt = {}
        return {"ok": True, "rows_read": len(data), "min_trades": _ss.MIN_TRADES, "cells": _lad["cells"], "ladder_enabled": _sl.enabled(),
                "promoted": sorted(_lad["promoted"]), "demoted": sorted(_lad["demoted"]), "event_types": _events, "event_weights": _ewt}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}", "cells": {}}


@app.get("/premarket/plan")
def premarket_plan_route(admin: str = Depends(require_admin)):
    """E277: the 08:30 pre-market plan's own status for the Position Stocks page (day, when it was last built, how many builds, overseas risk-off flag,
    India VIX label, how many positive / negative typed events, notes). Read-only; never raises. `ok` false with an error text when it cannot be read."""
    try:
        from screening import premarket_plan as _pmp
        return {"ok": True, "enabled": bool(getattr(config, "PREMARKET_PLAN_ENABLED", True)), **_pmp.status()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "enabled": None, "error": f"{type(e).__name__}: {str(e)[:120]}"}


@app.get("/live/state")
def live_state_route(db: Session = Depends(get_db), admin: str = Depends(require_admin)):
    """E283: the live safety state for the Calibration tab in one read: Dhan order-call counters (E282 round 77), momentum-exit mode and counters, the other service's heat
    figures, and the risk-ladder stage of every setup. Read-only; each part answers on its own (ok false + error text when it cannot be read)."""
    try:
        from orders import live_state as _ls
        return {"ok": True, "service": "position-stocks", "since_restart": True, **_ls.snapshot(db)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}


@app.get("/flow/stats")
def flow_stats_route(admin: str = Depends(require_admin)):
    """E271: order-flow tape health for the calibration card: this service's entry-gate and exit counters (in-process, since the last restart), both
    modes, and market-data's tape status (one short call; null when it does not answer). Read-only."""
    from orders import flow_gate
    tape = None
    try:
        import httpx
        with httpx.Client(timeout=1.5) as c:
            r = c.get(f"{config.MARKET_DATA_URL}/internal/flow-status")
        if r.status_code == 200 and isinstance(r.json(), dict):
            tape = r.json()
    except Exception as e:  # noqa: BLE001
        logger.debug("flow stats: market-data tape status unavailable: %s", type(e).__name__)
    return {"since_restart": True, "service": "position-stocks", "gate": flow_gate.stats(), "tape": tape,
            "min_against": getattr(config, "FLOW_GATE_MIN_AGAINST", None), "exit_min_against": getattr(config, "FLOW_EXIT_MIN_AGAINST", None)}


def _flow_symbol_ok(sym) -> bool:
    """E271: a plain NSE symbol only (letters, digits, & - _ ; at most 20 characters), so the path can never be bent into another market-data URL."""
    import re
    return isinstance(sym, str) and re.fullmatch(r"[A-Za-z0-9&_-]{1,20}", sym) is not None


@app.get("/flow/symbol/{symbol}")
def flow_symbol_route(symbol: str, admin: str = Depends(require_admin)):
    """E271: the order-flow tape of ONE symbol for the calibration card (market-data's GET /flow/{symbol}: session profile VAH / VAL / POC / HVN / LVN,
    footprint, absorption / exhaustion, delta, big prints and the six checks for LONG and SHORT). Read-only, one 1.5 s call, never raises."""
    if not _flow_symbol_ok(symbol):
        raise HTTPException(status_code=400, detail="invalid symbol")
    try:
        import httpx
        with httpx.Client(timeout=1.5) as c:
            r = c.get(f"{config.MARKET_DATA_URL}/flow/{symbol.upper()}")
        if r.status_code == 200 and isinstance(r.json(), dict):
            return r.json()
        return {"symbol": symbol.upper(), "available": False, "reliable": False, "reason": f"market_data_http_{r.status_code}"}
    except Exception as e:  # noqa: BLE001
        return {"symbol": symbol.upper(), "available": False, "reliable": False, "reason": f"market_data_{type(e).__name__}"}


@app.get("/short/shadow")
def short_shadow_route(db: Session = Depends(get_db)):
    """Short selling: the mode, the gate refusal counters, the latest shortlist and the last SELL probe verdict. Read-only; no order exists behind it. (E285 round 94: the shadow-short rows are no longer listed.)"""
    from orders import sell_probe, short_entry
    out = short_entry.summary(db)
    try:
        out["sell_probe"] = sell_probe.summary()          # E108: the last T6 probe verdict (no order is placed by reading this)
    except Exception as _e:  # noqa: BLE001
        logger.debug("short shadow: probe summary skipped (%s)", _e)
    return out


class SellProbeRequest(BaseModel):
    symbol: Optional[str] = None
    confirm: str = ""


@app.post("/short/probe")
def short_probe_route(body: SellProbeRequest, admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """E108 / T6: ONE supervised 1-share SELL Super Order round trip with Dhan (place, read the legs back, cancel, cover). Admin only, needs
    confirm=PLACE_ONE_REAL_SELL_ORDER, market hours only. Returns the verdict line and Dhan's answers. See orders/sell_probe.py for every rail."""
    from orders import sell_probe
    res = sell_probe.run_probe(db, symbol=body.symbol, confirm=body.confirm)
    return res


@app.get("/short/probe")
def short_probe_last_route():
    """E108 / T6: the last probe on record (verdict, rules learned about Dhan's SELL Super Order, answers). Read-only."""
    from orders import sell_probe
    return sell_probe.last_result() or {"verdict": "NOT_RUN", "line": "SELL PROBE: NOT_RUN - T6 has not been run yet"}


class HalfSellProbeRequest(BaseModel):
    symbol: Optional[str] = None
    confirm: str = ""


@app.post("/half-sell/probe")
def half_sell_probe_route(body: HalfSellProbeRequest, admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """E283 / E285 round 98: the supervised half-sell probe - BUY 2 shares with a Super Order, cancel both legs, SELL 1, place a SELL stop for the other share, then flatten.
    Admin only, needs confirm=PLACE_REAL_HALF_SELL_PROBE, market hours only. Returns the verdict line, the answers Q1..Q7 and the timeline. See orders/half_sell_probe.py."""
    from orders import half_sell_probe
    return half_sell_probe.run_probe(db, symbol=body.symbol, confirm=body.confirm)


@app.get("/half-sell/probe")
def half_sell_probe_last_route():
    """E283: the last half-sell probe on record (verdict, answers Q1..Q7, timeline). Read-only."""
    from orders import half_sell_probe
    return half_sell_probe.last_result() or {"verdict": "NOT_RUN", "line": "HALF-SELL PROBE: NOT_RUN - E283 has not been run yet"}


@app.get("/short/orders")
def short_orders_route(db: Session = Depends(get_db)):
    """E243: every SELL order Stockky sent to Dhan, in one read-only view for the Positions tab: the SELL probe runs, the live shorts (side SHORT) and the matching
    rows of Dhan's own Super Order book (so a SELL that rests unfilled is visible, not silent). Places and cancels nothing."""
    from orders import sell_orders, sell_probe, short_entry as _short_entry
    super_orders, err = None, None
    try:
        super_orders = dhan_client.get_super_order_list(db, release_db=True)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    positions, perr = None, None
    try:
        positions = dhan_client.get_positions(db)
    except Exception as e:  # noqa: BLE001
        perr = f"{type(e).__name__}: {e}"
    rows = db.query(ScalpPosition).filter(ScalpPosition.side == "SHORT").order_by(ScalpPosition.opened_at.desc()).limit(30).all()
    out = sell_orders.build(db, super_orders=super_orders, super_error=err, probe_history=sell_probe.history(), short_rows=rows, positions=positions, positions_error=perr)
    out["short_mode"] = _short_entry.cfg_mode()
    out["entry_style"] = {"marketable_limit": bool(getattr(config, "SHORT_ENTRY_MARKETABLE_LIMIT", True)), "cushion_pct": float(getattr(config, "SHORT_ENTRY_CUSHION_PCT", 0.3))}
    return out


@app.get("/short/plain")
def short_plain_route(db: Session = Depends(get_db)):
    """E114: the plain-order short fallback at a glance (switch, day breaker, counters, SELLs under watch). Read-only; it places nothing."""
    return {"fallback_switch": bool(config.SHORT_PLAIN_FALLBACK), "entry_allowed_now": plain_short.entry_allowed(), "fill_wait_s": config.SHORT_PLAIN_FILL_WAIT_S,
            "stop_grace_s": config.SHORT_PLAIN_STOP_GRACE_S, "use_super_order": config.USE_SUPER_ORDER, **plain_short.stats()}


# ── Time Machine (E111): "what are the odds of this trade, from this entry, by the square-off?" Read-only evidence; it places and changes nothing. ──
class TimeMachineRequest(BaseModel):
    symbol: Optional[str] = None
    symbols: Optional[list] = None
    side: Optional[str] = None
    stop_pct: Optional[float] = None
    target_pct: Optional[float] = None
    entry_time: Optional[str] = None
    entry_times: Optional[list] = None
    flat_by: Optional[str] = None
    sims: Optional[int] = None
    seed: Optional[int] = None
    slippage_pct: Optional[float] = None
    value_rs: Optional[float] = None
    lookback: Optional[str] = None


def _tm_body(req: TimeMachineRequest) -> dict:
    return req.model_dump(exclude_none=True) if hasattr(req, "model_dump") else req.dict(exclude_none=True)


def _tm_http(e) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"code": e.code, "error": e.message})


@app.get("/time-machine/status")
def time_machine_status_route():
    """Time Machine: switches in force, defaults for the form, the data cache and the last runs. Read-only."""
    from timemachine import service as tm
    return tm.status()


@app.post("/time-machine/run")
def time_machine_run_route(req: TimeMachineRequest):
    """Time Machine: one stock, one rule (side, entry time, stop %, target %). Replays the real recent 5-minute sessions and thousands of made-up sessions
    and returns the odds, the average result in R after charges and slippage, a verdict, the entry-time table and the day-by-day history. Evidence only."""
    from timemachine import service as tm
    try:
        return tm.run(_tm_body(req))
    except tm.TimeMachineError as e:
        raise _tm_http(e)


@app.post("/time-machine/compare")
def time_machine_compare_route(req: TimeMachineRequest):
    """Time Machine: the same rule on up to 15 stocks, ranked by the simulated average net R. A stock that cannot be loaded is listed under `failed`."""
    from timemachine import service as tm
    try:
        return tm.compare(_tm_body(req))
    except tm.TimeMachineError as e:
        raise _tm_http(e)


@app.get("/time-machine/gate")
def time_machine_gate_route():
    """E115: the Time Machine in live picking - mode, timer, counters, refusal rate, the picks it is watching, the last scans and the last checks. Read-only."""
    from orders import tm_gate
    return tm_gate.status()


@app.post("/time-machine/scan")
def time_machine_scan_route(wait: bool = False, reason: str = "manual", admin: str = Depends(require_admin)):
    """E115: trigger a scan now - queue a fresh verdict for every pick being watched (the shortlist plus anything noted in the last hour) for the current entry bar.
    The timer, the Market Weather lock, the calibration runner and this route all do the same thing. Admin only; it places nothing."""
    from orders import tm_gate
    r = str(reason or "manual")[:40]
    return tm_gate.scan(r if r.startswith(("manual", "runner", "weather", "timer")) else f"manual:{r}", wait=bool(wait))


@app.get("/pullback-rearm")
def pullback_rearm_route():
    """2026-10-19: symbols armed for a pullback re-arm entry (what each is waiting on) and today's attempt counts. Read-only."""
    return pullback_rearm.status()


@app.get("/shortlist")
def shortlist_route():
    """group332: the best-3-to-5 picks the last entry cycle ranked (scan score + board conviction + quality + zone). Read-only."""
    return {"enabled": config.SHORTLIST_ENABLED, "max": config.SHORTLIST_MAX,
            "as_of": _last_shortlist["at"], "picks": _last_shortlist["rows"],
            "evaluated": _last_shortlist["evaluated"], "passed_quality_gate": _last_shortlist["passed"],
            "entered_symbol": _last_shortlist["entered_symbol"],
            "held_by_gate": _last_shortlist.get("held_by_gate") or [],
            "weights": {"scan": config.SHORTLIST_W_SCAN, "board": config.SHORTLIST_W_BOARD,
                        "quality": config.SHORTLIST_W_QUALITY, "zone": config.SHORTLIST_W_ZONE}}


@app.get("/top-picks")
def top_picks_route():
    """group338: the best 3-to-5 pick CARDS for the Board tab - the scalper's last shortlist (fresh) enriched with the live board row, topped up
    with the strongest bullish board rows (flagged source=board, a preview the entry gates have not seen). Read-only; places no order."""
    from screening import top_picks
    payload = None
    if config.BOARD_ENABLED:
        try:
            from screening import board as _board
            payload = _board.build(None, None, _board_open_symbols())
        except Exception as e:  # noqa: BLE001 - no board = engine picks without live prices
            logger.debug("top-picks: board unavailable (%s)", e)
    def _symbol_row(sym: str):
        # E259: a shortlisted name the ranked board list left out (choppy open: score 0) still has bars - read its own board view
        from screening import board as _board
        return top_picks.row_from_symbol_view(_board.symbol_view(sym))
    built = top_picks.build(_last_shortlist["rows"], _last_shortlist["at"], payload, time.time(),
                            fallback=_symbol_row if config.BOARD_ENABLED else None)
    market_open = bool(is_market_open_ist())
    note = None
    if not built["picks"]:
        note = ("Ranking the market..." if market_open else "Market closed - picks appear once the session is ranked (09:15 IST Mon-Fri).")
    return {"enabled": True, "max": config.TOP_PICKS_N, "market_open": market_open, "as_of": _last_shortlist["at"],
            "entered_symbol": _last_shortlist["entered_symbol"], "note": note, **built}


@app.get("/structure/status")
def structure_status(hours: int = 24, db: Session = Depends(get_db)):
    """group 355: how the daily market-structure gate is behaving on the scalp entry - config, process counters since boot, the recent verdicts
    (with the move since), and what the DB says over the last `hours` (entries it refused, and the snapshot stored on entries that got through).
    Read-only; nothing in the entry path reads it back."""
    from orders import structure_gate as _sg
    hours = min(max(int(hours), 1), 24 * 14)
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    process = _sg.stats()
    try:
        prices = {}
        for r in process.get("recent") or []:
            sym = r.get("symbol")
            if sym and sym not in prices:
                try:
                    v = ws_client.get_last_ltp(sym)
                    prices[sym] = float(v) if v and v > 0 else None
                except Exception:  # noqa: BLE001 - display only
                    prices[sym] = None
        if "recent" in process:
            process["recent"] = _sg.with_moves(process["recent"], prices)
    except Exception as e:  # noqa: BLE001
        logger.warning("structure status: price lookup failed (non-fatal): %s", e)
    log_rows: list = []
    pos_rows: list = []
    try:
        q = (db.query(ScalpCandidateLog).filter(ScalpCandidateLog.created_at >= since, ScalpCandidateLog.reason.like("STRUCTURE_%"))
             .order_by(ScalpCandidateLog.created_at.desc()).limit(2000).all())
        log_rows = [{"symbol": r.symbol, "reason": r.reason, "decision": r.decision, "created_at": iso_utc(r.created_at)} for r in q]
        qp = (db.query(ScalpPosition).filter(ScalpPosition.opened_at >= since, ScalpPosition.structure_json.isnot(None))
              .order_by(ScalpPosition.opened_at.desc()).limit(2000).all())
        pos_rows = [{"symbol": r.symbol, "structure_json": r.structure_json} for r in qp]
    except Exception as e:  # noqa: BLE001 - a status page must not raise
        logger.warning("structure status query failed: %s", e)
    return {"gate_mode": _sg.mode(), "hours": hours, "process": process, "stored": _sg.tally_stored(log_rows, pos_rows)}


@app.get("/structure/edge")
async def structure_edge(days: int = 60, recent: int = 40, db: Session = Depends(get_db)):
    """group356/365/372: the structure-gate edge report - did the stocks the gate passed / turned away go up or down over the next 1/5/10/20 sessions
    (needs STRUCTURE_EDGE_MIN_N finished rows per side before it draws a conclusion), plus advisory calibration. Read-only; nothing in the entry path reads it."""
    from orders import structure_observation as _so
    try:
        return await asyncio.to_thread(_so.report, db, days, recent)
    except Exception as e:  # noqa: BLE001 - a report page must not raise
        logger.warning("structure edge report failed: %s", e)
        return {"error": str(e)[:160], "process": _so.stats()}


@app.get("/board/status")
def board_status():
    from feed import bar_backfill, bar_store, fno_list, sector_map
    from screening import board_log, board_runner
    return {"enabled": config.BOARD_ENABLED, "gate_mode": config.BOARD_GATE_MODE, "params_version": config.BOARD_PARAMS_VERSION,
            "universe_default": config.BOARD_UNIVERSE_DEFAULT, "zones_enabled": config.BOARD_ZONES_ENABLED,
            "zone_tf_min": config.BOARD_ZONE_TF_MIN, "chase_atr": config.BOARD_CHASE_ATR,
            "market_open": is_market_open_ist(), "bar_store": bar_store.stats(), "fno": fno_list.status(),
            "log": board_log.stats(), "runner": board_runner.state(), "sectors": len(sector_map.sectors()),
            "backfill": bar_backfill.state(), "sector_coverage": sector_map.coverage_report(bar_store.symbols(), bar_store.turnover),
            "ms_engine": _ms_engine_status(), "bar_record": _bar_record_status(), "spread_record": _spread_record_status(),
            "memory": _memory_status()}


def _memory_status() -> dict:
    """Round 151: tick buffer size, tick budget state and process / container memory (feed/ws_client.tick_stats). Never raises."""
    try:
        return ws_client.tick_stats()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:120]}


def _bar_record_status() -> dict:
    """group441: the 1-minute bar recorder (feed/bar_recorder.py). Never raises."""
    try:
        from feed import bar_recorder
        return bar_recorder.stats()
    except Exception as e:  # noqa: BLE001
        return {"enabled": False, "error": str(e)[:120]}


def _spread_record_status() -> dict:
    """E285 round 109: the per-minute spread recorder (feed/spread_recorder.py). Never raises."""
    try:
        from feed import spread_recorder
        return spread_recorder.stats()
    except Exception as e:  # noqa: BLE001
        return {"enabled": False, "error": str(e)[:120]}


@app.get("/board/intraday/{symbol}")
def board_intraday(symbol: str, tf: int = 15, days: int = 6):
    """group441 (WS-15): intraday market structure of one symbol from the recorded 1-minute bars of the last `days` sessions plus today's live bars.
    tf = 15 or 5. RECORD / DIAGNOSTIC ONLY - nothing in the entry path reads it. quality is `insufficient` until about two sessions are recorded."""
    from feed import bar_recorder, bar_store
    sym = (symbol or "").strip().upper()
    if tf not in (5, 15):
        raise HTTPException(status_code=400, detail="tf must be 5 or 15")
    try:
        from stockky_ms import intraday as _intra
    except Exception:  # noqa: BLE001 - package not vendored in this image
        raise HTTPException(status_code=503, detail="stockky_ms.intraday is not vendored in this image (run scripts/sync_market_structure.py)")
    now = time.time()
    today = bar_recorder.ist_date(now)
    bars = bar_recorder.history_minutes(sym, max(1, min(int(days), 20)), before_date=today) + [list(b) for b in bar_store.get_bars(sym)]
    out = _intra.analyze_intraday(bars, tf, now=now)
    info = _intra.session_info(bars)
    out["sessions"] = [{"day": bar_recorder.ist_date(v["first_ts"]), **{k: v[k] for k in ("minutes", "coverage", "complete")}} for _, v in sorted(info.items())]
    out["symbol"] = sym
    out["record_only"] = True
    return out


def _ms_engine_status() -> dict:
    """group 351: which maths the board zones/swings run on (legacy vs stockky_ms), with fallback counters. Never raises."""
    try:
        from screening import ms_engine_switch
        return ms_engine_switch.stats()
    except Exception as e:  # noqa: BLE001
        return {"requested": False, "active": False, "error": str(e)[:120]}


@app.get("/board/self-check")
def board_self_check():
    """group311: checks A (F&O underlyings in the Dhan instrument file) and B (open / avg_price in market-data /quotes/bulk), run live.
    Read-only; slow (one file download + one bulk quote call), so not for polling. Script: scripts/check_board_data.py."""
    if not config.BOARD_ENABLED:
        raise HTTPException(status_code=404, detail="market board disabled (BOARD_ENABLED=0)")
    from screening import board_selfcheck
    return board_selfcheck.run(bool(is_market_open_ist()))


_BOARD_REPORT_CACHE: dict = {}
_BOARD_REPORT_LOCK = threading.Lock()
_BOARD_REPORT_BUSY: set = set()


def _board_report_claim(days: int) -> bool:
    """Mark `days` as refreshing (so a request does not start a second refresh); False if one is already running."""
    with _BOARD_REPORT_LOCK:
        if days in _BOARD_REPORT_BUSY:
            return False
        _BOARD_REPORT_BUSY.add(days)
        return True


def _board_report_compute(db: Session, days: int) -> dict:
    from datetime import timedelta as _td
    from models import ScalpBoardLog
    from screening import board_report
    since = (datetime.now(IST) - _td(days=days)).strftime("%Y-%m-%d")
    # E125: read only the 14 columns the report uses (tuples, not 60,000 full ORM objects): strategy_readout timed out on the full-row read
    _L = ScalpBoardLog
    rows = (db.query(_L.kind, _L.day, _L.symbol, _L.side, _L.rank, _L.conviction, _L.note, _L.zone_status, _L.ts, _L.params_version,
                     _L.fwd15_pct, _L.fwd30_pct, _L.fwd60_pct, _L.fwd_close_pct)
            .filter(_L.day >= since).order_by(_L.id.asc()).limit(60000).all())
    dicts = [{"kind": r.kind, "day": r.day, "symbol": r.symbol, "side": r.side, "rank": r.rank, "conviction": r.conviction,
              "note": r.note, "zone_status": r.zone_status, "ts": str(r.ts), "params_version": r.params_version,
              "fwd15_pct": r.fwd15_pct, "fwd30_pct": r.fwd30_pct, "fwd60_pct": r.fwd60_pct, "fwd_close_pct": r.fwd_close_pct}
             for r in rows]
    out = board_report.report(dicts, config.BOARD_COST_PCT, config.BOARD_PROMOTE_MIN_OBS, config.BOARD_PROMOTE_MIN_SESSIONS,
                              config.BOARD_PARAMS_VERSION)
    out["days"] = days
    return out


def _board_report_refresh_bg(days: int) -> None:
    """Recompute one cache entry on its own DB session; never raises (the stale entry stays in place on failure)."""
    try:
        factory = _db.get_session_factory()
        if factory is None:
            return
        s = factory()
        try:
            out = _board_report_compute(s, days)
        finally:
            s.close()
        with _BOARD_REPORT_LOCK:
            _BOARD_REPORT_CACHE[days] = (time.time(), out)
    except Exception:  # noqa: BLE001
        logger.exception("board shadow-report background refresh failed")
    finally:
        with _BOARD_REPORT_LOCK:
            _BOARD_REPORT_BUSY.discard(days)


@app.get("/board/shadow-report")
def board_shadow_report(days: int = 30, fresh: bool = False, db: Session = Depends(get_db)):
    """Shadow study over scalp_board_log: forward returns of each Market Board rule against a control, and whether the written
    promotion rule is met. Read-only; research output, not advice. E237: the heavy bootstrap result is cached BOARD_REPORT_CACHE_S
    seconds per `days`; a stale entry is returned at once (cache.stale=true) while a background refresh runs; ?fresh=true recomputes now."""
    days = max(1, min(int(days), 120))
    ttl = config.BOARD_REPORT_CACHE_S
    now = time.time()
    hit = None if fresh or ttl <= 0 else _BOARD_REPORT_CACHE.get(days)
    if hit is not None:
        age = now - hit[0]
        if age > ttl:
            with _BOARD_REPORT_LOCK:
                start = days not in _BOARD_REPORT_BUSY
                if start:
                    _BOARD_REPORT_BUSY.add(days)
            if start:
                threading.Thread(target=_board_report_refresh_bg, args=(days,), daemon=True, name="board-report-refresh").start()
        out = dict(hit[1], cache={"hit": True, "age_s": int(age), "stale": age > ttl})
    else:
        out = _board_report_compute(db, days)
        if ttl > 0:
            with _BOARD_REPORT_LOCK:
                _BOARD_REPORT_CACHE[days] = (time.time(), out)
        out = dict(out, cache={"hit": False, "age_s": 0, "stale": False})
    out["gate_mode"] = config.BOARD_GATE_MODE
    try:
        from orders import board_gate as _bg
        out["effective_gate_mode"] = _bg.effective_mode()
    except Exception:  # noqa: BLE001
        out["effective_gate_mode"] = None
    return out


@app.get("/board")
def board_route(universe: Optional[str] = None, limit: Optional[int] = None, db: Session = Depends(get_db)):
    """Market Board: market summary, sectors, ranked bullish / bearish rows from ticks already in memory (no new broker calls),
    cached BOARD_CACHE_S seconds. When nothing is tracked (market closed / restart) the last logged snapshot is returned, flagged stale."""
    if not config.BOARD_ENABLED:
        raise HTTPException(status_code=404, detail="market board disabled (BOARD_ENABLED=0)")
    from screening import board
    payload = board.build(universe=universe, limit=limit, open_symbols=_board_open_symbols())
    payload = dict(payload, market_open=is_market_open_ist(), stale=False)
    if not payload["bullish"] and not payload["bearish"]:
        try:
            from models import ScalpBoardLog
            last = db.query(ScalpBoardLog).filter(ScalpBoardLog.kind == "snapshot").order_by(ScalpBoardLog.id.desc()).first()
            if last is not None:
                rows = (db.query(ScalpBoardLog).filter(ScalpBoardLog.kind == "snapshot", ScalpBoardLog.day == last.day)
                        .order_by(ScalpBoardLog.id.desc()).limit(400).all())
                latest_ts = max(r.ts for r in rows)
                pick = [r for r in rows if r.ts == latest_ts]
                mk = lambda r: {"symbol": r.symbol, "name": r.symbol, "side": r.side, "rank": r.rank, "strength": r.strength,
                                "conviction": r.conviction, "ltp": r.ltp, "open": r.day_open, "vwap": r.vwap,
                                "zone_status": r.zone_status, "sector": "Other", "is_fno": False, "change_pct": None,
                                "turnover": 0, "profile": [], "spark": [], "in_position": False}
                payload["bullish"] = sorted([mk(r) for r in pick if r.side == "bull"], key=lambda x: x["rank"] or 999)
                payload["bearish"] = sorted([mk(r) for r in pick if r.side == "bear"], key=lambda x: x["rank"] or 999)
                payload["stale"] = True
                payload["stale_day"] = last.day
        except Exception as e:  # noqa: BLE001
            logger.debug("board: last-session fallback unavailable (%s)", e)
    return payload


@app.get("/board/{symbol}")
def board_symbol(symbol: str, db: Session = Depends(get_db)):
    """Popup payload for one symbol (5-minute candles, VWAP, zones, levels, R:R) with the held-position overlay."""
    if not config.BOARD_ENABLED:
        raise HTTPException(status_code=404, detail="market board disabled (BOARD_ENABLED=0)")
    from screening import board
    sym = symbol.upper().replace(".NS", "").replace(".BO", "").strip()
    held = None
    try:
        pos = (db.query(ScalpPosition).filter(ScalpPosition.symbol == sym)
               .filter(ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED"))).first())
        if pos is not None:
            held = {"entry": pos.entry_price, "stop": pos.stop_price, "target": pos.target_price, "quantity": pos.quantity}
    except Exception as e:  # noqa: BLE001
        logger.debug("board: position overlay for %s unavailable (%s)", sym, e)
    view = board.symbol_view(sym, held)
    if view is None:
        raise HTTPException(status_code=404, detail=f"no bars for {sym} today (untracked, illiquid or market closed)")
    try:                                                    # round 559 (P8): liquidity facts for the popup badge; display only, a failure leaves the popup as it was
        from screening import liquidity_badge
        view["liquidity"] = liquidity_badge.build(sym)
    except Exception as e:  # noqa: BLE001
        logger.debug("board: liquidity badge for %s unavailable (%s)", sym, e)
    return view


@app.get("/dhan/account")
def dhan_account(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Dhan Account card for this dashboard — same shape as real-trade-
    service's GET /dhan/account (see auth/dhan_credentials_ro.connection_status
    docstring for why). Connection/token state is always available (DB-only,
    read from the row real-trade-service owns); funds is a live Dhan call
    that proves the shared token still actually works right now, not just
    that it hasn't expired on paper. A failed funds call does not hide the
    connection state — the dashboard can show "connected but funds call
    failed: <reason>" instead of going blank."""
    status = dhan_credentials_ro.connection_status(db)
    funds = None
    funds_error = None
    if status["connected"]:
        try:
            funds = dhan_client.get_funds(db, release_db=True)   # group 267: no pooled connection held during the Dhan call
        except Exception as e:
            funds_error = str(e)[:300]
    return {**status, "funds": funds, "funds_error": funds_error}


@app.get("/dhan/live-orders")
def dhan_live_orders(db: Session = Depends(get_db)):
    """Raw live Dhan super-order book — broker-side truth, not this
    service's own DB view. Mirrors real-trade-service's "Dhan Live" tab:
    lets you see exactly what Dhan itself thinks is happening (order/leg
    status, prices) independent of whatever `/positions` currently shows,
    which is useful for spotting a reconciliation lag or a leg that filled
    on Dhan's side before this service's next 10s poll picks it up.
    Read-only — no arm check needed (get_super_order_list itself doesn't
    require armed).

    AUDIT FIX (this session): the previous filter here relied entirely on
    Dhan echoing back a "tag" field ("SCALP" vs real-trade-service's
    untagged orders) — and in production Dhan's super-order-list response
    for this account/plan carries NO "tag" field on ANY order at all (see
    the "cannot distinguish this service's orders..." log line this
    produced), so that filter always fell through to its own documented
    last resort of showing every order from BOTH services unfiltered.
    That made this endpoint (and the Charges tab built on top of it)
    silently include real-trade-service's orders too, contaminating both.

    Fixed by making OUR OWN DB the authoritative filter instead of
    depending on anything Dhan chooses to echo back: every super order
    this service ever placed has its id recorded in
    ScalpPosition.dhan_super_order_id at entry time (orders/entry.py) — so
    a Dhan order only belongs in this view if its orderId matches one we
    actually placed ourselves. This works whether or not Dhan ever adds
    tag support, and can never fold in a real-trade-service order by
    mistake (real-trade-service's own ids are simply never in our table).
    The old tag-based check is kept only as a belt-and-suspenders extra:
    if Dhan DOES tag orders on some future account/plan, an order tagged
    "SCALP" is included even in the rare case our own DB row for it
    hasn't committed yet (e.g. a same-cycle race)."""
    try:
        orders = dhan_client.get_super_order_list(db, release_db=True)   # group 267: connection back to the pool first
    except Exception as e:
        logger.error("position-stocks: /dhan/live-orders fetch failed: %s", e, exc_info=True)
        raise HTTPException(status_code=502, detail=f"Dhan fetch failed: {e}")

    our_order_ids = {
        row[0] for row in
        db.query(ScalpPosition.dhan_super_order_id)
        .filter(ScalpPosition.dhan_super_order_id.isnot(None))
        .all()
    }

    def _is_ours(o) -> bool:
        if not isinstance(o, dict):
            return False
        if str(o.get("orderId") or "") in our_order_ids:
            return True
        # Fallback only — see docstring. Never the sole line of defense.
        return o.get("tag") == "SCALP"

    scalp_orders = [o for o in orders if _is_ours(o)]
    if not our_order_ids and not any(isinstance(o, dict) and "tag" in o for o in orders):
        # Neither our own DB nor Dhan's response gives us anything to filter
        # on (a genuinely fresh account with zero positions ever placed) —
        # showing nothing here is correct (we've placed nothing), not a bug,
        # but worth a clear log line instead of silently returning empty.
        logger.info(
            "position-stocks: /dhan/live-orders — no locally-tracked "
            "super-order ids yet and Dhan returned no 'tag' field either; "
            "showing zero orders (this service hasn't placed any yet)."
        )
    return {"count": len(scalp_orders), "orders": scalp_orders}


@app.post("/reconcile")
def reconcile_route(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Force an exit-reconciliation pass right now (same check the
    background loop runs every 10s) — useful right after a manual Dhan-side
    action, or to confirm a fill immediately instead of waiting for the
    next tick."""
    closed = reconcile.run_exit_reconciliation(db)
    return {"status": "ok", "positions_closed": closed}


# ── Manual controls (this session — "manual control to buy... and manual
# exit if needed") ────────────────────────────────────────────────────────
# Neither existed before: this service only ever bought what the screener
# proposed and only ever closed a position via its own bracket target/stop
# or the once-a-day EOD sweep. Both routes below reuse every safety gate
# the automatic path already has (see orders/entry.py::attempt_manual_entry
# and orders/eod_squareoff.py::close_position_now for the full reasoning)
# — a manual action is exactly as safe as an automatic one, just skipping
# the automatic SELECTION step, never any of the RISK checks.
class ManualBuyRequest(BaseModel):
    symbol: str
    quantity: Optional[int] = None  # None = size automatically, like an auto-entry would
    reason: Optional[str] = None    # E30: why you are buying (up to 300 characters). Optional; saved to the journal after the order is placed
    emotion: Optional[str] = None   # E30: one of orders/journal_notes.EMOTIONS. Optional


@app.post("/positions/manual/buy")
def manual_buy(
    body: ManualBuyRequest,
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    symbol = body.symbol.strip().upper()
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol is required")
    try:                                                   # E30: a bad reason / emotion is refused BEFORE any order is placed
        if config.JOURNAL_NOTES_ENABLED:                   # switch off (calibration page) = the note fields are ignored, the buy goes on
            _j_reason, _j_emotion = journal_notes.clean_reason(body.reason), journal_notes.clean_emotion(body.emotion)
        else:
            _j_reason = _j_emotion = None
    except journal_notes.JournalInputError as e:
        raise HTTPException(status_code=400, detail=str(e))

    ltp = ws_client.get_last_ltp(symbol)
    if not ltp or ltp <= 0:
        raise HTTPException(
            status_code=503,
            detail=(
                f"No live price available yet for {symbol} — this service only knows "
                "prices for symbols its own Angel One feed has ticked at least once. "
                "Wait a moment (if the market is open) or check the symbol spelling."
            ),
        )

    try:
        pos = attempt_manual_entry(db, symbol, ltp, quantity=body.quantity)
    except ManualEntryRejected as e:
        raise HTTPException(status_code=409, detail=str(e))

    journal_saved = None
    if _j_reason or _j_emotion:                            # E30: the order is already placed - a journal failure must never turn it into an error
        try:
            journal_notes.upsert(db, ScalpTradeJournal, pos, _j_reason, _j_emotion)
            journal_saved = True
        except Exception:  # noqa: BLE001
            logger.exception("journal note for manual buy %s not saved (the order itself was placed)", pos.id)
            journal_saved = False
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass

    return {
        "ok": True,
        "journal_saved": journal_saved,
        "id": pos.id,
        "symbol": pos.symbol,
        "quantity": pos.quantity,
        "entry_price": pos.entry_price,
        "target_price": pos.target_price,
        "stop_price": pos.stop_price,
        "dhan_super_order_id": pos.dhan_super_order_id,
    }


def _row_side(r) -> str:
    """E99: LONG | SHORT for the API. A legacy or unreadable side shows as LONG here (the exit code itself fails loudly on an unknown side)."""
    return "SHORT" if str(getattr(r, "side", "") or "").strip().upper() == "SHORT" else "LONG"


def _structure_view(raw):
    """group354: parsed scalp_positions.structure_json for the dashboard (None when absent / unreadable)."""
    if not raw:
        return None
    try:
        import json as _json
        v = _json.loads(raw)
        return v if isinstance(v, dict) else None
    except Exception:  # noqa: BLE001
        return None


@app.post("/positions/{position_id}/close")
def manual_close(
    position_id: int,
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Manual override — flatten one open scalp position right now,
    independent of whether its own bracket target/stop would currently
    trigger. See orders/eod_squareoff.py::close_position_now's docstring
    for the full mechanism (cancel the bracket legs, plain MARKET SELL,
    placeholder-then-reconcile for the real fill price)."""
    db.expire_all()  # pick up any concurrent reconcile-loop write before deciding
    pos = db.query(ScalpPosition).filter_by(id=position_id).first()
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found")

    try:
        result = close_position_now(db, pos)
    except ManualCloseRejected as e:
        raise HTTPException(status_code=409, detail=str(e))

    return {"ok": True, "status": "pending_broker_confirmation", **result}

# ── E30: trade journal notes (reason + feeling) ───────────────────────────────────────────────────────────────────────────────────────────
class JournalNoteRequest(BaseModel):
    reason: Optional[str] = None
    emotion: Optional[str] = None     # blank for both = remove the note


@app.put("/journal/notes/{position_id}")
def journal_put_note(
    position_id: int,
    body: JournalNoteRequest,
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Save (or, with both fields blank, remove) the reason and feeling for one trade. Works for any trade, manual or automatic, while the position
    row still exists; the note keeps its own snapshot afterwards. Descriptive only - nothing reads it to allow, block or size a trade."""
    if not config.JOURNAL_NOTES_ENABLED:
        raise HTTPException(status_code=409, detail="Journal notes are switched off (JOURNAL_NOTES_ENABLED, Real Money Calibration page)")
    try:
        reason, emotion = journal_notes.clean_reason(body.reason), journal_notes.clean_emotion(body.emotion)
    except journal_notes.JournalInputError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pos = db.query(ScalpPosition).filter_by(id=position_id).first()
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found (it may have been cleaned up after the retention window)")
    row = journal_notes.upsert(db, ScalpTradeJournal, pos, reason, emotion)
    return {"ok": True, "removed": row is None, "note": journal_notes.note_dict(row, iso_utc) if row is not None else None}


@app.get("/journal/notes")
def journal_list_notes(db: Session = Depends(get_db), limit: int = 200):
    """Newest-first notes, win rate / P&L by feeling over settled trades, and the recent MANUAL trades that have no note yet."""
    lim = max(1, min(int(limit), 1000))
    notes = db.query(ScalpTradeJournal).order_by(ScalpTradeJournal.updated_at.desc()).limit(lim).all()
    journal_notes.refresh_snapshots(db, ScalpTradeJournal, ScalpPosition, notes)
    recent = db.query(ScalpPosition).order_by(ScalpPosition.opened_at.desc()).limit(lim).all()
    summary = journal_notes.summarize(notes)
    return {
        "enabled": bool(config.JOURNAL_NOTES_ENABLED),
        "emotions": list(journal_notes.EMOTIONS),
        "max_reason": journal_notes.MAX_REASON,
        "notes": [journal_notes.note_dict(n, iso_utc) for n in notes],
        **summary,
        "manual_without_note": journal_notes.untagged_manual(recent, [n.position_id for n in notes]),
    }


# 2026-09-17 note: demat holdings deliberately do NOT get an endpoint here.
# This service's positions are intraday scalp trades (ScalpPosition) — a
# fundamentally different lifecycle from a CNC demat holding. real-trade-
# service already owns the full holdings story end-to-end: it imports every
# demat holding into its own trade_positions table every cycle
# (portfolio.import_broker_holdings), where it shows up under Real
# Automatic Trade -> Positions -> "Demat Positions" with the same manual
# Sell button and the same auto-pilot stop/target evaluation as any other
# tracked position. Putting a second, parallel holdings/sell path here
# would just split that single source of truth across two services for no
# benefit — real-trade-service is the one Dhan CNC account these came from.
