"""
real-trade-service — admin auth, DB schema, gate/arming state machine,
risk engine, Dhan credential storage, live Dhan account status, manual
trade ticket, automatic entry/exit cycle, and Auto-Pilot (a background
loop that runs that cycle on a timer so armed trading keeps working with
the dashboard closed — see execution/auto_pilot.py). Off by default per
mode; arming alone never causes it to run.
"""
from __future__ import annotations

# group442: stored switch overrides (Real Money Calibration page) go into os.environ BEFORE config is read. Never blocks boot.
import control.boot  # noqa: F401

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.orm import Session

import config
import models
import journal_notes
from risk_engine.effective_risk import effective_max_positions, effective_risk_pct, effective_risk_pct_in_force, market_state_risk_mult
from auth.admin_auth import (
    require_admin, require_admin_if_real, verify_admin_password, issue_session_token, AdminAuthError,
)
from auth import dhan_credentials
from audit.logger import log_action
from db import get_db, init_schema
from tz_utils import as_aware, iso_utc, is_market_open_ist, ist_today_str
from entry_engine import opening_guard as _opening_guard
from portfolio import broker_view
from portfolio.portfolio import (
    close_position as _pf_close_position,
    held_exposure_positions as _pf_held_exposure_positions,
    working_buy_symbols as _pf_working_buy_symbols,
    today_loss_streak as _pf_today_loss_streak,
    _maybe_reset_daily_pnl as _pf_maybe_reset_daily_pnl,
)
# BUG FIX (this session, found while verifying — pre-existing, unrelated to
# the day's actual ask): /risk-engine/check below uses AccountState,
# OrderIntent and risk_evaluate but this file never imported them — every
# call to that endpoint raised NameError. entry_engine.py/manual_engine.py
# already import these same three names from the same place for the same
# purpose; mirrored here.
from risk_engine.engine import AccountState, OrderIntent, evaluate as risk_evaluate
from execution import dhan_client, heat_state, shared_daily_pnl, shared_exposure, shared_symbol_lock

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("real-trade-service")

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

# group318: FastAPI deprecated @app.on_event. These two decorators keep what on_event did (handlers run in the order they
# are declared; an async handler is awaited, a sync one is called inline; a failing startup handler aborts boot) but run
# them from a lifespan. The decorated function is returned unchanged, so tests can still call it directly.
import contextlib as _contextlib
import inspect as _inspect

_STARTUP_HOOKS: list = []
_SHUTDOWN_HOOKS: list = []


def _on_startup(fn):
    _STARTUP_HOOKS.append(fn)
    return fn


def _on_shutdown(fn):
    _SHUTDOWN_HOOKS.append(fn)
    return fn


@_contextlib.asynccontextmanager
async def _lifespan(_app):
    for _h in list(_STARTUP_HOOKS):
        _r = _h()
        if _inspect.isawaitable(_r):
            await _r
    yield
    for _h in list(_SHUTDOWN_HOOKS):
        _r = _h()
        if _inspect.isawaitable(_r):
            await _r


async def _commit_off_loop(db) -> None:
    """group319: db.commit() from an `async def` route used to run ON the shared event loop, so one slow commit
    (remote Oracle/Neon round trip) stalled /health and every other route. The trading engine ticks already run on their
    own worker threads (auto_pilot.py note 4); these operator routes did not. A Session is used by one request at a time,
    so handing it to a worker thread for the commit is safe (same pattern as the other to_thread routes here)."""
    import asyncio as _aio
    await _aio.to_thread(db.commit)


def _offload(fn):
    """round 661 (D7): the route body is plain blocking code (SQLAlchemy / Dhan HTTP). Run it in a worker thread so one slow or
    stalled DB call (8 s timeouts seen) can no longer freeze /health and every other route on the shared event loop. The wrapper
    stays a coroutine function, so callers and tests that await / asyncio.run(...) the handler are unchanged, and functools.wraps
    keeps the signature FastAPI reads for Depends()/Query()/Path()."""
    import functools

    @functools.wraps(fn)
    async def _wrapper(*args, **kwargs):
        return await run_in_threadpool(fn, *args, **kwargs)
    return _wrapper


async def _db_off_loop(fn, *args, **kwargs):
    """round 665 (D7c): run ONE blocking DB/HTTP step of a route that also awaits something (live prices, self-heal) in a worker thread,
    so a stalled query (8 s DPY-4024 seen) no longer freezes /health and every other route. The route stays `async def`; only the blocking
    step moves. A Session is used by one request at a time and the awaits run in sequence, so the hand-off is safe. Kill-switch for the
    VM: set ROUTES_DB_OFF_LOOP=0 in .env and recreate real-trade-service to run every step inline exactly as before round 665."""
    import os as _os
    if _os.environ.get("ROUTES_DB_OFF_LOOP", "1").strip().lower() in ("0", "false", "no", "off"):
        return fn(*args, **kwargs)
    return await run_in_threadpool(fn, *args, **kwargs)


app = FastAPI(title="Stockky Real Automatic Trade", version="0.1.0-phase1", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # tightened at the gateway/proxy layer, same as other Stockky services
    allow_methods=["*"],
    allow_headers=["*"],
)

# group442: Real Money Calibration switches (GET/POST/DELETE /control/..., admin session required). See control/kit.py.
from control import kit as _control_kit  # noqa: E402
from control.catalog import CATALOG as _CONTROL_CATALOG  # noqa: E402

try:  # a bug in the control page must never stop the trading service from booting
    _control = _control_kit.Controller("real-trade-service", _CONTROL_CATALOG, restart_hint="docker compose restart real-trade-service")
    _control_kit.mount(app, _control, require_admin)
except Exception as _control_err:  # noqa: BLE001
    logging.getLogger(__name__).error("group442: control routes NOT mounted (%s: %s) - the service keeps running without the Calibration page", type(_control_err).__name__, _control_err)

# E738: read-only /kira/* routes for the KIRA assistant (GET only, KIRA_READ_KEY; see kira_router.py).
try:
    from kira_router import router as _kira_router
    app.include_router(_kira_router)
except Exception as _kira_err:  # noqa: BLE001 - same rule as the control page: never stop the trading service from booting
    logging.getLogger(__name__).error("E738: KIRA routes NOT mounted (%s: %s)", type(_kira_err).__name__, _kira_err)


@_on_startup
async def _boot_forensics_startup():
    """Session 72 (#2): classify why the previous process ended (OOM SIGKILL vs clean restart vs recreate)."""
    try:
        import boot_forensics
        boot_forensics.record_boot("real-trade-service")
        from auth.admin_auth import log_auth_config
        log_auth_config("real-trade-service")
    except Exception as _bf:
        logger.debug("boot_forensics unavailable: %s", _bf)


@_on_shutdown
async def _boot_forensics_shutdown():
    try:
        import boot_forensics
        boot_forensics.mark_clean_shutdown()
    except Exception:
        pass


@_on_shutdown
async def _log_retention_shutdown():
    """round 658: ask the nightly retention thread to stop (it is a daemon thread; this just ends its loop cleanly)."""
    try:
        import log_retention
        log_retention.stop()
    except Exception:
        pass


@_on_shutdown
async def _write_behind_shutdown():
    """A3: drain the evidence-row queue before exit (time-boxed; a DB that is timing out leaves the rows, which is acceptable)."""
    try:
        import asyncio as _aio
        import write_behind
        await _aio.to_thread(write_behind.flush, 4.0)
        write_behind.stop()
    except Exception:
        pass


@_on_startup
async def _tm_gate_startup() -> None:
    """E115: Time Machine live picker - worker + timer threads (idle when TM_GATE_MODE=off). Never fatal."""
    try:
        from entry_engine import tm_gate as _tmg
        _tmg.start()
    except Exception as _e:  # noqa: BLE001
        logger.warning("time machine gate did not start (%s)", _e)


@_on_shutdown
def _tm_gate_shutdown() -> None:
    try:
        from entry_engine import tm_gate as _tmg
        _tmg.stop()
    except Exception:  # noqa: BLE001
        pass


@_on_startup
async def startup() -> None:
    # Auto-Pilot (2026-08-27): a single asyncio background task IS started
    # here — execution/auto_pilot.py — but it is inert by default. It only
    # ever acts on a mode that is BOTH armed AND has auto_pilot_enabled=True
    # (off by default for every mode, see models.TradeGateState), so simply
    # booting this service does not cause anything to trade on its own.
    # /cycle/run/{mode} remains available as a manual trigger regardless of
    # whether auto-pilot is on for that mode.
    errors = config.startup_config_errors()
    if errors:
        # Fail loud, not silent: booting "successfully" without these would
        # mean a /login route that can never succeed, or credentials that
        # can't be safely stored — worse than not booting at all.
        for e in errors:
            logger.error("CONFIG ERROR: %s", e)
        raise RuntimeError(f"real-trade-service refusing to start: {'; '.join(errors)}")
    init_schema()
    try:
        import wait_dedupe as _wd_probe
        _wd_probe.install_insert_probe()         # round 683 probe + round 684 before_flush catch-all: WAIT rows that bypass divert_pending_waits are now checked (status "unchecked", "caught_dropped")
    except Exception:  # noqa: BLE001
        pass
    _seed_defaults()
    _migrate_risk_defaults()
    _migrate_risk_default_e46()
    # 2026-09-02 Short-Term Trading Upgrade (resilience 3.1): compare the
    # last per-cycle open-positions snapshot (resilience/local_cache.py)
    # against live DB state. Never auto-corrects — just logs a
    # RECONCILE_MISMATCH audit event if a DB hiccup around the last
    # shutdown/restart caused the two to diverge, so a human can confirm
    # Dhan's own broker state is the source of truth.
    try:
        from db import get_session_factory
        from resilience.local_cache import reconcile_on_startup
        _Session = get_session_factory()
        _db = _Session()
        try:
            reconcile_on_startup(_db)
        finally:
            _db.close()
    except Exception as _e:
        logger.debug("startup position reconcile failed (non-fatal): %s", _e)
    # ATR cache persistence (2026-09-12): warm market_feed's in-memory ATR
    # cache from the last snapshot so a restart doesn't cold-miss every
    # symbol and trigger a concurrent-history-fetch storm (495s cycles).
    # Same pattern/session handling as the reconcile step above — non-fatal,
    # a missing/failed snapshot just means a normal cold start.
    try:
        from db import get_session_factory as _get_session_factory_atr
        from market_feed.feed import load_atr_cache_from_db
        _Session2 = _get_session_factory_atr()
        _db2 = _Session2()
        try:
            load_atr_cache_from_db(_db2)
        finally:
            _db2.close()
    except Exception as _e:
        logger.debug("startup ATR cache warm failed (non-fatal): %s", _e)
    # 2026-10-06 (group 183b): restore the dead-symbol (group 160) and no-daily-history (group 172) pauses that were
    # still running when the service stopped, so a restart does not ask about each of those symbols again.
    # Non-fatal; PAUSE_STATE_PERSIST=0 keeps them per-process.
    try:
        from db import get_session_factory as _get_session_factory_pause
        from market_feed.feed import load_dead_symbols_from_db
        from candidate_engine.candidates import load_nohist_from_db
        _db3 = _get_session_factory_pause()()
        try:
            load_dead_symbols_from_db(_db3)
            load_nohist_from_db(_db3)
        finally:
            _db3.close()
    except Exception as _e:
        logger.debug("startup pause-state restore failed (non-fatal): %s", _e)
    # 2026-10-06 (group 179): load the Dhan security list in the background so the first order after a restart
    # does not wait for the download. Non-fatal; DHAN_SECURITY_WARM_ENABLED=0 turns it off.
    try:
        from execution import dhan_client as _dhan_client_warm
        _dhan_client_warm.start_security_warm_task()
    except Exception as _e:
        logger.debug("startup Dhan security warm-up not started (non-fatal): %s", _e)
    # group356: background evaluator that fills in what each stored structure observation did over the next 1/5/10/20 sessions.
    # Read-only evidence, runs history HTTP + DB on a worker thread, never raises into boot; STRUCTURE_OBS_ENABLED=false makes it a no-op.
    try:
        import asyncio as _aio_obs
        from db import get_session_factory as _get_session_factory_obs
        from entry_engine import structure_observation as _struct_obs
        if getattr(config, "STRUCTURE_OBS_ENABLED", True):
            globals()["_STRUCT_OBS_TASK"] = _aio_obs.get_running_loop().create_task(
                _struct_obs.run_loop(_get_session_factory_obs()))
    except Exception as _e:
        logger.debug("startup structure observation loop not started (non-fatal): %s", _e)
    # round 206: the regime constants re-set themselves from the index over 7 horizons, volatility and recent closed trades.
    # Worker-thread refresh every REGIME_ADAPTIVE_REFRESH_S; REGIME_ADAPTIVE_MODE=off = the static values, never raises into boot.
    try:
        import asyncio as _aio_ra
        from db import get_session_factory as _get_session_factory_ra
        import regime_adaptive as _regime_adaptive
        if _regime_adaptive.mode() == "live":
            globals()["_REGIME_ADAPTIVE_TASK"] = _aio_ra.get_running_loop().create_task(
                _regime_adaptive.run_loop(_get_session_factory_ra()))
    except Exception as _e:
        logger.debug("startup regime adaptive loop not started (non-fatal): %s", _e)
    from execution import auto_pilot
    auto_pilot.start()
    # round 658: nightly retention of repeated evidence rows (old WAIT decisions, old HOLD exit rows), outside market hours only.
    # LOG_RETENTION_ENABLED=0 turns it off; the thread never raises into boot.
    try:
        import log_retention as _log_retention
        _log_retention.start()
    except Exception as _e:
        logger.debug("startup log retention not started (non-fatal): %s", _e)
    # Adaptive threshold staleness check — logs + Telegram warning if any
    # regime-dependent constant is older than ADAPTIVE_STALE_THRESHOLD_DAYS.
    # round 512: defer_until_snapshot=True runs the check after regime_adaptive's first snapshot (45 s after boot) instead of at once,
    # otherwise every restart flagged the five self-managed constants as stale.
    try:
        from adaptive_thresholds import startup_staleness_warning
        startup_staleness_warning(defer_until_snapshot=True)
    except Exception as _e:
        logger.debug("adaptive staleness check failed (non-fatal): %s", _e)
    # round 512: weekly automatic market research (Saturday 09:00 IST, catch-up when the last good run is older than 8 days). MARKET_RESEARCH_WEEKLY=off stops it.
    try:
        import asyncio as _aio_mr
        from db import get_session_factory as _get_session_factory_mr
        import market_research as _market_research
        globals()["_MARKET_RESEARCH_TASK"] = _aio_mr.get_running_loop().create_task(
            _market_research.run_loop(_get_session_factory_mr()))
    except Exception as _e:
        logger.debug("startup market research loop not started (non-fatal): %s", _e)
    # group341: with BROKER_STOP_ENABLED off, REAL positions are protected only by this process's own exit loop (8 s). If the container is
    # killed (OOM, redeploy) or the network drops, nothing at the broker stops a loss. Say so loudly at boot instead of leaving it to a doc.
    try:
        import config as _cfg
        if not getattr(_cfg, "BROKER_STOP_ENABLED", False):
            logger.warning("SAFETY: BROKER_STOP_ENABLED is off - REAL positions have NO broker-side stop-loss, only this service's software exit loop. "
                           "Set BROKER_STOP_ENABLED=true in .env once you have confirmed it on a small position.")
        # A2: say it on Telegram too (a log line is easy to miss), and flag a non-persistent override store.
        try:
            from control.kit import Store as _CtlStore
            _persistent = bool(_CtlStore().persistent)
        except Exception:  # noqa: BLE001
            _persistent = None
        from execution.broker_stop import boot_safety_message as _bsm
        _msg = _bsm(bool(getattr(_cfg, "BROKER_STOP_ENABLED", False)), _persistent)
        if _msg:
            from notifier import notify_fire_and_forget as _nff
            _nff(_msg)
    except Exception as _e:  # noqa: BLE001
        logger.debug("broker-stop startup check failed (non-fatal): %s", _e)
    logger.info("real-trade-service ready (adaptive thresholds + all improvements active)")


@_on_shutdown
async def shutdown() -> None:
    # Best-effort final ATR cache flush (2026-09-12) so a graceful stop/deploy
    # doesn't lose the up-to-_ATR_FLUSH_EVERY-1 most recent ATR updates that
    # hadn't hit the periodic flush threshold yet. Non-fatal — an interrupted
    # or failed flush just falls back to the periodic in-loop flush / next
    # cold-start behaviour, same safety net as everywhere else in this file.
    try:
        from db import get_session_factory as _get_session_factory_atr
        from market_feed.feed import flush_atr_cache_to_db
        _Session3 = _get_session_factory_atr()
        _db3 = _Session3()
        try:
            flush_atr_cache_to_db(_db3)
        finally:
            _db3.close()
    except Exception as _e:
        logger.debug("shutdown ATR cache flush failed (non-fatal): %s", _e)


def _seed_defaults() -> None:
    """One-time seed of DEMO/REAL account, risk-config, and gate-state rows
    if they don't exist yet. Never overwrites an existing row (admin-edited
    risk config must survive restarts)."""
    from db import get_session_factory
    Session = get_session_factory()
    db = Session()
    try:
        for mode in ("DEMO", "REAL"):
            if not db.query(models.TradeGateState).filter_by(mode=mode).first():
                gate_kwargs = {"mode": mode}
                if mode == "DEMO":
                    # DEMO is open by design (2026-08-25) — pre-satisfy the
                    # admin/risk-config gates permanently so /arm/DEMO needs
                    # nothing beyond the call itself. REAL still starts with
                    # every gate False, walked in order as before.
                    gate_kwargs.update(
                        admin_authenticated=True,
                        admin_authenticated_at=datetime.now(timezone.utc),
                        admin_session_expires_at=None,  # never expires for DEMO — see _check_and_expire_gates
                        risk_config_confirmed=True,
                        risk_config_confirmed_at=datetime.now(timezone.utc),
                    )
                db.add(models.TradeGateState(**gate_kwargs))
            if not db.query(models.TradeRiskConfig).filter_by(mode=mode).first():
                db.add(models.TradeRiskConfig(
                    mode=mode,
                    risk_per_trade_pct=config.DEFAULT_RISK_PER_TRADE_PCT,
                    max_daily_loss_pct=config.DEFAULT_MAX_DAILY_LOSS_PCT,
                    max_concurrent_positions=config.DEFAULT_MAX_CONCURRENT_POSITIONS,
                    max_portfolio_risk_pct=config.DEFAULT_MAX_PORTFOLIO_RISK_PCT,
                    stale_data_seconds=config.DEFAULT_STALE_DATA_SECONDS,
                    max_tick_volatility_mult=config.DEFAULT_MAX_TICK_VOLATILITY_MULT,
                    updated_by="system-seed",   # E47: a never-edited row follows the calibration page (risk_engine/effective_risk.py)
                ))
            if not db.query(models.TradeAccount).filter_by(mode=mode).first():
                capital = config.DEFAULT_DEMO_CAPITAL if mode == "DEMO" else 0.0
                db.add(models.TradeAccount(
                    mode=mode, starting_capital=capital, current_equity=capital, cash_available=capital,
                    pnl_last_reset_date=ist_today_str(),
                ))
        db.commit()
    finally:
        db.close()


# 2026-09-21 (session79 cold-start audit): _seed_defaults() above only ever
# INSERTS a row when one doesn't exist yet — by design, so an admin's live
# edits always survive a restart. That's correct for admin-made changes,
# but it means a row seeded back when DEFAULT_RISK_PER_TRADE_PCT was still
# 1.0 stays frozen at 1.0 forever, even after this file raises the default
# to 5.0 — changing config.py's constant does nothing to an already-created
# DB row. This is a ONE-TIME, narrowly-targeted correction: it only ever
# touches a row that is STILL EXACTLY at the specific old default value
# (1.0), and only sets it to the new default (config.DEFAULT_RISK_PER_TRADE_
# PCT). It never fires again once a row has moved off 1.0 — whether because
# this migration already changed it, or because an admin explicitly set it
# to something else (including back to 1.0 on purpose) — so it can never
# clobber a deliberate admin choice made after the first time this code
# runs. Safe to leave in permanently; it becomes a no-op for both modes
# after the first successful boot post-deploy.
_OLD_DEFAULT_RISK_PER_TRADE_PCT = 1.0


def _migrate_risk_defaults() -> None:
    from db import get_session_factory
    Session = get_session_factory()
    db = Session()
    try:
        changed = False
        for mode in ("DEMO", "REAL"):
            risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
            if risk is None:
                continue
            if risk.risk_per_trade_pct == _OLD_DEFAULT_RISK_PER_TRADE_PCT:
                old = risk.risk_per_trade_pct
                risk.risk_per_trade_pct = config.DEFAULT_RISK_PER_TRADE_PCT
                risk.updated_at = datetime.now(timezone.utc)
                risk.updated_by = "system-migration-session79"
                changed = True
                logger.info(
                    "real-trade: migrated %s risk_per_trade_pct %.2f%% -> %.2f%% "
                    "(session79 cold-start fix — old value was still the stale "
                    "1.0%% seed default)", mode, old, risk.risk_per_trade_pct,
                )
        if changed:
            db.commit()
    finally:
        db.close()


# E46 (2026-10-23): the shipped default moved 5.0 -> 2.0. Same one-time idea as above, but narrower: a row is only moved when it is exactly
# the OLD default AND nobody edited it (updated_by empty or one of our own migration tags). A row an admin saved (even at 5.0 on purpose)
# carries that admin's name and is never touched. After the first boot it is a no-op.
_E46_OLD_DEFAULT_RISK_PER_TRADE_PCT = 5.0
_E46_SYSTEM_TAGS = ("", "system-seed", "system-migration-session79")   # None / empty = a legacy row nobody tagged


def _migrate_risk_default_e46() -> None:
    from db import get_session_factory
    Session = get_session_factory()
    db = Session()
    try:
        changed = False
        for mode in ("DEMO", "REAL"):
            risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
            if risk is None:
                continue
            if risk.risk_per_trade_pct != _E46_OLD_DEFAULT_RISK_PER_TRADE_PCT:
                continue
            if (risk.updated_by or "") not in _E46_SYSTEM_TAGS:
                continue
            if float(config.DEFAULT_RISK_PER_TRADE_PCT) == _E46_OLD_DEFAULT_RISK_PER_TRADE_PCT:
                continue   # operator pinned 5.0 via env: nothing to move
            old = risk.risk_per_trade_pct
            risk.risk_per_trade_pct = config.DEFAULT_RISK_PER_TRADE_PCT
            risk.updated_at = datetime.now(timezone.utc)
            risk.updated_by = "system-migration-e46"
            changed = True
            logger.info("real-trade: migrated %s risk_per_trade_pct %.2f%% -> %.2f%% (E46 default change; row was never edited by an admin)",
                        mode, old, risk.risk_per_trade_pct)
        if changed:
            db.commit()
    finally:
        db.close()


# ── Request/response models ─────────────────────────────────────────────────
class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class ConnectDhanRequest(BaseModel):
    client_id: str
    access_token: str


class RiskConfigUpdate(BaseModel):
    mode: str
    risk_per_trade_pct: Optional[float] = None
    max_daily_loss_pct: Optional[float] = None
    # 2026-09-18 fix (follow-on item #5): None keeps whatever's already on
    # the row (or the config.py/env-var default when never set) — same
    # exclude_none semantics every other field on this model already has.
    min_trade_value: Optional[float] = None
    min_edge_to_cost_ratio: Optional[float] = None
    # 2026-09-21 (session79): flat rupee ceiling on a single trade's
    # position value — see config.MAX_TRADE_VALUE / risk_engine/engine.py
    # §5c-ii. Same None-keeps-existing-value semantics as every other field
    # on this model.
    max_trade_value: Optional[float] = None
    max_concurrent_positions: Optional[int] = None
    max_portfolio_risk_pct: Optional[float] = None
    stale_data_seconds: Optional[int] = None
    max_tick_volatility_mult: Optional[float] = None
    allow_pyramiding: Optional[bool] = None


class FeatureToggleRequest(BaseModel):
    """Body for POST /features/{mode} — flip ONE scheduled-automation feature
    on or off for a mode. feature must be one of the three known keys; enabled
    is the desired per-mode state, which takes effect immediately (this is
    the sole gate — no env kill-switch anymore)."""
    feature: str   # "prepick" | "enter_at_open" | "eod_squareoff" | "eod_signal_scan"
    enabled: bool


# ── Gate helpers ─────────────────────────────────────────────────────────────
def _gate(db: Session, mode: str) -> models.TradeGateState:
    row = db.query(models.TradeGateState).filter_by(mode=mode).first()
    if row is None:
        raise HTTPException(status_code=500, detail=f"Gate state missing for mode={mode} (schema not seeded).")
    return row


def _disarm(db: Session, mode: str, reason: str, actor: str = "system") -> None:
    gate = _gate(db, mode)
    was_armed = gate.armed
    gate.armed = False
    gate.disarmed_reason = reason
    gate.updated_at = datetime.now(timezone.utc)
    db.commit()
    if was_armed:
        log_action(db, actor=actor, action="DISARMED", detail=reason, mode=mode)


def _check_and_expire_gates(db: Session, mode: str) -> models.TradeGateState:
    """Called at the top of every gate-status read — expires the admin
    session gate and the Dhan token gate independently, per the plan's
    'each gate can expire on its own' design. Never re-arms anything; only
    ever tightens state.

    2026-08-28: admin-session expiry (dashboard tab idle/backgrounded past
    SESSION_IDLE_TIMEOUT_MINUTES, or closed) no longer disarms. Auto-Pilot
    is meant to keep trading through market hours with nobody watching the
    dashboard — see execution/auto_pilot.py's docstring — so tying `armed`
    to a UI login session directly worked against that. admin_authenticated
    still expires here (so arming, risk-config changes, and other mutating
    admin routes still require a fresh login), it just no longer drags
    `armed` down with it. The Dhan-token-expiry branch below still disarms:
    that one is load-bearing — an actually-expired Dhan token means the
    next order placement WILL fail at the broker, so continuing to run a
    cycle against it isn't "unattended trading", it's "guaranteed rejected
    orders", which is what the REJECTED rows on the Orders tab were."""
    gate = _gate(db, mode)
    now = datetime.now(timezone.utc)

    if gate.admin_authenticated and gate.admin_session_expires_at and now > as_aware(gate.admin_session_expires_at):
        gate.admin_authenticated = False
        db.commit()

    if mode == "REAL" and gate.dhan_connected:
        cred = db.query(models.TradeCredential).first()
        if cred is None or not dhan_credentials.is_token_valid(cred):
            gate.dhan_connected = False
            if gate.armed:
                _disarm(db, mode, "Dhan access token expired")
            db.commit()

    return gate





# ── Routes: health / status ─────────────────────────────────────────────────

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
async def health():
    return {"ok": True, "service": config.SERVICE_NAME, "phase": "1", "structure_engine": _structure_engine_info()}


@app.get("/ops/db-latency")
def ops_db_latency():
    """group378: Oracle latency for this service - per-engine connect / execute count, avg, p50, p95, max, the last slow
    statement, pool state and keep-warm counters (same shape as the api-gateway endpoint). Sync route: FastAPI runs it in
    its threadpool, so it never blocks the event loop."""
    try:
        import oracle_compat
        return oracle_compat.latency_snapshot()
    except Exception as e:  # noqa: BLE001
        return {"enabled": False, "error": str(e)[:160]}


@app.get("/open-cues/status")
def open_cues_status():
    """E285 round 102: today's 08:30 overseas-cue reading (Asia + US futures), the weak / very weak level and the size multiplier now in force."""
    from entry_engine import open_cues
    m, why = open_cues.multiplier()
    return {**open_cues.status(), "multiplier_now": m, "reason_now": why}


@app.get("/preopen/status")
def preopen_status():
    """group331: today's 09:08 pre-open snapshot - passes done, per-pass coverage (queued / priced / fresh gaps) and the biggest gaps."""
    from entry_engine import preopen
    return preopen.status()


@app.get("/pullback-rearm")
def pullback_rearm_route():
    """2026-10-19: symbols refused for chasing and waiting for a pullback re-arm (what each is waiting on), active waivers, today's attempts. Read-only."""
    from entry_engine import pullback_rearm
    return pullback_rearm.status()


@app.get("/status/{mode}")
@_offload
def gate_status(mode: str, db: Session = Depends(get_db)):
    """Public-ish (no admin auth) — the dashboard needs to render 🔴/🟢
    badges before login. Returns only booleans/timestamps, never anything
    secret."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _check_and_expire_gates(db, mode)
    account = db.query(models.TradeAccount).filter_by(mode=mode).first()
    # BUG FIX (this session): this route bypasses portfolio.get_account(),
    # which is where the realized_pnl_today lazy daily-reset normally
    # happens — apply it here too, since this is the exact field
    # position-stocks-service's sync_peer_pnl() reads off this endpoint,
    # and what the dashboard displays as "today's" P&L.
    if account is not None:
        _pf_maybe_reset_daily_pnl(db, account)
    risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
    return {
        "mode": mode,
        "admin_authenticated": gate.admin_authenticated,
        "dhan_connected": gate.dhan_connected if mode == "REAL" else None,
        "risk_config_confirmed": gate.risk_config_confirmed,
        "armed": gate.armed,
        "disarmed_reason": gate.disarmed_reason,
        # BUG FIX (2026-09-01): was a direct `gate.auto_pilot_enabled` read.
        # auto_pilot_enabled/auto_pilot_enabled_at are additive-migration
        # columns too (_ensure_gate_state_columns, same as the three
        # scheduled_automation fields right below) — the 2026-09-01 audit
        # fixed the migration-race getattr gap for those three but missed
        # this one, which is exactly the same class of column added the
        # same way. getattr(..., default) here for the same reason.
        "auto_pilot_enabled": bool(getattr(gate, "auto_pilot_enabled", False)),
        # Scheduled automation (2026-08-31; env-gate removed 2026-09-01): the
        # three optional time-of-day features. `enabled` is the per-mode UI
        # toggle (this DB row) — it is now the SOLE on/off authority; a
        # feature fires once it's enabled here AND the mode is armed. There
        # used to also be a process-level `env_on` kill-switch surfaced here
        # (config, set on Render) that the dashboard would warn about if
        # unset; it's been removed so the toggle alone gives full control,
        # with no separate server-side flag to also set.
        # getattr(..., default) throughout this block, not direct attribute
        # access: on first boot against an existing DB, the additive
        # migration for these columns runs in init_schema() but this ORM
        # instance may already be constructed against the old mapping, so
        # SQLAlchemy can return None (or raise) for the not-yet-migrated
        # columns. Matches the pattern _schedule_tick already uses in
        # auto_pilot.py for the *_enabled reads.
        "scheduled_automation": {
            "prepick": {
                "enabled": bool(getattr(gate, "prepick_enabled", False)),
                "time_ist": config.PREPICK_TIME_IST,
                "last_run": getattr(gate, "prepick_last_run", None),
            },
            "enter_at_open": {
                "enabled": bool(getattr(gate, "enter_at_open_enabled", False)),
                "time_ist": config.ENTER_AT_OPEN_TIME_IST,
                "effective_time_ist": _opening_guard.enter_at_open_time(mode).strftime("%H:%M"),   # group 220
                "last_run": getattr(gate, "enter_at_open_last_run", None),
            },
            "eod_squareoff": {
                "enabled": bool(getattr(gate, "eod_squareoff_enabled", False)),
                "time_ist": config.EOD_SQUAREOFF_TIME_IST,
                "last_run": getattr(gate, "eod_squareoff_last_run", None),
            },
            # 2026-09-10 (session22, user request): fourth scheduled feature —
            # see execution/auto_pilot.py's _eod_signal_scan / models.py's
            # TradeCandidate.overnight_priority. Same getattr(...) posture as
            # the three above for the same additive-migration reason.
            "eod_signal_scan": {
                "enabled": bool(getattr(gate, "eod_signal_scan_enabled", False)),
                "time_ist": config.EOD_SIGNAL_SCAN_TIME_IST,
                "last_run": getattr(gate, "eod_signal_scan_last_run", None),
            },
            # 2026-09-17 (session56): after-hours news scan. No last_run date
            # (runs every interval during the window, not once-per-day like
            # the four above — see models.py + auto_pilot._afterhours_scan_loop).
            "afterhours_news_scan": {
                "enabled": bool(getattr(gate, "afterhours_news_scan_enabled", False)),
                "window_ist": f"{config.AFTERHOURS_SCAN_START_IST}–{config.AFTERHOURS_SCAN_END_IST}",
                "interval_seconds": config.AFTERHOURS_SCAN_OFFHOURS_INTERVAL_SECONDS,  # legacy key = off-hours cadence
                "offhours_interval_seconds": config.AFTERHOURS_SCAN_OFFHOURS_INTERVAL_SECONDS,
                "ramp_window_ist": f"{config.AFTERHOURS_SCAN_RAMP_START_IST}–{config.AFTERHOURS_SCAN_RAMP_END_IST}",
                "ramp_interval_seconds": config.AFTERHOURS_SCAN_RAMP_INTERVAL_SECONDS,
                "intraday_news_window_ist": f"{config.INTRADAY_NEWS_START_IST}–{config.INTRADAY_V2_END_IST if config.AFTERHOURS_CADENCE_V2 else config.INTRADAY_NEWS_END_IST}",
                "intraday_news_interval_seconds": config.INTRADAY_V2_SLOW_INTERVAL_SECONDS if config.AFTERHOURS_CADENCE_V2 else config.INTRADAY_NEWS_INTERVAL_SECONDS,
                "intraday_news_fast_interval_seconds": config.INTRADAY_V2_FAST_INTERVAL_SECONDS if config.AFTERHOURS_CADENCE_V2 else None,   # E272 round 7: 09:00-09:20
                "intraday_event_source": config.INTRADAY_EVENT_SOURCE,
                "intraday_event_veto": config.INTRADAY_EVENT_VETO,
                "intraday_event_trigger": config.INTRADAY_EVENT_TRIGGER,
                "finalize_time_ist": config.AFTERHOURS_FINALIZE_TIME_IST,
                "max_candidates": config.AFTERHOURS_SCAN_MAX_NEXTDAY_CANDIDATES,
                # 2026-09-17 (session58, user request): manual-trigger
                # verification — set by EVERY tick (scheduled or manual), so
                # this reflects whichever ran most recently. getattr(...)
                # default for the same additive-migration reason as
                # everything else in this block.
                "last_run_at": (
                    getattr(gate, "afterhours_scan_last_run_at", None).isoformat()
                    if getattr(gate, "afterhours_scan_last_run_at", None) else None
                ),
                "last_run_ok": getattr(gate, "afterhours_scan_last_run_ok", None),
            },
            # 2026-09-18 fix (user report: "no new toggle shows"). Not a
            # separate scheduled time of its own — it modifies what
            # eod_squareoff does at ITS scheduled time (hold a narrow,
            # capped subset overnight instead of flattening everything —
            # see execution/auto_pilot.py's _select_overnight_holds). No
            # time_ist/last_run of its own for that reason; the frontend
            # renders it as a plain on/off row instead of the time-stamped
            # shape the others use. Defaults True — see this column's
            # models.py docstring for why.
            "overnight_hold": {
                # 2026-10-20: effective value = config switch (Real Money Calibration page) AND gate row, same as
                # auto_pilot._overnight_hold_enabled, so this row never shows ON while the page has it OFF.
                "enabled": bool(config.OVERNIGHT_HOLD_ENABLED) and bool(getattr(gate, "overnight_hold_enabled", True)),
                "config_enabled": bool(config.OVERNIGHT_HOLD_ENABLED),
                "gate_enabled": bool(getattr(gate, "overnight_hold_enabled", True)),
            },
        },
        "account": {
            "starting_capital": account.starting_capital if account else None,
            "current_equity": account.current_equity if account else None,
            "cash_available": account.cash_available if account else None,
            "realized_pnl_today": account.realized_pnl_today if account else None,
            # 2026-09-09: was already tracked in the DB (record_real_exit_fill
            # increments it on every closed trade) but never sent to the
            # frontend — realized_pnl_today resets daily, so there was no
            # field anywhere giving an all-time realized total. Needed for
            # the dashboard's new invested/current-value/total-P&L summary
            # (see RealAutoTrade.tsx's PortfolioSummary component).
            "realized_pnl_total": account.realized_pnl_total if account else None,
        },
        # round 226: today's realized P&L of the whole Dhan account (this engine + position-stocks), display only
        "account_wide": (shared_daily_pnl.account_wide_today(db, account.realized_pnl_today)
                         if (mode == "REAL" and account is not None) else None),
        "risk_config": {
            "risk_per_trade_pct": effective_risk_pct_in_force(risk) if risk else None,
            "max_daily_loss_pct": risk.max_daily_loss_pct if risk else None,
            "max_concurrent_positions": effective_max_positions(risk) if risk else None,
            "max_portfolio_risk_pct": risk.max_portfolio_risk_pct if risk else None,
            # Previously computed server-side but never sent to the frontend,
            # so these three were configurable only via a raw API call —
            # exposing them here lets the dashboard show/edit every field
            # POST /risk-config accepts instead of a fixed subset.
            "stale_data_seconds": risk.stale_data_seconds if risk else None,
            "max_tick_volatility_mult": risk.max_tick_volatility_mult if risk else None,
            "allow_pyramiding": risk.allow_pyramiding if risk else None,
            # 2026-09-18 fix (follow-on item #5): same pattern as the three
            # fields above — was configurable only via a raw API call.
            "min_trade_value": risk.min_trade_value if risk else None,
            "min_edge_to_cost_ratio": risk.min_edge_to_cost_ratio if risk else None,
            "min_trade_value_default": config.MIN_TRADE_VALUE,
            "min_edge_to_cost_ratio_default": config.MIN_EDGE_TO_COST_RATIO,
            "updated_at": iso_utc(risk.updated_at) if risk else None,
            "updated_by": risk.updated_by if risk else None,
        } if risk else None,
        # AUDIT ADD (session60): every symbol either service currently
        # holds a claim on, for REAL only (DEMO never touches the shared
        # broker account so it never claims/releases this lock). Surfaces
        # the exact cross-service state that was invisible before, which is
        # what let the AEGISVOPAK double-buy go unnoticed until Dhan itself
        # rejected a mismatched SELL. See execution/shared_symbol_lock.py.
        "shared_symbol_lock": shared_symbol_lock.status(db) if mode == "REAL" else None,
    }


# ── Routes: Layer 1 auth (gate 1) ───────────────────────────────────────────
@app.post("/auth/login")
async def login(body: LoginRequest, db: Session = Depends(get_db)):
    # BUG FIX (2026-09-12): Argon2id verify() is deliberately CPU-heavy
    # (~100-300ms) and was running inline on this single-worker service's
    # only event loop. A burst of login attempts — malicious or just a
    # mistyped password retried a few times — would stall every other
    # request (including /health, which the docker healthcheck depends on)
    # for that long per attempt. Same fix pattern as the DB-blocking routes
    # fixed earlier: offload the actual CPU-bound work to a thread.
    try:
        ok = await run_in_threadpool(verify_admin_password, body.username, body.password)
    except AdminAuthError as e:
        raise HTTPException(status_code=500, detail=str(e))
    if not ok:
        log_action(db, actor=body.username or "unknown", action="ADMIN_LOGIN_FAILED")
        raise HTTPException(status_code=401, detail="Invalid admin credentials")

    token, expires_at = issue_session_token(body.username)
    # REAL only — DEMO's gate is permanently pre-authenticated (see
    # _seed_defaults) and must never have its admin_session_expires_at
    # overwritten by a login/logout cycle, or DEMO would start expiring
    # again the first time someone logs in for REAL.
    gate = _gate(db, "REAL")
    gate.admin_authenticated = True
    gate.admin_authenticated_at = datetime.now(timezone.utc)
    gate.admin_session_expires_at = expires_at
    await _commit_off_loop(db)
    log_action(db, actor=body.username, action="ADMIN_LOGIN")
    return {"token": token, "expires_at": expires_at.isoformat()}


@app.get("/auth/session")
async def auth_session(authorization: str = Header(default="")):
    """group237: is the Bearer token still a usable admin session? Always 200 (no 401), booleans only. The dashboard
    calls this once before its first protected REAL request so a stale token left in localStorage no longer turns
    the page load into a burst of 401s (pipeline / watchlist / resilience each hit twice in the 2026-10-07 log)."""
    from auth.admin_auth import decode_session_token
    if not authorization.startswith("Bearer "):
        return {"valid": False}
    return {"valid": bool(decode_session_token(authorization[len("Bearer "):].strip()))}


@app.post("/auth/change-password")
async def change_password(body: ChangePasswordRequest, admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """group 460: change the admin password from the login page. Needs a valid session AND the current password. Stored as one DB row shared
    with position-stocks-service (auth/admin_override.py); OFF unless ADMIN_PASSWORD_CHANGE_ENABLED=true."""
    from auth import admin_override
    try:
        await run_in_threadpool(admin_override.change_password, admin, body.current_password, body.new_password, verify_admin_password)
    except admin_override.ChangeRejected as e:
        log_action(db, actor=admin, action="ADMIN_PASSWORD_CHANGE_REJECTED", detail=str(e.status))
        raise HTTPException(status_code=e.status, detail=e.message)
    log_action(db, actor=admin, action="ADMIN_PASSWORD_CHANGED")
    return {"ok": True}


@app.post("/auth/logout")
async def logout(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    # REAL only — see the matching note in login(). DEMO has no session to
    # log out of; logging out of REAL never touches DEMO's always-on gate.
    # 2026-08-28: logging out no longer disarms — same reasoning as the
    # admin-session-expiry branch in _check_and_expire_gates() above.
    # Logging out just ends the dashboard's own admin session (arming,
    # risk-config changes, etc. need a fresh login again); it must not be
    # able to stop an already-armed Auto-Pilot that's meant to keep
    # running through market hours with the dashboard closed.
    gate = _gate(db, "REAL")
    gate.admin_authenticated = False
    await _commit_off_loop(db)
    log_action(db, actor=admin, action="ADMIN_LOGOUT")
    return {"ok": True}


# ── Routes: Layer 2 auth — Dhan connect (gate 2, REAL mode only) ───────────
@app.post("/dhan/connect")
async def connect_dhan(body: ConnectDhanRequest, admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    row = dhan_credentials.save_credentials(db, body.client_id, body.access_token)
    gate = _gate(db, "REAL")
    gate.dhan_connected = True
    gate.dhan_connected_at = datetime.now(timezone.utc)
    await _commit_off_loop(db)
    log_action(db, actor=admin, action="DHAN_CONNECTED", detail=row.dhan_client_id_masked, mode="REAL")
    return dhan_credentials.connection_status(db)


@app.post("/dhan/regenerate-token")
@_offload
def regenerate_dhan_token(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    # Manual trigger for the same TOTP auto-refresh cycle_runner and the
    # notification-scheduler's cron already call on a schedule — for when
    # the Dhan token expired and the scheduled refresh didn't fire in time.
    # 409s with a clear message when DHAN_TOTP_ENABLED=false (the default,
    # manual-paste mode) instead of silently no-op'ing, so the button gives
    # an honest result rather than looking broken.
    if not config.DHAN_TOTP_ENABLED:
        raise HTTPException(
            status_code=409,
            detail="Auto-regenerate is off (DHAN_TOTP_ENABLED=false) — this account uses manual daily token paste. Use \"Rotate token\" below to paste a fresh token from web.dhan.co.",
        )
    ok = dhan_credentials.refresh_if_totp_enabled(db)
    if not ok:
        raise HTTPException(status_code=502, detail="Dhan token regeneration failed — check DHAN_TOTP_SECRET/DHAN_CLIENT_ID/DHAN_PIN and service logs.")
    log_action(db, actor=admin, action="DHAN_TOKEN_REGENERATED", mode="REAL")
    return dhan_credentials.connection_status(db)


@app.get("/dhan/fno-credentials")
@_offload
def dhan_fno_credentials(response: Response, admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Hands the CURRENT Dhan client id + access token to fno-options-service, but only while its operator arms F&O REAL for the day (that call carries the admin's
    own session token). Plaintext leaves this service ONLY here: admin session required, token must be valid, every hand-over is written to the audit log,
    the response is never cached. fno-options-service keeps it in memory only (never on disk) and drops it on disarm / restart."""
    row = db.query(models.TradeCredential).first()
    if row is None or not dhan_credentials.is_token_valid(row):
        raise HTTPException(status_code=409, detail="No valid Dhan token in real-trade-service. Connect / rotate the token on the Auto Trade page first.")
    creds = dhan_credentials.get_decrypted_credentials(db)
    if creds is None:
        raise HTTPException(status_code=409, detail="Dhan credentials could not be decrypted (encryption key mismatch).")
    log_action(db, actor=admin, action="DHAN_CREDENTIALS_TO_FNO", detail=row.dhan_client_id_masked, mode="REAL")
    response.headers["Cache-Control"] = "no-store"
    return {"client_id": creds[0], "access_token": creds[1], "base_url": config.DHAN_BASE_URL, "dhan_env": config.DHAN_ENV}


@app.get("/dhan/status")
@_offload
def dhan_status(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    return dhan_credentials.connection_status(db)


@app.get("/capital/board")
@_offload
def capital_board_status(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Round 242: the three-way capital split (Real Trade / Position Stocks / F&O): the board's percentages and rupee amounts, each service's score and what THIS service uses now.
    Read only. CAPITAL_ALLOC_MODE shadow (default) shows it without changing any sizing; live applies it."""
    from execution import capital_alloc
    return capital_alloc.status(db)


@app.get("/dhan/edis/request-tpin")
async def dhan_edis_request_tpin(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Step 1 of the daily CDSL eDIS flow: tells CDSL to SMS a fresh T-PIN
    to your registered mobile number. This does NOT give you a value to
    store anywhere — it just triggers the SMS. Next: click '2. Authorize on
    CDSL' in the dashboard (or open GET /dhan/edis/authorize-form directly)
    and enter the T-PIN + OTP on CDSL's page. Repeat once each trading
    morning, or again for any position whose shares only settled today."""
    try:
        await run_in_threadpool(dhan_client.edis_request_tpin, db)
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"T-PIN request failed: {e}")
    return {
        "ok": True,
        "detail": (
            "T-PIN SMS requested. Now click '2. Authorize on CDSL' "
            "and enter the T-PIN + OTP on CDSL's page."
        ),
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/dhan/edis/authorize-form")
async def dhan_edis_authorize_form(
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
    bulk: bool = True,
    isin: str = "",
    qty: int = 0,
):
    """Step 2: returns CDSL's self-submitting HTML redirect form. The
    frontend renders this inside a fullscreen iframe so the form's onload
    JS fires and redirects to edis.cdslindia.com — that's where you type
    the T-PIN from the SMS step 1 triggered, then the OTP. This backend
    never sees or stores the T-PIN; CDSL authorizes the holding directly
    with the depository. bulk=True (default) authorizes every holding in
    one pass; pass bulk=false&isin=...&qty=... for a single position."""
    try:
        html = await run_in_threadpool(
            dhan_client.edis_get_form, db, isin=isin, qty=qty, bulk=bulk
        )
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except RuntimeError as e:
        # session73 fix: "no demat holdings" is a normal, common state (no
        # overnight-carried CNC position today), not an upstream Dhan
        # failure — 502 told the frontend/user this was broken when it
        # isn't. 409 (nothing to do, not an error) lets the frontend show
        # a calm message instead of the red error banner.
        msg = str(e)
        status = 409 if "No demat holdings found" in msg else 502
        raise HTTPException(status_code=status, detail=msg)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Dhan eDIS form error: {e}")
    return Response(content=html, media_type="text/html")


@app.get("/dhan/edis/status")
@_offload
def dhan_edis_status(admin: str = Depends(require_admin), db: Session = Depends(get_db), isin: str = "ALL"):
    """Read-only check: has today's CDSL authorization already been done?
    Check this before assuming an exit will fail — no need to re-run the
    T-PIN flow if aprvdQty already covers what you're about to sell."""
    return dhan_client.edis_inquire(db, isin=isin)


@app.get("/dhan/ddpi")
@_offload
def dhan_ddpi(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """E259: Dhan's own DDPI ('fast sell') flag from GET /v2/profile: {active: true|false|null, raw: 'Active'|...}. null = could not tell. Read-only; cached 1 h."""
    return dhan_client.ddpi_status(db)


@app.get("/dhan/edis/summary")
@_offload
def dhan_edis_summary(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Dashboard-friendly rollup of the daily CDSL eDIS check — this is what
    the Real Trade overview page's green/red badge polls, right next to the
    Dhan connection status. See dhan_client.edis_verification_summary for
    the three possible verified_today states (True/False/None) and why
    None is returned instead of guessing on an unparseable response."""
    return dhan_client.edis_verification_summary(db)


@app.get("/dhan/network-check")
async def dhan_network_check(admin: str = Depends(require_admin)):
    """Answers the question a Dhan 'Invalid IP' rejection can't on its own:
    which IP is this service ACTUALLY sending requests from right now?
    Dhan's order-placement APIs (place/modify/cancel — NOT reads like
    funds/positions) enforce an IP allowlist configured in Dhan Web; a
    cloud host's outbound IP is drawn from a shared, non-static pool by
    default, so this fires whenever the platform happens to route through
    an IP that was never added there. Fix is one of:
      1. Give this service a static outbound IP (e.g. Render's Static
         Outbound IP add-on) and whitelist that exact IP in Dhan Web ->
         My Profile -> API Access -> IP Whitelisting, or
      2. Route outbound traffic through a static-IP proxy (e.g. a
         QuotaGuard/Fixie-style add-on) and whitelist the proxy's IP
         instead.
    Read-only, no credentials touched — safe to call anytime, armed or not.
    """
    from execution import dhan_client
    ip = dhan_client.get_outbound_ip()
    return {
        "outbound_ip": ip,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "note": (
            "Whitelist this exact IP in Dhan Web -> My Profile -> API Access -> "
            "IP Whitelisting if order placement is failing with 'Invalid IP'. "
            "Re-check after any redeploy/restart — a non-static host IP can change."
            if ip else
            "Could not determine the outbound IP right now (lookup service unreachable) — try again shortly."
        ),
    }


@app.get("/auth/config-check")
def auth_config_check():
    """Session 72 (#9): non-secret admin-auth config snapshot — compare SESSION_SECRET fingerprints across services."""
    from auth.admin_auth import auth_config_diagnostics
    return auth_config_diagnostics()


@app.get("/dhan/funds")
@_offload
def dhan_funds(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Read-only passthrough — proves the connection actually works before
    the admin bothers arming anything."""
    from execution import dhan_client
    try:
        return dhan_client.get_funds(db)
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.warning("dhan get_funds failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Dhan API error: {e}")


@app.get("/dhan/account")
@_offload
def dhan_account(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """One call for the dashboard's Dhan Account card: connection/token
    state (always available, DB-only) plus a live funds call (proves the
    token actually still works against Dhan right now, not just that it
    hasn't expired on paper). Funds failing doesn't hide the connection
    state — a dashboard should be able to show 'connected but Dhan call
    failed: <reason>' rather than going blank."""
    from execution import dhan_client
    status = dhan_credentials.connection_status(db)
    funds = None
    funds_error = None
    if status["connected"]:
        try:
            funds = dhan_client.get_funds(db)
        except Exception as e:
            funds_error = str(e)[:300]
    return {**status, "funds": funds, "funds_error": funds_error}


# ── Routes: risk config (gate 3) ────────────────────────────────────────────
@app.get("/risk-config/{mode}")
@_offload
def get_risk_config(mode: str, db: Session = Depends(get_db)):
    """Read-only, no admin auth — matches the public-ish pattern of GET
    /status/{mode}. Returns the same fields POST /risk-config accepts so
    the frontend can populate its risk-config form without a separate
    /status call.  Diagnostic log showed HTTP 404 on this exact endpoint."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
    if risk is None:
        raise HTTPException(status_code=404, detail=f"No risk config row for mode={mode}")
    return {
        "mode": mode,
        # Market Weather (display): the layer's mode and the multiplier folded into the number below.
        "market_state_mode": getattr(config, "MARKET_STATE_MODE", "live"),
        "market_state_risk_mult": market_state_risk_mult(),
        "risk_per_trade_pct": effective_risk_pct_in_force(risk),
        "max_daily_loss_pct": risk.max_daily_loss_pct,
        "max_concurrent_positions": effective_max_positions(risk),
        "max_portfolio_risk_pct": risk.max_portfolio_risk_pct,
        "stale_data_seconds": risk.stale_data_seconds,
        "max_tick_volatility_mult": risk.max_tick_volatility_mult,
        "allow_pyramiding": risk.allow_pyramiding,
        # 2026-09-18 fix (follow-on item #5): cost-gate knobs, now
        # admin-editable per-mode like everything else on this row. None
        # means "using the config.py/env-var default" — the frontend should
        # show the effective config.py value as a placeholder, not blank.
        "min_trade_value": risk.min_trade_value,
        "min_edge_to_cost_ratio": risk.min_edge_to_cost_ratio,
        "min_trade_value_default": config.MIN_TRADE_VALUE,
        "min_edge_to_cost_ratio_default": config.MIN_EDGE_TO_COST_RATIO,
        # 2026-09-21 (session79): flat max-trade-value cap, same
        # None-means-"using the config.py default" pattern as the two
        # min_trade_value fields above.
        "max_trade_value": risk.max_trade_value,
        "max_trade_value_default": config.MAX_TRADE_VALUE,
        "updated_at": iso_utc(risk.updated_at) if risk.updated_at else None,
        "updated_by": risk.updated_by,
    }


@app.post("/risk-config")
async def update_risk_config(body: RiskConfigUpdate, authorization: str = Header(default=""), db: Session = Depends(get_db)):
    mode = body.mode.upper()
    # mode lives in the request body here, not the path, so it can't be
    # resolved via Depends(require_admin_if_real) the way the path-mode
    # routes are — same enforcement, called manually instead.
    admin = require_admin_if_real(mode, authorization)
    gate = _gate(db, mode)
    if gate.armed:
        raise HTTPException(status_code=409, detail="Cannot change risk config while armed — disarm first.")
    risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
    if risk is None:
        raise HTTPException(status_code=404, detail=f"No risk config row for mode={mode}")

    for field in (
        "risk_per_trade_pct", "max_daily_loss_pct", "max_concurrent_positions",
        "max_portfolio_risk_pct", "stale_data_seconds", "max_tick_volatility_mult",
        "allow_pyramiding", "min_trade_value", "min_edge_to_cost_ratio",
        "max_trade_value",
    ):
        val = getattr(body, field)
        if val is not None:
            setattr(risk, field, val)
    risk.updated_by = admin or "demo-user"
    risk.updated_at = datetime.now(timezone.utc)
    await _commit_off_loop(db)
    log_action(db, actor=admin or "demo-user", action="RISK_CONFIG_UPDATED", mode=mode, detail=str(body.model_dump(exclude_none=True)))
    return {"ok": True}


@app.post("/risk-config/{mode}/confirm")
async def confirm_risk_config(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    mode = mode.upper()
    gate = _gate(db, mode)
    gate.risk_config_confirmed = True
    gate.risk_config_confirmed_at = datetime.now(timezone.utc)
    await _commit_off_loop(db)
    log_action(db, actor=admin, action="RISK_CONFIG_CONFIRMED", mode=mode)
    return {"ok": True}


# ── Routes: arm / disarm (gate 4) ───────────────────────────────────────────
@app.post("/arm/{mode}")
async def arm(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _check_and_expire_gates(db, mode)

    # DEMO: no gate checks at all — _seed_defaults() seeds DEMO's
    # admin_authenticated/risk_config_confirmed as permanently True and
    # _check_and_expire_gates() never touches DEMO's admin_authenticated
    # (see that function), so `missing` is guaranteed empty for DEMO. Only
    # REAL walks the full admin -> dhan -> risk-config sequence.
    missing = []
    if mode == "REAL":
        if not gate.admin_authenticated:
            missing.append("admin_authenticated")
        if not gate.dhan_connected:
            missing.append("dhan_connected")
        if not gate.risk_config_confirmed:
            missing.append("risk_config_confirmed")
    if missing:
        raise HTTPException(status_code=409, detail=f"Cannot arm — missing gates: {', '.join(missing)}")

    gate.armed = True
    gate.armed_at = datetime.now(timezone.utc)
    gate.disarmed_reason = None
    await _commit_off_loop(db)
    log_action(db, actor=admin or "demo-user", action="ARMED", mode=mode)
    return {"ok": True, "armed": True, "mode": mode}


@app.post("/disarm/{mode}")
@_offload
def disarm(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    mode = mode.upper()
    _disarm(db, mode, "Manual disarm by admin", actor=admin)
    return {"ok": True, "armed": False, "mode": mode}


@app.post("/emergency-pause")
@_offload
def emergency_pause(db: Session = Depends(get_db)):
    """Pauses BOTH modes at once — the 🛑 PAUSE NEW TRADES button.
    Deliberately UNAUTHENTICATED: a stop/pause action only ever reduces
    risk, never increases it, so gating it behind admin login would be
    actively dangerous UX (the one moment you most want to hit this
    button is exactly the moment you don't want a login screen in the
    way). Does not touch open positions/pending orders (that's the
    separate 🚨 EMERGENCY CLOSE ALL action — requires the exit engine,
    which exists now, but closing everything immediately is a bigger,
    deliberate action left for a dedicated confirm-gated route rather
    than folded into this one)."""
    for mode in ("DEMO", "REAL"):
        _disarm(db, mode, "Emergency pause triggered", actor="anonymous")
    return {"ok": True, "paused": True}


class CloseAllRequest(BaseModel):
    confirm: str = ""   # must be "CLOSE ALL" (typed in the dashboard dialog)


@app.post("/close-all/{mode}")
async def close_all_and_disarm(
    mode: str, body: CloseAllRequest = CloseAllRequest(),
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """EMERGENCY CLOSE ALL (group 466): disarm `mode`, cancel its resting BUYs, then sell every open position.

    Confirm-gated: the body must carry confirm="CLOSE ALL", otherwise 400 and nothing happens. REAL needs the admin login like
    every other money-moving route; DEMO is open. Reuses the existing sell path (execution/close_all.py): MARKET SELL through
    exit_engine._send_real_sell behind the pending-SELL guard, on a worker thread. The mode is disarmed FIRST and stays
    disarmed even if a running cycle holds the lock (409, nothing sold). /emergency-pause stays the cheap "stop new trades only"
    button; this one also flattens the book. Always allowed regardless of armed state."""
    from execution import close_all as _close_all
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    if not _close_all.confirm_ok(body.confirm):
        raise HTTPException(status_code=400, detail=f'Confirmation missing - send confirm="{_close_all.CONFIRM_PHRASE}".')
    import asyncio as _asyncio
    ticks = None
    if mode == "DEMO":
        try:
            from market_feed.feed import get_quotes
            from portfolio.portfolio import open_positions as _open_positions_ca
            syms = list({p.symbol for p in _open_positions_ca(db, mode)})
            ticks = await get_quotes(syms, priority=True) if syms else {}
        except Exception as e:  # noqa: BLE001
            logger.warning("close-all DEMO price fetch failed: %s", e)
            ticks = {}
    result = await _asyncio.to_thread(
        _close_all.run_close_all, db, mode, actor=admin or "demo-user", confirmed=True, ticks=ticks,
    )
    if result.get("locks_busy"):
        raise HTTPException(status_code=409, detail=result["summary"])
    return result


# ── Approve-first mode (group 468, item 11) ─────────────────────────────────────────────────────────────────────────────────
# Off unless APPROVE_FIRST_N > 0. While on, the first N automatic REAL entries after a gate-settings change wait for your approval
# (entry_engine/approve_first.py). REAL needs the admin login like every other money-moving route.
def _approvals_mode(mode: str) -> str:
    mode = mode.upper()
    if mode != "REAL":
        raise HTTPException(status_code=400, detail="approve-first applies to REAL only")
    return mode


@app.get("/approvals/{mode}")
@_offload
def approvals_status(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    from entry_engine import approve_first as _af
    return _af.status(db, _approvals_mode(mode))


@app.post("/approvals/{mode}/reset")
@_offload
def approvals_reset(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Start a fresh round of APPROVE_FIRST_N approvals now (as if the settings had just changed)."""
    from entry_engine import approve_first as _af
    return _af.do_reset(db, _approvals_mode(mode))


@app.post("/approvals/{mode}/{symbol}/approve")
@_offload
def approvals_approve(mode: str, symbol: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    from entry_engine import approve_first as _af
    res = _af.do_approve(db, _approvals_mode(mode), symbol)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=f"{symbol.upper()} is not waiting for approval")
    return res


@app.post("/approvals/{mode}/{symbol}/reject")
@_offload
def approvals_reject(mode: str, symbol: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    from entry_engine import approve_first as _af
    res = _af.do_reject(db, _approvals_mode(mode), symbol)
    if not res.get("ok"):
        raise HTTPException(status_code=404, detail=f"{symbol.upper()} is not waiting for approval")
    return res


# ── Routes: risk engine self-test (no live order path exists yet — this is
#    how the risk engine gets exercised/verified in Phase 1) ───────────────
class RiskCheckRequest(BaseModel):
    mode: str
    symbol: str
    side: str
    qty: int
    entry_price: float
    stop_price: float


@app.post("/risk-engine/check")
async def risk_engine_check(body: RiskCheckRequest, authorization: str = Header(default=""), db: Session = Depends(get_db)):
    """Dry-run the risk engine against current account/risk-config state
    for a hypothetical order — lets the admin verify the 9 checks behave
    as expected BEFORE entry_engine exists to call this for real."""
    mode = body.mode.upper()
    require_admin_if_real(mode, authorization)  # DEMO: open; REAL: admin required
    # round 672 (D7h): the blocking DB reads run in worker threads (two steps, the live-price await stays on the loop between them);
    # same code, same order, one Session used one step at a time. ROUTES_DB_OFF_LOOP=0 runs both inline as before.
    def _prepare():
        gate = _check_and_expire_gates(db, mode)
        account_row = db.query(models.TradeAccount).filter_by(mode=mode).first()
        risk_row = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
        if account_row is None or risk_row is None:
            raise HTTPException(status_code=404, detail=f"No account/risk-config for mode={mode}")
        # BUG FIX (this session): same lazy daily-reset as get_account() — this
        # dry-run route bypasses it, so without this it could preview against a
        # stale (pre-reset) realized_pnl_today.
        _pf_maybe_reset_daily_pnl(db, account_row)

        # 2026-09-12 fix (audit finding, minor): this used to call
        # _pf_open_positions() (excludes PENDING_EXIT), same gap
        # manual_engine.py's/entry_engine.py's own _account_state already fixed
        # elsewhere — a symbol mid-exit (SELL sent to Dhan, unconfirmed) would
        # look exposure-free to this dry-run's no-pyramiding/portfolio-risk
        # preview even though it's still real, in-flight exposure. This
        # endpoint never places an order itself, so the blast radius was
        # "the preview can be stale," not real money — but there's no reason
        # for the dry run to disagree with what the real path already uses.
        open_positions = _pf_held_exposure_positions(db, mode)
        # GROUP 193: age of position-stocks-service's published exposure (shown in the reject message).
        _peer_age = shared_exposure.get_other_service_exposure_age(db) if mode == "REAL" else None
        # GROUP 289: same loss-streak input the live entry path uses, so this preview matches what a real BUY would get.
        _streak, _streak_at = _pf_today_loss_streak(db, mode)
        return gate, account_row, risk_row, open_positions, _peer_age, _streak, _streak_at

    gate, account_row, risk_row, open_positions, _peer_age, _streak, _streak_at = await _db_off_loop(_prepare)
    _open_pnl = 0.0
    if body.side.upper() == "BUY":   # E370: same open-loss input as the live BUY paths (E368); a SELL is never checked against it
        from portfolio import open_pnl as _open_pnl_mod
        from market_feed.feed import get_quotes as _open_pnl_quotes
        _open_pnl = await _open_pnl_mod.open_unrealized_pnl(db, mode, quotes_fn=_open_pnl_quotes)
    def _decide():
        account_state = AccountState(
            equity=account_row.current_equity,
            risk_per_trade_pct=effective_risk_pct(risk_row),
            max_daily_loss_pct=risk_row.max_daily_loss_pct,
            max_concurrent_positions=effective_max_positions(risk_row),
            max_portfolio_risk_pct=risk_row.max_portfolio_risk_pct,
            stale_data_seconds=risk_row.stale_data_seconds,
            max_tick_volatility_mult=risk_row.max_tick_volatility_mult,
            allow_pyramiding=risk_row.allow_pyramiding,
            realized_pnl_today=account_row.realized_pnl_today,
            open_unrealized_pnl=float(_open_pnl or 0.0),
            open_position_count=len(open_positions),
            open_position_symbols={p.symbol for p in open_positions} | _pf_working_buy_symbols(db, mode),   # group297
            open_positions_total_risk=sum(
                # BUG FIX (2026-09-01) — same fix as entry_engine/entry.py's
                # _account_state: abs() turned a profitable ratcheted-up stop
                # (breakeven/ATR-trail — see exit_engine/exit.py) into a fake
                # positive "risk" figure instead of the 0 it actually represents.
                max(0.0, p.avg_entry_price - (p.current_stop or p.avg_entry_price)) * p.qty_open
                for p in open_positions
            ),
            trading_globally_paused=not gate.armed,
            # 2026-09-10 fix (audit follow-up): same fix as manual_engine.py's
            # _account_state — this dry-run endpoint exists specifically so an
            # admin can "verify the 9 checks behave as expected" (see this
            # function's own docstring); a hardcoded True made check #2 always
            # report as passing regardless of actual market hours, which is
            # the opposite of an accurate dry run. entry_engine/entry.py has
            # wired the real value in since it was written — only this
            # endpoint and manual_engine.py still had the placeholder.
            market_is_open=is_market_open_ist(),
            # BUG FIX (session52, found while wiring the capital-share cap):
            # this dry-run AccountState never set cash_available either — same
            # gap as manual_engine.py, meaning a preview here for a BUY always
            # hit check 5b's "not enough for even 1 share" rejection regardless
            # of the account's real cash, disagreeing with what the live path
            # would actually do. Wired to match entry_engine.py/manual_engine.py.
            cash_available=account_row.cash_available,
            broker_cash_available=account_row.broker_cash_available,
            open_positions_market_value=sum(p.avg_entry_price * p.qty_open for p in open_positions),
            # AUDIT FIX (2026-09-20): completes the capital_share_cap total for
            # this dry-run preview too — see AccountState's field comment and
            # execution/shared_exposure.py.
            other_service_open_positions_market_value=(
                shared_exposure.get_other_service_exposure(db) if mode == "REAL" else 0.0
            ),
            # GROUP 193: BUYs Dhan is still working (not yet booked as positions)
            # and the age of the peer figure (shown in the reject message).
            in_flight_buy_value=shared_exposure.get_in_flight_buy_value(db, mode),
            # A11: same account-wide loss input as the live paths, so this preview matches a real BUY.
            account_wide_daily_loss_pct=(
                shared_daily_pnl.account_wide_loss_pct(db, account_row.realized_pnl_today, account_row.current_equity)
                if mode == "REAL" else 0.0
            ),
            other_service_exposure_age_s=_peer_age,
            # E276 round 50: shared portfolio heat (gap allowance on carried holds + position-stocks-service's open risk); zeros when DEMO / off / peer stale.
            open_positions_gap_allowance=heat_state.own_heat(db, mode, open_positions)[1],
            other_service_open_risk=heat_state.peer_heat(db, mode)[0],
            other_service_capital_base=heat_state.peer_heat(db, mode)[1],
            open_positions_sector_risk=heat_state.own_sector_risk(db, mode, open_positions),
            other_service_sector_risk=heat_state.peer_sector_risk(db, mode),
            loss_streak=_streak,
            loss_streak_last_close_at=_streak_at,
            # 2026-09-21 (session79): same flat max-trade-value cap resolution
            # as the live entry/manual paths, so this dry run doesn't disagree
            # with what a real order would actually do.
            max_trade_value=(
                risk_row.max_trade_value if risk_row.max_trade_value is not None
                else config.MAX_TRADE_VALUE
            ),
        )
        intent = OrderIntent(
            mode=mode, symbol=body.symbol.upper(), side=body.side.upper(),
            qty=body.qty, entry_price=body.entry_price, stop_price=body.stop_price,
        )
        result = risk_evaluate(intent, account_state)
        db.add(models.TradeRiskEvent(
            mode=mode, symbol=body.symbol.upper(), check_name=result.check_name,
            verdict=result.verdict.value, detail=result.reason,
        ))
        return result

    result = await _db_off_loop(_decide)
    await _commit_off_loop(db)
    return {
        "verdict": result.verdict.value,
        "check_name": result.check_name,
        "reason": result.reason,
        "approved_qty": result.approved_qty,
    }


class ManualOrderRequest(BaseModel):
    symbol: str
    side: str                              # "BUY" | "SELL"
    qty: int
    order_type: str = "LIMIT"              # "LIMIT" | "MARKET"
    limit_price: Optional[float] = None    # required for LIMIT; ignored for MARKET (priced off the live tick)
    product_type: str = "CNC"              # "CNC" | "MIS"
    stop_price: Optional[float] = None     # BUY only; a conservative flat default is used if omitted
    target_price: Optional[float] = None   # BUY only; same
    position_id: Optional[int] = None      # SELL only; if omitted, resolves the open position by symbol


# ── Routes: Manual Execution Gateway (Stockky Trade ticket) ────────────────
# Two-step by design — see manual_engine.py's module docstring. The
# frontend's "Review Order" screen calls /preview (no DB writes); the
# "Confirm BUY/SELL" button calls /confirm, which re-derives everything
# from current state rather than trusting the preview response. Both
# routes share the exact same gate/risk path DEMO and REAL orders always
# have — a manual mistake (fat-fingered qty, stale stop) is blocked by the
# same risk engine an automatic candidate would be.
@app.post("/manual-order/{mode}/preview")
async def manual_order_preview(
    mode: str, body: ManualOrderRequest,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _check_and_expire_gates(db, mode)
    from manual_engine import evaluate_manual_order
    return await evaluate_manual_order(db, mode, gate.armed, body, confirm=False, admin=admin)


@app.post("/manual-order/{mode}/confirm")
async def manual_order_confirm(
    mode: str, body: ManualOrderRequest,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """BUG FIX (2026-09-10, decision #32 follow-up): this route wrote
    TradeOrder/TradeDecision rows and (for REAL) called dhan_client.place_order
    / exit_engine._send_real_sell completely unguarded — the same class of
    race /cycle/run/{mode} was fixed for, but here it can duplicate a REAL
    broker order directly: a manual BUY confirm landing mid-cycle races
    entry_engine's own candidate evaluation for the same symbol (account_state
    is read before either side has committed, so both can pass the
    no-pyramiding/position-count checks and both place a BUY); a manual SELL
    confirm races exit_engine sending its own SELL for the same position,
    which would hit Dhan with two SELL orders for shares that only exist
    once. Now takes the same per-mode lock as /cycle/run/{mode}, non-blocking,
    409 if a cycle currently holds it — evaluate_manual_order's own
    "re-derive everything from current DB state" design (see its docstring)
    means the retry after a 409 sees accurate state, not stale preview
    numbers.

    BUG FIX (session47): a BUY and a SELL confirm need to race against
    DIFFERENT things — a BUY races entry_engine's candidate screening (slow,
    3-10 min), a SELL races exit_engine's own exit send (fast, seconds). Both
    used to share the single entry lock, which meant a SELL confirm could sit
    behind an unrelated in-progress full cycle for the full slow duration
    even though nothing about a SELL touches the entry side. Now picks the
    lock by side: BUY -> entry lock (_get_lock), SELL -> exit lock
    (_get_exit_lock) — see execution/auto_pilot.py's _get_exit_lock
    docstring for the full split reasoning."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _check_and_expire_gates(db, mode)
    if body.side.upper() == "BUY" and not gate.armed:
        # SELL is intentionally exempt (see manual_engine.py) — exiting a
        # position must never be blocked by "not armed", same policy as
        # the existing manual-close endpoint. A BUY, however, is new
        # risk-taking and must go through the same "armed" gate as
        # everything else that can open a position.
        raise HTTPException(status_code=409, detail=f"{mode} is not armed — arm it before sending a manual BUY.")

    from execution.auto_pilot import _get_lock, _get_exit_lock
    is_sell = body.side.upper() == "SELL"
    lock = _get_exit_lock(mode) if is_sell else _get_lock(mode)
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                (f"An exit for {mode} is already being processed — try again in a moment."
                 if is_sell else
                 f"A cycle for {mode} is already in progress (auto-pilot or a prior manual trigger). "
                 "Try again once the current cycle finishes.")
            ),
        )
    try:
        from manual_engine import evaluate_manual_order
        # BUG FIX (2026-09-10, session21c real-trade-service audit): this
        # awaited evaluate_manual_order() directly on the shared main event
        # loop — every db.query/db.commit inside it (and inside
        # risk_evaluate, dhan_client.place_order's httpx call, etc.) is
        # synchronous and blocks that loop for its duration, exactly the
        # failure mode auto_pilot.py's "EVENT-LOOP ISOLATION" fix (see that
        # module's docstring point 4) exists to prevent for the background
        # loops. A slow manual BUY/SELL confirm (remote-DB round trips, a
        # slow Dhan API call) landing here could fail /health and every
        # other concurrent HTTP request the exact same way decision #28
        # diagnosed for the old un-isolated auto-pilot tick — this route
        # was simply never updated to match when that fix went in. Runs the
        # whole body on a worker thread with its own event loop instead,
        # same idiom as auto_pilot._run_coro_in_new_loop; the `db` Session
        # is safe to hand across this boundary because the main thread does
        # nothing else with it until this awaited call returns (FastAPI's
        # get_db dependency closes it afterward, on the main thread, as
        # usual).
        import asyncio as _asyncio

        def _run_confirm_sync():
            return _asyncio.run(
                evaluate_manual_order(db, mode, gate.armed, body, confirm=True, admin=admin)
            )

        return await _asyncio.to_thread(_run_confirm_sync)
    finally:
        lock.release()



class ManualCandidateRequest(BaseModel):
    symbol: str
    decision_label: Optional[str] = None
    conviction_score: Optional[float] = None
    signal_price: Optional[float] = None


# ── Routes: manual candidate injection from the Scan Market page ───────────
@app.post("/candidates/manual/{mode}")
async def add_manual_candidate(
    mode: str,
    body: ManualCandidateRequest,
    admin: Optional[str] = Depends(require_admin_if_real),
    db: Session = Depends(get_db),
):
    """Lets the main Scan Market page push one specific stock straight into
    this mode's candidate queue — same table entry_engine already reads
    from (source_tab='market_scan'), so the very next Run Cycle (or the
    one already in flight) evaluates it exactly like an auto-fed Hot
    Picks/IPO candidate. Does not place an order itself — only queues the
    candidate for the normal risk-checked entry path."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _check_and_expire_gates(db, mode)
    if not gate.armed:
        raise HTTPException(status_code=409, detail=f"{mode} is not armed — arm it before sending candidates.")

    symbol = (body.symbol or "").upper().strip().replace(".NS", "").replace(".BO", "")
    if not symbol:
        raise HTTPException(status_code=400, detail="symbol is required")

    row = models.TradeCandidate(
        mode=mode,
        symbol=symbol,
        source_tab="market_scan",
        decision_label=body.decision_label,
        conviction_score=body.conviction_score,
        signal_price=body.signal_price,
    )
    db.add(row)
    await _commit_off_loop(db)
    log_action(db, actor=admin or "admin", action="MANUAL_CANDIDATE", mode=mode,
               detail=f"{symbol} queued from Scan Market page")
    return {"ok": True, "mode": mode, "symbol": symbol, "queued": True}


def _manual_real_cycle_offhours_blocked() -> bool:
    """group234: True when a manual REAL cycle should be refused because the market is closed."""
    import os as _os
    if ((_os.getenv("MANUAL_REAL_CYCLE_OFFHOURS_BLOCK") or "").strip() or "1").lower() in ("0", "false", "no", "off"):
        return False
    try:
        return not is_market_open_ist()
    except Exception:  # noqa: BLE001
        return False


# ── Routes: audit log read ───────────────────────────────────────────────────
# ── Routes: Phase 2 — DEMO cycle (candidates -> entry -> fills -> exits) ───
@app.post("/cycle/run/{mode}")
async def run_cycle(mode: str, force: bool = False, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Runs one full evaluation cycle: refresh candidates from api-gateway,
    evaluate entries (risk-checked), check pending order fills, expire
    stale unfilled orders, then evaluate exits on every open position.
    DEMO mode does all of this end-to-end including simulated fills. REAL
    mode places/exits real orders through Dhan (Phase 3,
    execution/dhan_client.py) and reconciles confirmed fills via
    execution/reconcile.py — reconciliation runs every REAL cycle right
    alongside DEMO's check_pending_fills, in the same slot.

    BUG FIX (2026-09-10, decision #32): auto_pilot.py's per-mode
    threading.Lock was never acquired here, making this route race freely
    against the auto-pilot timer and the fast-exit loop. A manual "Run
    Cycle" click and an auto-pilot full-cycle tick landing at the same
    instant for the same mode would both run run_cycle_core concurrently:
    two concurrent candidate evaluations → duplicate entry orders for the
    same candidate; two concurrent exit evaluations → duplicate SELL
    orders for the same position. Now acquires the SAME per-mode lock
    auto_pilot uses (via auto_pilot._get_lock), with a non-blocking
    acquire so a mid-flight auto-pilot cycle returns HTTP 409 immediately
    rather than queueing up behind it for up to AUTO_PILOT_INTERVAL_SECONDS.
    The lock is threading.Lock (see auto_pilot.py's module docstring point 4
    for why it is threading.Lock and not asyncio.Lock), so the acquire/
    release is done synchronously in a to_thread wrapper, same as the
    auto-pilot tick functions use — the main event loop is never blocked."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _check_and_expire_gates(db, mode)
    if not gate.armed:
        raise HTTPException(status_code=409, detail=f"{mode} is not armed — arm it before running a cycle.")

    # group234: a manual REAL cycle outside market hours used to run the full screening on last-close data (one ran
    # 553 s and the page sat on "Cycle running"). Refused unless ?force=true; DEMO and
    # MANUAL_REAL_CYCLE_OFFHOURS_BLOCK=0 are unchanged.
    if mode == "REAL" and not force and _manual_real_cycle_offhours_blocked():
        raise HTTPException(
            status_code=409,
            detail=("Outside market hours — a REAL cycle would run on last-close prices and no order can fill. "
                    "Run it during 09:15-15:30 IST on a trading day, or pass force=true to run it anyway."),
        )

    from execution.auto_pilot import _get_lock
    from cycle_runner import run_cycle_core
    import asyncio

    lock = _get_lock(mode)
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                f"A cycle for {mode} is already in progress (auto-pilot or a prior manual trigger). "
                "Try again once the current cycle finishes."
            ),
        )
    try:
        # BUG FIX (2026-09-10, session21c real-trade-service audit): this
        # docstring already claimed "the main event loop is never blocked",
        # matching auto_pilot.py's own event-loop-isolation fix — but the
        # code underneath never actually did that: `import asyncio` above
        # was unused, and run_cycle_core was awaited directly on the shared
        # main loop, exactly like the auto-pilot tick DID before that fix
        # (see auto_pilot.py's module docstring point 4 for the original
        # incident this caused: a slow cycle — remote-Oracle round trips
        # across many open positions — blocking /health long enough to fail
        # the healthcheck window while the process was demonstrably alive).
        # The background loops were fixed; this manual-trigger route,
        # sharing the exact same run_cycle_core body, was not. Runs the
        # whole cycle on a worker thread with its own event loop instead,
        # same idiom as auto_pilot._run_coro_in_new_loop / _run_full_tick_sync.
        # The `db` Session is safe to hand across this boundary because the
        # main thread does nothing else with it until this awaited call
        # returns (FastAPI's get_db dependency closes it afterward, on the
        # main thread, as usual) — same reasoning already applied to
        # /manual-order/{mode}/confirm above.
        def _run_cycle_sync():
            return asyncio.run(run_cycle_core(db, mode, gate.armed, trigger="manual"))

        return await asyncio.to_thread(_run_cycle_sync)
    finally:
        lock.release()


@app.post("/afterhours/run-manual/{mode}")
async def run_afterhours_scan_manual(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Manual "run now" trigger for the after-hours news scan (2026-09-17,
    session58, user request) — added to the Overview tab next to the
    scheduled toggle so the user can fire a scan on demand instead of
    waiting for the next AFTERHOURS_SCAN_INTERVAL_SECONDS tick or the
    15:45–08:45 IST window. Does NOT require the afterhours_news_scan
    toggle to be on, or the current time to be inside the window — both
    checks are explicitly bypassed for this path (see
    execution.auto_pilot._afterhours_scan_body's manual=True branch), same
    as how /cycle/run/{mode} lets a manual click run outside auto-pilot's
    own schedule. Does NOT require the mode to be armed either — this only
    scans RSS feeds and writes NextDayWatchlistEntry rows, it never places
    an order, so there's no reason to gate it behind arming (unlike
    /cycle/run/{mode}).

    Runs on a worker thread with its own event loop, same idiom as
    /cycle/run/{mode} and every auto-pilot tick body — never awaited
    directly on the main event loop."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = db.query(models.TradeGateState).filter_by(mode=mode).first()
    if gate is None:
        raise HTTPException(status_code=404, detail=f"no gate row for {mode}")

    import asyncio
    from execution.auto_pilot import run_afterhours_scan_manual_sync

    result = await asyncio.to_thread(run_afterhours_scan_manual_sync, mode)
    if result.get("reason") == "already_in_progress":
        raise HTTPException(
            status_code=409,
            detail=f"An after-hours scan for {mode} is already in progress (scheduled tick or a prior manual trigger). Try again shortly.",
        )
    log_action(db, actor=admin or "admin", action="AFTERHOURS_SCAN_MANUAL", mode=mode,
               detail=f"ran={result.get('ran')} written={result.get('written')} market_date={result.get('market_date')}")
    return {"ok": bool(result.get("ran")), **result}


# ── Routes: Pipeline dashboard (2026-08-27) ──────────────────────────────────
# Read-only status for the Pipeline tab: what stage the current cycle (manual
# OR auto-pilot) is in right now, which symbol/source it's on, per-stage
# timing, and a short history of recent cycles. Backed entirely by
# pipeline_status.py's in-memory tracker — never touches trading state, so
# this is safe to poll as often as the dashboard wants.
@app.get("/pipeline/status/{mode}")
async def pipeline_status_route(mode: str, admin: Optional[str] = Depends(require_admin_if_real)):
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    import pipeline_status as pstat
    return pstat.get_status(mode)


@app.get("/watchlist-entries/{mode}")
@_offload
def watchlist_entries_route(
    mode: str,
    status: Optional[str] = None,
    limit: int = 100,
    admin: Optional[str] = Depends(require_admin_if_real),
    db: Session = Depends(get_db),
):
    """
    2026-09-03 — read-only view of the catalyst-detection watchlist
    (trade_watchlist / WatchlistEntry). This is a DIFFERENT, earlier stage
    than the existing "Watchlist" tab (which shows trade_candidates, i.e.
    post-risk-engine evaluation) — this endpoint shows what the system
    detected as a catalyst BEFORE any price-band or risk check ran,
    including rows marked "missed" (price ran past the entry band) so the
    chase-guard's actual behavior is visible, not just successful entries.
    Purely observational — never used by entry_engine's own evaluation,
    which reads this table itself, not through this endpoint.
    """
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    limit = max(1, min(limit, 300))

    q = db.query(models.WatchlistEntry).filter_by(mode=mode)
    if status:
        q = q.filter_by(status=status)
    rows = q.order_by(models.WatchlistEntry.catalyst_ts.desc()).limit(limit).all()

    return {
        "mode": mode,
        "count": len(rows),
        "entries": [
            {
                "id": r.id,
                "symbol": r.symbol,
                "catalyst_type": r.catalyst_type,
                "catalyst_price": r.catalyst_price,
                # 2026-09-11 fix: this pair used to call bare `.isoformat()`
                # on DB-sourced datetimes — see tz_utils.iso_utc's docstring
                # for why that's wrong (naive-UTC value gets misread by the
                # browser as local time, showing the wrong clock time and
                # sometimes the wrong date once converted to IST). Every
                # other timestamp route in this file already goes through
                # iso_utc; this endpoint was missed. Fixed by routing both
                # fields through the same helper.
                "catalyst_ts": iso_utc(r.catalyst_ts),
                "horizon_class": r.horizon_class,
                "entry_band_pct": r.entry_band_pct,
                "source_tier": r.source_tier,
                "conviction_score": r.conviction_score,
                "status": r.status,
                "missed_reason": r.missed_reason,
                "expires_at": iso_utc(r.expires_at),
            }
            for r in rows
        ],
    }


@app.get("/resilience/status")
@_offload
def resilience_status_route(
    admin: Optional[str] = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    2026-09-03 — surfaces the two things that were previously invisible on
    the dashboard: whether either upstream circuit breaker (api-gateway,
    market-data-service) is currently open/degraded, and what the last
    dynamic-universe sync actually did (added/removed/kept, and when).
    Read-only, observational — mirrors what's already happening in the
    code (resilience/circuit_breaker.py, watchlist_engine/dynamic_universe.py),
    doesn't change any behavior itself.
    """
    from resilience.circuit_breaker import api_gateway_breaker, market_data_breaker
    from resilience.local_cache import load_snapshot

    du_last = load_snapshot(db, "dynamic_universe_last")

    return {
        "breakers": {
            "api_gateway": api_gateway_breaker.to_dict(),
            "market_data": market_data_breaker.to_dict(),
        },
        "dynamic_universe_last": du_last,
    }

# ── Routes: Circuit-Breaker Reset (2026-09-09) ───────────────────────────────
@app.post("/resilience/reset")
async def resilience_reset_route(admin: str = Depends(require_admin)):
    """Reset all real-trade circuit breakers to CLOSED. No data deleted."""
    from resilience.circuit_breaker import api_gateway_breaker, market_data_breaker, event_service_breaker
    reset = []
    for br in (api_gateway_breaker, market_data_breaker, event_service_breaker):
        br._failures = 0
        br._opened_at = None
        reset.append(br.name)
    logger.info("resilience/reset: cleared breakers %s", reset)
    return {"ok": True, "reset": reset, "count": len(reset)}


# BUG FIX (Issue #3): admin endpoint to correct a wrong starting_capital.
# The automatic fix in equity_sync.py handles the 100.0 placeholder on the
# next sync cycle. This endpoint lets an operator set it to an exact value
# (e.g. the actual account balance on the day trading started) without a
# direct DB write — useful when current_equity has already moved from the
# true starting point.
class ResetStartingCapitalRequest(BaseModel):
    mode: str
    starting_capital: float


@app.post("/account/reset-starting-capital")
async def reset_starting_capital(
    req: ResetStartingCapitalRequest,
    admin: str = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin-only: set starting_capital to an explicit value for a mode.
    Use when the auto-correction in equity_sync picked the wrong baseline
    (e.g. you want the P&L % to be relative to your original deposit, not
    today's equity). Does NOT affect current_equity or cash_available."""
    mode = req.mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    if req.starting_capital <= 0:
        raise HTTPException(status_code=400, detail="starting_capital must be positive")
    account = db.query(models.TradeAccount).filter_by(mode=mode).first()
    if not account:
        raise HTTPException(status_code=404, detail=f"No account found for mode {mode}")
    old = account.starting_capital
    account.starting_capital = round(req.starting_capital, 2)
    await _commit_off_loop(db)
    log_action(db, actor=admin, action="RESET_STARTING_CAPITAL", mode=mode,
               detail=f"old={old} new={account.starting_capital}")
    logger.info(
        "account/reset-starting-capital: %s starting_capital ₹%.2f -> ₹%.2f (admin=%s)",
        mode, old, account.starting_capital, admin,
    )
    return {
        "ok": True,
        "mode": mode,
        "old_starting_capital": old,
        "new_starting_capital": account.starting_capital,
    }


# ── Routes: Auto-Pilot (2026-08-27) ──────────────────────────────────────────
# Toggle only — the actual loop lives in execution/auto_pilot.py, started
# once at app startup and running for the lifetime of the process. Turning
# this on does NOT bypass arming: the loop re-checks `armed` (and
# auto_pilot_enabled) fresh from the DB on every tick, so an auto-disarm
# (session/token expiry, daily loss cap, emergency pause) stops it exactly
# like it stops a manual Run Cycle click.
@app.post("/autopilot/{mode}/enable")
async def autopilot_enable(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _gate(db, mode)
    gate.auto_pilot_enabled = True
    gate.auto_pilot_enabled_at = datetime.now(timezone.utc)
    await _commit_off_loop(db)
    log_action(db, actor=admin or "demo-user", action="AUTOPILOT_ENABLED", mode=mode)
    return {"ok": True, "mode": mode, "auto_pilot_enabled": True}


@app.post("/autopilot/{mode}/disable")
async def autopilot_disable(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    gate = _gate(db, mode)
    gate.auto_pilot_enabled = False
    await _commit_off_loop(db)
    log_action(db, actor=admin or "demo-user", action="AUTOPILOT_DISABLED", mode=mode)
    return {"ok": True, "mode": mode, "auto_pilot_enabled": False}


# ── Scheduled automation toggles (2026-08-31; env-gate removed 2026-09-01) ──
# Per-mode UI switches for the three time-of-day features (pre-pick /
# enter-at-open / EOD square-off). Same auth as autopilot (admin required for
# REAL). Flipping a switch here sets the DB flag and takes effect immediately —
# the loop in execution/auto_pilot.py only requires the mode to be armed
# beyond that (no matching env kill-switch anymore), and each feature fires
# at most once per IST trading day.
_FEATURE_COLUMNS = {
    "prepick": ("prepick_enabled", "prepick_enabled_at"),
    "enter_at_open": ("enter_at_open_enabled", "enter_at_open_enabled_at"),
    "eod_squareoff": ("eod_squareoff_enabled", "eod_squareoff_enabled_at"),
    # 2026-09-10 (session22): fourth scheduled feature — see the
    # scheduled_automation block in /status/{mode} above and
    # execution/auto_pilot.py's _eod_signal_scan.
    "eod_signal_scan": ("eod_signal_scan_enabled", "eod_signal_scan_enabled_at"),
    # 2026-09-17 (session56): fifth scheduled feature — after-hours RSS news
    # scan. Runs 15:45–08:45 IST, hourly, feeds NextDayWatchlistEntry for
    # tomorrow's _prepick. See execution/auto_pilot.py's _afterhours_scan_loop
    # and watchlist_engine/afterhours_scan.py.
    "afterhours_news_scan": ("afterhours_news_scan_enabled", "afterhours_news_scan_enabled_at"),
    # 2026-09-18 fix (user report: "no new toggle shows" for selective
    # overnight holding — see execution/auto_pilot.py's
    # _select_overnight_holds / _overnight_hold_enabled and models.py's
    # TradeGateState.overnight_hold_enabled docstrings). Unlike the five
    # features above, this one defaults ON (column default=True) to match
    # config.OVERNIGHT_HOLD_ENABLED's existing "true" default — it's
    # already live in REAL, so this toggle is how an admin turns it OFF,
    # not on.
    "overnight_hold": ("overnight_hold_enabled", "overnight_hold_enabled_at"),
    # 2026-09-19 (audit finding): sixth scheduled feature — pre-market CDSL
    # eDIS verification check for overnight-held positions. Defaults ON,
    # same reasoning as overnight_hold above. See execution/auto_pilot.py's
    # _edis_morning_check.
    "edis_morning_check": ("edis_morning_check_enabled", "edis_morning_check_enabled_at"),
}


@app.post("/features/{mode}")
async def set_feature(mode: str, body: FeatureToggleRequest,
                      admin: Optional[str] = Depends(require_admin_if_real),
                      db: Session = Depends(get_db)):
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    feature = (body.feature or "").strip().lower()
    if feature not in _FEATURE_COLUMNS:
        raise HTTPException(
            status_code=400,
            detail=f"feature must be one of {sorted(_FEATURE_COLUMNS)}",
        )
    enabled_col, enabled_at_col = _FEATURE_COLUMNS[feature]
    gate = _gate(db, mode)
    setattr(gate, enabled_col, bool(body.enabled))
    setattr(gate, enabled_at_col, datetime.now(timezone.utc) if body.enabled else None)
    await _commit_off_loop(db)
    log_action(
        db, actor=admin or "demo-user",
        action=f"FEATURE_{feature.upper()}_{'ENABLED' if body.enabled else 'DISABLED'}",
        mode=mode,
    )
    return {
        "ok": True,
        "mode": mode,
        "feature": feature,
        # This toggle is now the sole on/off authority for the feature (the
        # separate server-side env_on kill-switch was removed 2026-09-01 at
        # the admin's request) — flipping it here is immediately effective,
        # no Render env var / redeploy required.
        "enabled": bool(body.enabled),
    }


async def _live_prices(symbols: list[str]) -> dict[str, float]:
    """Best-effort LTP lookup for dashboard display only — NEVER used to
    size, price, or evaluate an actual order (entry_engine/exit_engine call
    market_feed/dhan_client directly for that). A quote failing here just
    means the dashboard shows '—' for current price; it must never raise
    and never block the positions/orders/candidates list from returning."""
    if not symbols:
        return {}
    uniq = list(dict.fromkeys(symbols))  # de-dupe, preserve order
    # 2026-10-04 (items 3 & 15): positions/orders/candidates all price through
    # the shared display cache (short TTL, single-flight, no ATR /history
    # refreshes, no stale-tick lookup while the market is closed) instead of
    # re-fetching every symbol on every poll of every tab.
    try:
        from market_feed.feed import get_display_prices
        return await get_display_prices(uniq)
    except Exception as e:
        logger.warning("display price cache lookup failed, falling back to direct quotes: %s", e)
    try:
        from market_feed.feed import get_quotes
        ticks = await get_quotes(uniq)
        return {sym: t.price for sym, t in ticks.items() if t is not None}
    except Exception as e:
        logger.warning("live price lookup failed (display-only, non-fatal): %s", e)
        return {}


async def _self_heal_orders(db: Session, mode: str) -> None:
    """Best-effort "catch up" pass run on every read of positions/orders,
    not just on a manual Run Cycle.

    Without this, a PLACED order (limit not yet crossed, or — for REAL —
    sent to Dhan but not yet confirmed) only ever advances (FILLED /
    EXPIRED / reconciled) when someone happens to click Run Cycle while
    looking at the dashboard. Skip a session (e.g. over a weekend) and the
    order just sits PLACED forever: Positions looks empty (nothing filled
    yet, correctly) but Orders never explains why, and there's nothing to
    Sell because no position was ever opened. Running the same
    check-fills / expire-stale / reconcile logic here means a page
    refresh alone is enough to surface the true current state (most
    commonly EXPIRED, once valid_until — a short ~15min window — has long
    passed) instead of a stale-looking PLACED.

    Never raises — a self-heal failure must not block the positions/orders
    list from returning; the next read just retries.

    BUG FIX (2026-09-10, decision #32 follow-up): this REAL branch called
    reconcile_real_orders() with no lock at all — the same class of race
    /cycle/run/{mode} was just fixed for, except worse: this path fires on
    every single GET /positions/{mode} and GET /orders/{mode} poll, i.e.
    continuously from the dashboard, so it could (and would) race a
    manual Run Cycle or an in-flight auto-pilot tick constantly, not just
    on a rare coincidence. reconcile_real_orders() calls
    record_real_fill/record_real_exit_fill and holdings_sync_reconcile,
    all of which mutate TradePosition/TradeOrder/cash rows — two
    concurrent passes over the same PLACED order or PENDING_EXIT position
    can double-book a fill or double-refund/close a position exactly like
    the entry/exit duplication /cycle/run/{mode} guards against. Now
    takes the SAME per-mode threading.Lock (auto_pilot._get_lock) with a
    non-blocking acquire, matching /cycle/run/{mode}'s pattern — but
    unlike that route, a busy lock here is not an error: this is a
    best-effort catch-up on a read path, so it just skips reconciling
    this pass (whatever cycle/tick currently holds the lock will do the
    same work) and the very next poll retries. Never blocks, never
    raises, never returns 409 to the dashboard.
    """
    try:
        if mode == "DEMO":
            # BUG FIX (2026-09-10, session21 audit): this branch called
            # check_pending_fills/expire_stale_orders with no lock at all,
            # while the REAL branch right below was already fixed for the
            # exact same class of race (see that branch's BUG FIX comment).
            # This path fires on every GET /positions/DEMO and
            # GET /orders/DEMO poll — i.e. continuously from an open
            # dashboard tab — so it can (and does) land at the same instant
            # as a manual Run Cycle or an in-flight auto-pilot tick for
            # DEMO, both of which also call check_pending_fills via
            # cycle_runner.run_cycle_core. try_fill_entry's own guard
            # (`order.status != "PLACED"`) is a plain in-memory read against
            # whatever a session already has loaded — it is not a
            # SELECT-FOR-UPDATE, so two concurrent sessions can each load
            # the same PLACED BUY order before either commits, both pass
            # the check, and both fill it: the position gets the qty added
            # twice and the DEMO account's cash_available gets debited
            # twice for shares that were only ever bought once. Now takes
            # the SAME per-mode threading.Lock as the REAL branch, with the
            # same non-blocking, skip-if-busy semantics — this is a
            # best-effort catch-up on a read path, never an error, and the
            # very next poll retries.
            from execution.auto_pilot import _get_lock
            from entry_engine.entry import check_pending_fills, expire_stale_orders
            # round 666 (D7d): check_pending_fills only acts on PLACED BUY orders and expire_stale_orders only on PLACED / PARTIAL ones,
            # so with none of those both are no-ops apart from their own queries - which ran on the event loop on every dashboard poll.
            # One cheap existence query in a worker thread decides; any error here falls through to the original path (fail-open).
            def _has_unsettled_orders() -> bool:
                return db.query(models.TradeOrder.id).filter(
                    models.TradeOrder.mode == mode,
                    models.TradeOrder.status.in_(("PLACED", "PARTIAL")),
                ).first() is not None
            try:
                _unsettled = await _db_off_loop(_has_unsettled_orders)
            except Exception as _e:  # noqa: BLE001
                logger.warning("self-heal (%s) pre-check failed, running the full pass: %s", mode, _e)
                _unsettled = True
            if not _unsettled:
                return
            lock = _get_lock(mode)
            if lock.acquire(blocking=False):
                try:
                    await check_pending_fills(db, mode)
                    await expire_stale_orders(db, mode)
                finally:
                    lock.release()
            else:
                logger.info(
                    "self-heal (%s) skipped this pass — a cycle is already in "
                    "progress and holds the lock; next read retries.",
                    mode,
                )
        else:
            # BUG FIX (session47): switched to the dedicated exit lock —
            # reconcile now runs under it everywhere (see execution/
            # auto_pilot.py's _get_exit_lock docstring), and this
            # best-effort self-heal benefits the same way everything else
            # calling reconcile does: it no longer skips for minutes behind
            # an unrelated slow entry cycle, only behind another brief
            # exit-side operation.
            #
            # BUG FIX (session47 follow-up): this path fires on every
            # single GET /positions|/orders poll — reconcile_real_orders()
            # is NOT cheap (2-3 real Dhan API calls every time, see
            # REAL_RECONCILE_MIN_INTERVAL_SECONDS's comment in
            # execution/auto_pilot.py) — calling it unconditionally on every
            # poll, on top of the fast-exit tick already doing the same
            # every 5-10s, kept the exit lock busy almost continuously and
            # starved the manual Close/Reconcile/Cancel buttons with
            # constant 409s. Now gated by the same shared throttle the fast
            # tick uses, so a poll only actually triggers a reconcile pass
            # if one hasn't run recently via ANY path.
            from execution.auto_pilot import _get_exit_lock, _reconcile_due, _mark_reconciled
            from execution.reconcile import reconcile_real_orders
            if _reconcile_due(mode):
                lock = _get_exit_lock(mode)
                if lock.acquire(blocking=False):
                    try:
                        await reconcile_real_orders(db)
                        _mark_reconciled(mode)
                    finally:
                        lock.release()
                else:
                    logger.info(
                        "self-heal (%s) skipped this pass — a cycle is already in "
                        "progress and holds the reconcile lock; next read retries.",
                        mode,
                    )
    except Exception as e:  # noqa: BLE001
        logger.warning("self-heal (%s) failed, returning state as-is: %s", mode, e)


@app.get("/positions/{mode}")
async def list_positions(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    mode = mode.upper()
    await _self_heal_orders(db, mode)
    def _load_open_positions():
        return (
            db.query(models.TradePosition)
            .filter(models.TradePosition.mode == mode,
                    models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED", "PENDING_EXIT")))
            .all()
        )
    rows = await _db_off_loop(_load_open_positions)  # round 665 (D7c): query off the event loop. Includes PENDING_EXIT (a REAL exit already sent to Dhan, awaiting confirmation) — the DEMO/entry-cycle
       # open_positions() helper deliberately excludes it from re-evaluation; this endpoint should still show it.
    prices = await _live_prices([p.symbol for p in rows])
    _setup_by_pos = await _db_off_loop(_tape_fields_for_positions, db, rows, with_tightens=False)   # round 665 (D7c) off-loop; E285 round 104: setup stamp of each entry (fail-open: {} on any error)
    out = []
    for p in rows:
        ltp = prices.get(p.symbol)
        pnl_pct = None
        stop_distance_pct = None
        target_distance_pct = None
        if ltp is not None and p.avg_entry_price:
            pnl_pct = round((ltp - p.avg_entry_price) / p.avg_entry_price * 100.0, 2)
        if ltp is not None and p.current_stop:
            stop_distance_pct = round((ltp - p.current_stop) / ltp * 100.0, 2)
        if ltp is not None and p.current_target:
            target_distance_pct = round((p.current_target - ltp) / ltp * 100.0, 2)
        # BUG FIX (2026-09-07): p.unrealized_pnl is only updated by
        # refresh_unrealized() inside exit_engine — which only runs during a
        # full cycle.  Between cycles the DB value is stale (often ₹0 for new
        # positions that have never been through an exit pass).  The dashboard
        # was showing "+₹0 (+X%)" because it used the stale DB column while
        # pnl_pct was computed from the live LTP. Now both use the same live
        # source: if we have an LTP use it, otherwise fall back to the DB value
        # (which is still the best-known mark, not zero, for positions that have
        # been through at least one cycle).
        live_unrealized_pnl = (
            round((ltp - p.avg_entry_price) * p.qty_open, 2)
            if ltp is not None and p.avg_entry_price
            else p.unrealized_pnl
        )
        out.append({
            "id": p.id, "symbol": p.symbol, "status": p.status, "qty_open": p.qty_open,
            "avg_entry_price": p.avg_entry_price, "current_stop": p.current_stop,
            "current_target": p.current_target, "unrealized_pnl": live_unrealized_pnl,
            "realized_pnl": p.realized_pnl, "opened_at": iso_utc(p.opened_at),
            "current_price": ltp,
            "pnl_pct": pnl_pct,
            # How close LTP is to knocking the stop/target, as a % of current price —
            # lets the dashboard show a live "X% above stop / Y% below target" readout
            # instead of just the raw levels, without duplicating exit_engine's own logic.
            "stop_distance_pct": stop_distance_pct,
            "target_distance_pct": target_distance_pct,
            # AUDIT FIX (session64, issue #8 follow-up): broker_imported was
            # already tracked on the row (portfolio.import_broker_holdings
            # sets it, exit_engine reads it to force CNC) but was never
            # exposed here — the dashboard had no way to tell a demat holding
            # this service picked up and is now managing apart from a
            # position its own entry_engine actually bought. Lets the
            # Positions tab group/label these as their own sub-section.
            "broker_imported": bool(p.broker_imported),
            # 2026-09-18 fix (follow-on items #2, #6 from the cost-model
            # audit): net-of-cost realized P&L for any qty already closed on
            # this position (0.0/None until a partial exit has happened —
            # gross unrealized_pnl above is unaffected), the entry tier this
            # position qualified under, and — when set — why it skipped
            # today's EOD square-off.
            "net_realized_pnl": p.net_realized_pnl,
            "realized_cost_estimate": p.realized_cost_estimate,
            "entry_decision_label": getattr(p, "entry_decision_label", None),
            "overnight_hold_reason": getattr(p, "overnight_hold_reason", None),
            "setup": _setup_by_pos.get(p.id, {}).get("setup"),   # E285 round 104: the rule that took the entry (Entry reason), null for an import or an older trade
        })
    return out


# 2026-09-12 fix (audit finding — no win rate / closed-positions endpoint):
# TradePosition already carries realized_pnl, closed_at, and status="CLOSED"
# for every closed trade, but nothing exposed it — the dashboard had no way
# to compute win rate (closed trades with positive P&L / total closed
# trades) short of querying the DB directly. This is read-only history, so
# unlike /positions/{mode} above it does NOT call _self_heal_orders or fetch
# live prices — a closed position's price never changes again.
def _tape_fields_for_positions(db, rows, with_tightens: bool = True) -> dict:
    """E271: {position_id: {"tape": entry tape dict | None, "tightens": int}} for closed positions. The entry tape is read from the latest ENTER decision for the
    symbol made at or shortly before the position opened (two bounded queries for the whole page); TAPE_TIGHTEN events are counted per position.
    Fail-open: any error gives an empty dict and the history is returned as before. Read-only."""
    out: dict = {}
    try:
        import json as _json
        from sqlalchemy import func
        ids = [p.id for p in rows]
        if not ids:
            return out
        if with_tightens:                                       # E285 round 104: the open-positions poll skips this count (it only needs the entry stamp)
            for pid, n in (db.query(models.TradePositionEvent.position_id, func.count(models.TradePositionEvent.id))
                           .filter(models.TradePositionEvent.position_id.in_(ids), models.TradePositionEvent.event_type == "TAPE_TIGHTEN")
                           .group_by(models.TradePositionEvent.position_id).all()):
                out.setdefault(pid, {})["tightens"] = int(n)
        syms = list({p.symbol for p in rows})
        lo = min((p.opened_at for p in rows if p.opened_at), default=None)
        if syms and lo is not None:
            decs = (db.query(models.TradeDecision)
                    .filter(models.TradeDecision.symbol.in_(syms), models.TradeDecision.decision_type == "ENTRY", models.TradeDecision.action == "ENTER",
                            models.TradeDecision.flow_json.isnot(None), models.TradeDecision.created_at >= lo - timedelta(hours=1))
                    .order_by(models.TradeDecision.created_at.desc()).limit(2000).all())
            for p in rows:
                if not p.opened_at:
                    continue
                for d in decs:
                    if d.symbol == p.symbol and d.mode == p.mode and d.created_at <= p.opened_at + timedelta(minutes=2) and d.created_at >= p.opened_at - timedelta(hours=1):
                        try:
                            t = _json.loads(d.flow_json or "{}").get("tape")
                        except Exception:  # noqa: BLE001
                            t = None
                        if isinstance(t, dict):
                            out.setdefault(p.id, {})["tape"] = t
                        try:                                    # E285 round 104: the setup stamp of the same ENTER decision (Entry reason column)
                            from entry_engine import setup_stamp as _stp
                            _st = _stp.public(d.flow_json)
                        except Exception:  # noqa: BLE001
                            _st = None
                        if _st:
                            out.setdefault(p.id, {})["setup"] = _st
                        break
    except Exception as e:  # noqa: BLE001
        logger.debug("history tape fields unavailable: %s", e)
        return {}
    return out


@app.get("/flow/stats")
async def flow_stats_route(admin: Optional[str] = Depends(require_admin)):
    """E271: order-flow tape health for the calibration card: this service's entry-gate and exit counters (in-process, since the last restart), both
    modes, and market-data's tape status (one short call; null when it does not answer). Read-only."""
    from entry_engine import flow_gate as _fg
    tape = None
    try:
        import httpx
        from market_feed.feed import MARKET_DATA_URL
        async with httpx.AsyncClient(timeout=1.5) as c:
            r = await c.get(f"{MARKET_DATA_URL}/internal/flow-status")
        if r.status_code == 200 and isinstance(r.json(), dict):
            tape = r.json()
    except Exception as e:  # noqa: BLE001
        logger.debug("flow stats: market-data tape status unavailable: %s", type(e).__name__)
    return {"since_restart": True, "service": "real-trade", "gate": _fg.stats(), "tape": tape,
            "min_against": getattr(config, "FLOW_GATE_MIN_AGAINST", None), "exit_min_against": getattr(config, "FLOW_EXIT_MIN_AGAINST", None)}


def _flow_symbol_ok(sym) -> bool:
    """E271: a plain NSE symbol only (letters, digits, & - _ ; at most 20 characters), so the path can never be bent into another market-data URL."""
    import re
    return isinstance(sym, str) and re.fullmatch(r"[A-Za-z0-9&_-]{1,20}", sym) is not None


@app.get("/flow/symbol/{symbol}")
async def flow_symbol_route(symbol: str, admin: Optional[str] = Depends(require_admin)):
    """E271: the order-flow tape of ONE symbol for the calibration card (market-data's GET /flow/{symbol}: session profile VAH / VAL / POC / HVN / LVN,
    footprint, absorption / exhaustion, delta, big prints and the six checks for LONG and SHORT). Read-only, one 1.5 s call, never raises."""
    if not _flow_symbol_ok(symbol):
        raise HTTPException(status_code=400, detail="invalid symbol")
    try:
        import httpx
        from market_feed.feed import MARKET_DATA_URL
        async with httpx.AsyncClient(timeout=1.5) as c:
            r = await c.get(f"{MARKET_DATA_URL}/flow/{symbol.upper()}")
        if r.status_code == 200 and isinstance(r.json(), dict):
            return r.json()
        return {"symbol": symbol.upper(), "available": False, "reliable": False, "reason": f"market_data_http_{r.status_code}"}
    except Exception as e:  # noqa: BLE001
        return {"symbol": symbol.upper(), "available": False, "reliable": False, "reason": f"market_data_{type(e).__name__}"}


@app.get("/positions/{mode}/history")
@_offload
def list_closed_positions(
    mode: str, limit: int = 100,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    mode = mode.upper()
    limit = min(max(limit, 1), 500)
    rows = (
        db.query(models.TradePosition)
        .filter(models.TradePosition.mode == mode, models.TradePosition.status == "CLOSED")
        .order_by(models.TradePosition.closed_at.desc())
        .limit(limit)
        .all()
    )
    _tape_by_pos = _tape_fields_for_positions(db, rows)   # E271
    positions = [{
        "id": p.id, "symbol": p.symbol, "qty_open": p.qty_open,
        "avg_entry_price": p.avg_entry_price, "realized_pnl": p.realized_pnl,
        "tape": _tape_by_pos.get(p.id, {}).get("tape"),                 # E271: tape verdict seen at entry (from the ENTER decision), else null
        "tape_tightens": _tape_by_pos.get(p.id, {}).get("tightens", 0),  # E271: TAPE_TIGHTEN events while the trade was open
        "setup": _tape_by_pos.get(p.id, {}).get("setup"),                # E285 round 104: the rule that took the entry (Entry reason), else null
        "mode": p.mode,
        "opened_at": iso_utc(p.opened_at), "closed_at": iso_utc(p.closed_at),
        "source_tab": getattr(p, "source_tab", None),
        # 2026-09-18 fix (follow-on item #2): net-of-cost figure for this
        # closed trade — None on pre-migration rows, otherwise gross
        # realized_pnl minus the estimated round-trip transaction cost.
        "net_realized_pnl": getattr(p, "net_realized_pnl", None),
        "realized_cost_estimate": getattr(p, "realized_cost_estimate", None),
        "entry_decision_label": getattr(p, "entry_decision_label", None),
        "overnight_hold_reason": getattr(p, "overnight_hold_reason", None),
    } for p in rows]
    total = len(positions)
    wins = sum(1 for p in rows if (p.realized_pnl or 0) > 0)
    # 2026-09-18 fix (follow-on item #2): sum only rows that actually have a
    # net_realized_pnl (pre-migration/never-closed-since-fix rows are
    # skipped, not silently counted as 0) — None when nothing qualifies yet.
    net_rows = [p.net_realized_pnl for p in rows if p.net_realized_pnl is not None]
    return {
        "positions": positions,
        "total": total,
        "wins": wins,
        # None (not 0.0) when there's nothing closed yet — a 0% win rate on
        # zero trades is a different, misleading claim from "no data".
        "win_rate": round(wins / total, 4) if total else None,
        "net_realized_pnl_total": round(sum(net_rows), 2) if net_rows else None,
    }


@app.get("/positions/{mode}/breakdown")
@_offload
def closed_positions_breakdown(
    mode: str, days: int = 7,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Read-only (group 277): CLOSED positions of the last `days` days (1-60) grouped by entry time (30-min IST
    bucket), source tab and exit hour, with win rate, gross / net P&L and expectancy per trade. Changes nothing."""
    import trade_breakdown
    mode = mode.upper()
    days = max(1, min(int(days), 60))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).replace(tzinfo=None)
    rows = (
        db.query(models.TradePosition)
        .filter(models.TradePosition.mode == mode, models.TradePosition.status == "CLOSED",
                models.TradePosition.closed_at >= cutoff)
        .all()
    )
    return {"mode": mode, "days": days, **trade_breakdown.breakdown(rows)}


def _records_mode(mode: str) -> str:
    mode = (mode or "").upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    return mode


@app.get("/positions/{mode}/records")
@_offload
def closed_position_records(
    mode: str, days: int = 7, symbol: Optional[str] = None, limit: int = 200, include_imported: bool = False,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Read-only (group 290): one record per CLOSED position of the last `days` days (1-60), newest first - tier, catalyst,
    entry slippage vs the signal and the catalyst, entry / exit time of day, exit reason, charges (ledger actuals where
    booked) and net P&L. Built on read from existing tables; changes nothing. `limit` 1-1000 (default 200)."""
    import trade_records
    mode = _records_mode(mode)
    days = max(1, min(int(days), 60))
    limit = max(1, min(int(limit), 1000))
    recs = list(reversed(trade_records.load_records(db, mode, days, symbol, include_imported=bool(include_imported))))
    return {"mode": mode, "days": days, "symbol": (symbol or "").upper() or None, "total": len(recs),
            "returned": min(len(recs), limit), "records": recs[:limit]}


@app.get("/write-behind/status")
async def write_behind_status(admin: str = Depends(require_admin)):
    """A3: queue depth, rows written / dropped, back-off remaining for the evidence-row write-behind queue (read-only)."""
    import write_behind
    return write_behind.status()


@app.get("/reconcile-report/{mode}")
async def hourly_reconcile_report(
    mode: str, run: bool = False,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """A13: the last hourly broker-vs-book drift report (read-only; REAL only). `run=true` runs one pass now instead of
    waiting for the hourly tick. Changes nothing in the book."""
    from execution import hourly_reconcile
    if str(mode).upper() != "REAL":
        raise HTTPException(status_code=400, detail="Hourly reconcile applies to REAL mode only.")
    if run or hourly_reconcile.last_report() is None:
        return await hourly_reconcile.run_hourly_reconcile(db)
    return hourly_reconcile.last_report()


@app.get("/positions/{mode}/report")
@_offload
def closed_positions_expectancy_report(
    mode: str, days: int = 7,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Read-only (group 290): expectancy per trade for the last `days` days (1-60), grouped by exit reason, entry hour (IST),
    watchlist tier, catalyst type, source tab and day, with win rate, payoff ratio, charges, net P&L and average entry
    slippage. Groups under 5 trades carry low_sample=true. Changes nothing."""
    import trade_records
    mode = _records_mode(mode)
    days = max(1, min(int(days), 60))
    recs = trade_records.load_records(db, mode, days)
    return {"mode": mode, "days": days, **trade_records.expectancy_report(recs)}


@app.get("/positions/{mode}/report/daily")
async def stored_daily_report(
    mode: str, day: Optional[str] = None,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Read-only (group 292): the stored end-of-day report snapshot of IST day `day` (YYYY-MM-DD, default today) - the
    same data the daily Telegram summary was built from, frozen when it was stored (today's records plus the rolling
    7-day report). 404 when none is stored for that day (not yet 15:45 IST, a non-trading day, or DAILY_REPORT_ENABLED=0)."""
    import asyncio
    import re
    import trade_records
    from tz_utils import ist_today_str
    mode = _records_mode(mode)
    day = (day or "").strip() or ist_today_str()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise HTTPException(status_code=400, detail="day must be YYYY-MM-DD")
    snap = await asyncio.to_thread(trade_records.load_daily_snapshot, db, mode, day)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"no daily report stored for {mode} {day}")
    return snap


@app.get("/positions/{mode}/report/history")
async def stored_daily_report_history(
    mode: str, limit: int = 30,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Read-only (group 292): one line per stored end-of-day report, newest first (day, trades, net P&L, expectancy).
    `limit` 1-365 (default 30)."""
    import asyncio
    import trade_records
    mode = _records_mode(mode)
    limit = max(1, min(int(limit), 365))
    rows = await asyncio.to_thread(trade_records.list_daily_snapshots, db, mode, limit)
    return {"mode": mode, "days": rows}


@app.post("/positions/{mode}/report/daily/run")
async def run_daily_report_now(
    mode: str,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Group 292: rebuild today's report now, overwrite the stored snapshot and push the Telegram summary (also when no
    trade closed today). Does not touch positions or orders. Same admin rule as the other routes (REAL needs login).
    `stored` is True once the snapshot is saved; the Telegram push is best effort and is logged when undelivered."""
    from execution import auto_pilot
    mode = _records_mode(mode)
    snap = await auto_pilot._daily_report_step(db, mode, force=True)
    if snap is None:
        raise HTTPException(status_code=500, detail="daily report could not be built or stored - see server logs")
    return {"mode": mode, "day": snap["day"], "trades_today": (snap["today"].get("overall") or {}).get("trades", 0),
            "stored": True}


@app.get("/stats/regime-override")
@_offload
def regime_override_stats(
    mode: str = "REAL", admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """2026-09-18 audit fix #2 — count + win-rate among CLOSED positions that
    were opened through the market-regime gate's ENTRY_REGIME_OVERRIDE_TOP_N
    bypass (config.py). By definition these are entries the system's own
    regime read said not to take, sized down to
    ENTRY_REGIME_OVERRIDE_RISK_SCALE — this is the visibility the original
    audit asked for so the bypass's actual live win-rate can be watched
    over time instead of just trusted as "correctly wired". Still-open
    override positions are counted separately (open_count) since they have
    no realized_pnl to judge yet."""
    mode = mode.upper()
    closed = (
        db.query(models.TradePosition)
        .filter(
            models.TradePosition.mode == mode,
            models.TradePosition.status == "CLOSED",
            models.TradePosition.is_regime_override == True,  # noqa: E712
        )
        .order_by(models.TradePosition.closed_at.desc())
        .all()
    )
    open_count = (
        db.query(models.TradePosition)
        .filter(
            models.TradePosition.mode == mode,
            models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED")),
            models.TradePosition.is_regime_override == True,  # noqa: E712
        )
        .count()
    )
    total = len(closed)
    wins = sum(1 for p in closed if (p.realized_pnl or 0) > 0)
    net_rows = [p.net_realized_pnl for p in closed if p.net_realized_pnl is not None]
    return {
        "mode": mode,
        "closed_count": total,
        "open_count": open_count,
        "wins": wins,
        "win_rate": round(wins / total, 4) if total else None,
        "realized_pnl_total": round(sum(p.realized_pnl or 0 for p in closed), 2) if total else None,
        "net_realized_pnl_total": round(sum(net_rows), 2) if net_rows else None,
        "recent": [{
            "id": p.id, "symbol": p.symbol, "realized_pnl": p.realized_pnl,
            "opened_at": iso_utc(p.opened_at), "closed_at": iso_utc(p.closed_at),
        } for p in closed[:25]],
    }


@app.get("/charges/{mode}/cumulative")
@_offload            # round 695 (D7c): the whole body is blocking DB work with no real await (the one to_thread below only ran the report), so it runs in a worker thread as one step
def charges_cumulative(
    mode: str, days: int = 14,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """2026-10-08 (group 258): brokerage over every filled order since the first one (trade_orders/trade_fills are
    never purged), with per-product, per-day and top-symbol splits. Estimate from the Charges-tab rate card."""
    import charges_ledger
    # group 263: the account row is read FIRST so today's gross P&L is stored together with the charges.
    account = None
    try:
        account = db.query(models.TradeAccount).filter_by(mode=mode.upper()).first()
        if account is not None:
            _pf_maybe_reset_daily_pnl(db, account)
    except Exception:
        logger.warning("charges cumulative: account row unavailable", exc_info=True)
        account = None
    g_today_stored = float(account.realized_pnl_today or 0.0) if account is not None else None
    rep = charges_ledger.report(db, mode.upper(), days, True, g_today_stored)
    # group 262: net P&L = booked realized P&L minus the charges above, taken from the same account row the Overview
    # shows, so the dashboard never has to subtract two differently-scoped numbers itself. Best-effort only.
    try:
        rep["pnl_daily"] = charges_ledger.daily_history(db, mode.upper(), max(days, 14))   # group 263: stored per-day net
    except Exception:
        logger.warning("charges cumulative: stored daily P&L unavailable", exc_info=True)
    try:
        if account is not None:
            g_total = float(account.realized_pnl_total or 0.0)
            g_today = float(account.realized_pnl_today or 0.0)
            c_total = float(rep.get("all_charges_total") or 0.0)
            c_today = float((rep.get("today") or {}).get("all_charges") or 0.0)
            rep["pnl"] = {
                "realized_gross_total": round(g_total, 2), "charges_total": round(c_total, 2),
                "net_realized_total": round(g_total - c_total, 2),
                "realized_gross_today": round(g_today, 2), "charges_today": round(c_today, 2),
                "net_realized_today": round(g_today - c_today, 2),
            }
    except Exception:
        logger.warning("charges cumulative: net P&L block unavailable", exc_info=True)
    return rep


@app.get("/orders/{mode}")
async def list_orders(mode: str, days: int = 2, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    # AUDIT FIX (this session): this used to take `limit: int = 50` and
    # hard-clamp to `min(max(limit, 1), 200)` — the frontend always asked
    # for exactly 100, so the Orders tab could never show more than the
    # newest 100 orders no matter how many actually happened, with no way
    # to tell "that's everything" from "there's more we're not showing".
    # Time-boxed instead: return every order from the last `days` days (2
    # by default) in full, uncapped by count — a couple of days of orders
    # for one trading account is never going to be large enough to need a
    # row cap, and the frontend can now show an honest "N orders in the
    # last 2 days" instead of a silently-truncated top-100.
    days = min(max(days, 1), 30)  # sanity bound on the query itself, not on the result set
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    mode = mode.upper()
    await _self_heal_orders(db, mode)
    def _load_orders():
        return (
            db.query(models.TradeOrder).filter(
                models.TradeOrder.mode == mode,
                models.TradeOrder.created_at >= cutoff,
            )
            .order_by(models.TradeOrder.created_at.desc()).all()
        )
    rows = await _db_off_loop(_load_orders)   # round 665 (D7c): query off the event loop
    # Only bother pricing orders still "in flight" (waiting on a limit fill,
    # in full or in part) — a FILLED/CANCELLED/REJECTED/EXPIRED order's
    # current price is irrelevant dashboard noise, and skipping them keeps
    # the live-price call small. "PARTIAL" (Dhan PART_TRADED) is in-flight
    # too — the remainder is still resting at the broker same as "PLACED".
    live_symbols = [o.symbol for o in rows if o.status in ("PENDING", "PLACED", "PARTIAL")]
    prices = await _live_prices(live_symbols)
    out = []
    for o in rows:
        ltp = prices.get(o.symbol)
        limit_distance_pct = None
        if ltp is not None and o.limit_price and o.status in ("PENDING", "PLACED", "PARTIAL"):
            # Positive = LTP still above the BUY limit (waiting for price to
            # come down to fill); negative = LTP has already crossed it.
            limit_distance_pct = round((ltp - o.limit_price) / o.limit_price * 100.0, 2)
        out.append({
            "id": o.id, "symbol": o.symbol, "side": o.side, "qty": o.qty, "order_type": o.order_type,
            "limit_price": o.limit_price, "status": o.status,
            "valid_until": iso_utc(o.valid_until),
            "created_at": iso_utc(o.created_at),
            "execution_source": o.execution_source,
            "current_price": ltp,
            "limit_distance_pct": limit_distance_pct,
        })
    return out




@app.get("/adaptive/status")
@_offload
def get_adaptive_status(db: Session = Depends(get_db)):
    """
    Shows the adaptive regime threshold, staleness of regime-dependent
    constants, and history of recorded market scores.
    No auth required — read-only diagnostics endpoint.
    """
    try:
        from adaptive_thresholds import adaptive_status
        return adaptive_status(db)
    except Exception as e:
        return {"error": str(e), "adaptive_active": False,
                "static_fallback": config.ENTRY_REGIME_MIN_SCORE}

@app.get("/adaptive/regime")
async def get_adaptive_regime():
    """Round 206: the five self-adjusting regime constants - static value, value in force now, the market picture
    (returns over 1d/7d/1m/2m/3m/6m/1y, volatility ratio, tone/stress) and the closed-trade feedback behind them. Read-only."""
    try:
        import regime_adaptive
        return regime_adaptive.status()
    except Exception as e:
        return {"error": str(e), "active": False}

@app.get("/adaptive/research")
async def get_market_research():
    """Round 512: the last market-research record (verdict, market picture, the five constants against their guard-rail bands) and the next weekly run."""
    try:
        import market_research
        return market_research.latest()
    except Exception as e:
        return {"error": str(e), "last": None, "last_ok": None}


@app.post("/adaptive/research")
async def run_market_research(trigger: str = "manual", admin: str = Depends(require_admin)):
    """Round 512: run market research now (the Real Money Calibration button, and the runner's weekly timetable with trigger=runner). Reviews the five
    regime constants against the index picture, stamps the review date (so the stale-threshold warning clears), and sends one Telegram message.
    It changes no constant, switch or order."""
    import asyncio
    import market_research
    from db import get_session_factory
    rep = await asyncio.to_thread(market_research.run_research, get_session_factory(), trigger)
    if not rep.get("ok"):
        # 409 = another run is in progress; 502 = the index data could not be read (nothing stamped). The page and the runner show the reason.
        raise HTTPException(status_code=409 if rep.get("busy") else 502, detail=rep.get("error") or "market research failed")
    return rep


@app.get("/adaptive/market-params/status")
@_offload
def get_adaptive_market_params_status(db: Session = Depends(get_db)):
    """
    2026-09-11 addition. Shows the current adaptive values (and their
    static fallbacks + how much self-recorded history backs each one) for
    CANDIDATE_MAX_ATR_PCT, the fund/tech quality floors, and the market-
    cap floor — the three parameters adaptive_market_params.py drives.
    Companion to /adaptive/status above (that one only ever covered the
    single regime-gate metric). No auth required — read-only diagnostics.
    """
    try:
        from adaptive_market_params import adaptive_params_status
        return adaptive_params_status(db)
    except Exception as e:
        return {
            "error": str(e),
            "candidate_max_atr_pct": {"value": config.CANDIDATE_MAX_ATR_PCT, "source": "static (error)"},
            "min_market_cap_cr": {"value": config.MIN_MARKET_CAP_CR_STATIC, "source": "static (error)"},
        }

@app.get("/board-overlay/{mode}")
@_offload
def board_overlay_route(
    mode: str,
    admin: Optional[str] = Depends(require_admin_if_real),
    db: Session = Depends(get_db),
):
    """group308: read-only overlay for the Market Board in the Real Trade tab. The board itself (heatmap, zones) comes from
    position-stocks-service; this only says which symbols THIS service holds / watches / has as candidates, with the held
    position's entry, stop and target, plus the static per-share price ceiling so the board can hatch tiles the risk engine would
    reject. Display only: nothing here is read by entry_engine, exit_engine or the risk engine, and nothing is written."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    from risk_engine import engine as _risk_engine
    pos_rows = (
        db.query(models.TradePosition)
        .filter(models.TradePosition.mode == mode,
                models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED", "PENDING_EXIT")))
        .all()
    )
    wl_rows = db.query(models.WatchlistEntry).filter_by(mode=mode, status="active").limit(300).all()
    cand_rows = (
        db.query(models.TradeCandidate).filter_by(mode=mode)
        .order_by(models.TradeCandidate.received_at.desc()).limit(80).all()
    )
    return {
        "mode": mode,
        "positions": [
            {"symbol": p.symbol, "status": p.status, "qty_open": p.qty_open, "entry": p.avg_entry_price,
             "stop": p.current_stop, "target": p.current_target}
            for p in pos_rows
        ],
        "watchlist": sorted({r.symbol for r in wl_rows}),
        "candidates": sorted({c.symbol for c in cand_rows}),
        "max_stock_price": _risk_engine.MAX_STOCK_PRICE,
        "max_stock_price_explicit": bool(_risk_engine.MAX_STOCK_PRICE_EXPLICITLY_SET),
        "max_stock_price_note": (
            "static ceiling from RISK_MAX_STOCK_PRICE" if _risk_engine.MAX_STOCK_PRICE_EXPLICITLY_SET
            else "default ceiling; the live ceiling can be derived from equity (adaptive), so treat 'over cap' as approximate"
        ),
    }


@app.get("/calendar/today")
async def calendar_today():
    """group336: what kind of session today is (weekly / monthly expiry, pre-holiday, Friday) and the entry / carry rules that follow from it."""
    from entry_engine import calendar_gate
    ctx = calendar_gate.context()
    return {**ctx, "enabled": config.CALENDAR_RULES_ENABLED, "entry_blocked_now": calendar_gate.entry_block_reason(),
            "size_mult": calendar_gate.size_mult(),
            "carry_cap": calendar_gate.carry_max_positions(config.OVERNIGHT_HOLD_MAX_POSITIONS)}


@app.get("/shortlist/{mode}")
async def shortlist_route(mode: str, admin: Optional[str] = Depends(require_admin_if_real)):
    """group337: the best-3-to-5 shortlist of the last entry cycle for this mode and what became of every pick (ENTERED /
    PLACEMENT_FAILED / NOT_NEEDED / NOT_PLACED). Read-only; nothing in the entry path reads it back."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    from entry_engine import shortlist as _sl
    return _sl.snapshot(mode)


@app.get("/top-picks/{mode}")
async def top_picks_route(mode: str, admin: Optional[str] = Depends(require_admin_if_real)):
    """group338: the best 3-to-5 pick CARDS for the Board tab - the last Gate-6 shortlist (fresh) with entry / stop / target / R:R, enriched with
    the live Market Board row, topped up with the strongest bullish board rows (source=board: a preview no risk check has seen). Read-only."""
    import time as _time
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    from entry_engine import board_client as _bc, shortlist as _sl, top_picks as _tp
    rows = await _bc.get_rows()
    snap = _sl.snapshot(mode)
    built = _tp.build(snap, rows, _time.time())
    market_open = bool(is_market_open_ist())
    note = None
    if not built["picks"]:
        note = ("Waiting for the first entry cycle to rank candidates..." if market_open
                else "Market closed - picks appear once the session is ranked (09:15 IST Mon-Fri).")
    return {"mode": mode, "enabled": True, "max": config.TOP_PICKS_N, "market_open": market_open, "as_of": snap.get("as_of"),
            "note": note, **built}


@app.get("/candidates/{mode}")
async def list_candidates(
    mode: str, limit: int = 40,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Dashboard visibility into 'what the engine is actually looking at' —
    the piece that was previously invisible between a cycle running and an
    order appearing. Shows every recently-fetched candidate joined with
    entry_engine's latest ENTRY decision for that same (mode, symbol) pair
    (if any yet), plus a live price so 'waiting at limit ₹X, currently ₹Y'
    is visible without cross-referencing the Orders tab. Read-only —
    exactly like /pipeline/status, this never influences entry_engine's own
    evaluation, which reads trade_candidates itself, not this endpoint.

    One card per symbol: candidate_engine's dedupe cooldown (see
    candidate_engine/candidates.py) stops new duplicate rows from being
    inserted going forward, but rows inserted before that fix (or a symbol
    that legitimately got re-candidated after its cooldown lapsed) can
    still leave more than one row for the same symbol in the fetched
    window — those are collapsed here into the most recent row, with
    `fetch_count` showing how many times it showed up."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")

    def _load_raw_candidates():
        return (
            db.query(models.TradeCandidate).filter_by(mode=mode)
            .order_by(models.TradeCandidate.received_at.desc())
            .limit(min(max(limit, 1), 200)).all()
        )
    raw_candidates = await _db_off_loop(_load_raw_candidates)   # round 665 (D7c): query off the event loop
    candidates = []
    seen: dict[str, int] = {}
    for c in raw_candidates:
        if c.symbol in seen:
            seen[c.symbol] += 1
            continue
        seen[c.symbol] = 1
        candidates.append(c)
    symbols = [c.symbol for c in candidates]
    prices = await _live_prices(symbols)

    # BUG FIX (2026-09-03): this used to key decisions by symbol only, so
    # the card shown for a symbol's *newest* (possibly not-yet-evaluated)
    # candidate row could silently display the reasoning from an OLDER
    # candidate row for the same symbol — e.g. a fresh "BUY NOW" watchlist
    # candidate rendering a stale "Source decision 'VOLUME_SHOCK' is not
    # actionable for entry." reasoning left over from a *different*,
    # earlier candidate row that has since been superseded. Each
    # TradeDecision already carries the candidate_id it was actually
    # evaluated for (see entry_engine/entry.py), so key by candidate_id
    # instead: a candidate with no decision yet for its own id correctly
    # shows "not yet evaluated" with no reasoning, rather than borrowing
    # a mismatched one from a different candidate row.
    latest_decisions: dict[int, models.TradeDecision] = {}
    if symbols:
        def _load_decision_rows():
            return (
                db.query(models.TradeDecision)
                .filter(models.TradeDecision.mode == mode,
                        models.TradeDecision.decision_type == "ENTRY",
                        models.TradeDecision.symbol.in_(set(symbols)),
                        models.TradeDecision.candidate_id.isnot(None))
                .order_by(models.TradeDecision.created_at.desc())
                .all()
            )
        decision_rows = await _db_off_loop(_load_decision_rows)   # round 665 (D7c)
        for d in decision_rows:
            if d.candidate_id not in latest_decisions:
                latest_decisions[d.candidate_id] = d  # first hit per candidate = most recent

    out = []
    for c in candidates:
        d = latest_decisions.get(c.id)
        ltp = prices.get(c.symbol)
        limit_distance_pct = None
        if ltp is not None and d and d.proposed_price and d.action == "WAIT":
            limit_distance_pct = round((ltp - d.proposed_price) / d.proposed_price * 100.0, 2)
        out.append({
            "id": c.id, "symbol": c.symbol, "source_tab": c.source_tab,
            "decision_label": c.decision_label, "conviction_score": c.conviction_score,
            "signal_price": c.signal_price, "received_at": iso_utc(c.received_at),
            "consumed": c.consumed,
            "fetch_count": seen.get(c.symbol, 1),
            "current_price": ltp,
            "latest_decision": {
                "action": d.action, "reasoning": d.reasoning,
                "proposed_qty": d.proposed_qty, "proposed_price": d.proposed_price,
                "proposed_stop": d.proposed_stop, "proposed_target": d.proposed_target,
                "risk_verdict": d.risk_verdict, "risk_verdict_reason": d.risk_verdict_reason,
                # 2026-09-18 fix (follow-on item #6): "cost_model" when this
                # WAIT came from Gate 5.6 specifically — lets the dashboard
                # badge/filter cost-gate rejections instead of relying on
                # string-matching `reasoning`. None for every other gate.
                "gate_tag": getattr(d, "gate_tag", None),
                "structure": _structure_view(getattr(d, "structure_json", None)),
                "evaluated_at": iso_utc(d.created_at),
                "limit_distance_pct": limit_distance_pct,
            } if d else None,
        })
    return out


def _structure_view(raw):
    """group 351: parsed trade_decisions.structure_json for the dashboard (None when absent / unreadable)."""
    if not raw:
        return None
    try:
        import json as _json
        v = _json.loads(raw)
        return v if isinstance(v, dict) else None
    except Exception:  # noqa: BLE001
        return None


@app.get("/time-machine/gate")
async def time_machine_gate_status(admin: Optional[str] = Depends(require_admin)):
    """E115: the Time Machine in live picking - mode, timer, counters, refusal rate, watched picks, last scans and checks. Read-only."""
    from entry_engine import tm_gate as _tmg
    return _tmg.status()


@app.post("/time-machine/scan")
async def time_machine_scan(wait: bool = False, reason: str = "manual", admin: Optional[str] = Depends(require_admin)):
    """E115: trigger a scan now - queue a fresh verdict for every pick being watched for the current entry bar. The timer, the Market Weather lock, the runner job
    and this route all do the same thing. Admin only; places nothing."""
    import asyncio as _aio
    from entry_engine import tm_gate as _tmg
    r = str(reason or "manual")[:40]
    return await _aio.to_thread(_tmg.scan, r if r.startswith(("manual", "runner", "weather", "timer")) else f"manual:{r}", bool(wait))


@app.get("/kronos/status")
async def kronos_status(admin: Optional[str] = Depends(require_admin)):
    """group 425: Kronos forecast gate - config and process counters since boot plus the last verdicts. Read-only; nothing in the entry path reads it."""
    from entry_engine import kronos_gate as _kg
    return _kg.stats()


@app.get("/swing/rank")
async def swing_rank(symbols: str = "", benchmark: str = "", limit: int = 30, screen_only: bool = False,
                     admin: Optional[str] = Depends(require_admin)):
    """E130 (swing-hold plan S1): READ-ONLY momentum ranking of the symbols given (or SWING_RANK_DEFAULT_SYMBOLS). 12-1 / 6-1 returns adjusted for volatility,
    200-day trend, distance from the 52-week high, ADX. Orders nothing, blocks nothing, writes nothing; nothing reads `screen` to decide."""
    try:
        import asyncio as _aio
        from swing import ranker
        snap = await _aio.to_thread(
            ranker.build_snapshot, [x for x in (symbols or "").split(",") if x.strip()], None, (benchmark or "").strip() or None)
        rows = snap.get("rows") or []
        if screen_only:
            rows = [r for r in rows if r.get("screen")]
        snap["rows"] = rows[: max(1, min(int(limit or 30), 200))]
        return snap
    except Exception as e:  # noqa: BLE001 - a read-only route must never 500
        return {"error": str(e)[:200], "read_only": True}


def _swing_jsonable(rows):
    from tz_utils import iso_utc
    out = []
    for r in rows:
        d = dict(r)
        for k in ("created_at", "updated_at"):
            if d.get(k) is not None and hasattr(d[k], "isoformat"):
                d[k] = iso_utc(d[k])
        out.append(d)
    return out


@app.get("/entry/guard-stats")
async def entry_guard_stats(admin: Optional[str] = Depends(require_admin)):
    """E257: how often the day-spike and gain-room range guards held, only logged, passed, or had no data to judge (in-process, since the last restart). Read-only."""
    from entry_engine import day_spike_gate as _dsg
    return {"since_restart": True, "spike_mode": _dsg._spike_mode(), "range_mode": _dsg._range_mode(), **_dsg.guard_stats()}


@app.get("/live/state")
@_offload
def live_state_route(admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E283: Real Trade's live state for the Calibration tab in one read: the pool figures (trade_accounts), the heat numbers (own + the other service's) and how the newest
    ENTER decisions were stamped by setup. Read-only; each part answers on its own."""
    try:
        from execution import live_state as _ls
        return {"ok": True, "service": "real-trade", **_ls.snapshot(db)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}


@app.get("/swing/status")
@_offload
def swing_status(admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E132 (swing plan S3-S5): the swing lane at a glance. Read-only."""
    try:
        from swing import engine as _se, live as _sl
        from swing.repo import SqlRepo
        repo = SqlRepo(db)
        scan = repo.latest_run("scan", ok_only=False)
        out = {"mode": config.SWING_MODE, "live_real_enabled": bool(config.SWING_LIVE_REAL_ENABLED), "max_trade_value": config.SWING_MAX_TRADE_VALUE, "min_trade_value": config.SWING_MIN_TRADE_VALUE,
               "max_positions": config.SWING_MAX_POSITIONS, "max_hold_days": config.SWING_MAX_HOLD_DAYS,
               "universe_size": len(_se.universe_symbols()), "universe_source": _se.universe_source(), "scan": {k: (scan or {}).get(k) for k in ("day", "ok", "summary")}, "scan_universe": ((_se.latest_scan(repo) or {}).get("universe")), "runtime": _se.runtime_state(),
               "shadow": _se.report(repo, "SHADOW"), "pause": {}, "open_positions": []}
        for m in ("DEMO", "REAL"):
            p, why = _sl.pause_for(repo, m)
            out["pause"][m] = {"paused": p, "why": why}
            out["open_positions"] += [{"mode": m, "symbol": x.symbol, "qty": x.qty_open, "entry": x.avg_entry_price, "stop": x.current_stop, "opened_at": str(x.opened_at)}
                                      for x in _sl.swing_positions(db, m)]
        out["planned"] = _swing_jsonable(repo.trades(kind="SHADOW", status="PLANNED"))
        out["wiring"] = _sl.wiring(db, repo)      # E138: schedule loop / gate switches / eDIS / newest scan; wiring.problems is empty when nothing would stop the lane
        return out
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


@app.get("/swing/ledger")
@_offload
def swing_ledger(kind: str = "", status: str = "", limit: int = 300, admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E132: the swing ledger rows (SHADOW = what the lane would have done, LIVE = real DEMO / REAL orders), newest first. Read-only."""
    try:
        from swing.repo import SqlRepo
        rows = SqlRepo(db).trades(kind=(kind.upper() or None), status=(status.upper() or None), limit=max(1, min(int(limit), 2000)), newest_first=True)
        return {"count": len(rows), "rows": _swing_jsonable(rows)}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


@app.get("/swing/snapshots")
@_offload
def swing_snapshots(days: int = 60, admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E132: the saved daily rankings (compact rows) for scripts/swing_shadow_report.py. Read-only."""
    try:
        import json as _json
        from models import SwingRun
        runs = db.query(SwingRun).filter(SwingRun.kind == "scan", SwingRun.ok == True).order_by(SwingRun.day.desc()).limit(max(1, min(int(days), 400))).all()  # noqa: E712  Oracle-safe `= 1` (see swing/repo.py)
        return {"snapshots": [{"asof_bar_date": r.day, **{k: v for k, v in _json.loads(r.detail or "{}").items() if k in ("rows", "n_ranked", "n_screen")}} for r in reversed(runs)]}
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


@app.get("/swing/report")
@_offload
def swing_report(kind: str = "SHADOW", mode: str = "", since: str = "", admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E132: verdict (NOT_ENOUGH_DATA / USEFUL / NO_EDGE) of the CLOSED swing ledger trades after costs. Read-only. E135: `since=YYYY-MM-DD` counts only picks signalled on or after that day (use the day the stock list changed)."""
    try:
        from swing import engine as _se
        from swing.repo import SqlRepo
        k = (kind or "SHADOW").upper()
        return _se.report(SqlRepo(db), k if k in ("SHADOW", "LIVE") else "SHADOW", (mode or "").upper() or None, since=(since or "").strip() or None)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)[:200]}


@app.post("/swing/scan")
async def swing_scan_now(admin: Optional[str] = Depends(require_admin)):
    """E132: start the evening scan now on a background thread (it records shadow rows; it orders nothing). Refused while SWING_MODE=off."""
    from swing import engine as _se, live as _sl
    if str(config.SWING_MODE).lower() == "off":
        return {"started": False, "reason": "SWING_MODE is off"}
    from db import get_session_factory
    return {"started": bool(_se.scan_in_thread(get_session_factory(), _sl.held_symbols)), "runtime": _se.runtime_state()}


@app.post("/swing/resume")
@_offload
def swing_resume(mode: str = "DEMO", admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E132 (plan S5): clear the swing auto-pause for a mode. Only trades closed AFTER this count towards the next pause."""
    m = (mode or "").upper()
    if m not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    from swing.repo import SqlRepo
    from tz_utils import ist_today_str
    SqlRepo(db).add_run("resume", ist_today_str(), m, True, f"resumed by {admin or 'admin'}")
    return {"ok": True, "mode": m}


@app.post("/swing/probe")
async def swing_probe(phase: str = "status", yes: bool = False, symbol: str = "", kind: str = "forever", admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """E132 (swing plan S4): does a resting Dhan stop on a CNC holding survive the night? phase=open places a REAL 1-share CNC BUY + stop (needs yes=true, REAL armed,
    09:30-14:30 IST); phase=check (a LATER trading morning) reads the stop back and cleans up; phase=status only shows the last result.
    E261: kind=forever (default) tests Dhan's Forever Order (good-till-triggered); kind=day is the old normal STOP_LOSS, which Dhan drops at the close."""
    import asyncio as _aio
    from swing import probe
    from swing.repo import SqlRepo
    repo = SqlRepo(db)
    ph = (phase or "status").lower()
    if ph == "status":
        last = probe.last_probe(repo)
        return {"verdict": (last or {}).get("verdict", "NOT_RUN"), "steps": list((last or {}).get("check_steps") or []), "line": f"SWING PROBE (last): {(last or {}).get('verdict', 'NOT_RUN')} - {(last or {}).get('check_reason') or (last or {}).get('summary') or 'never run'}", "last": last}
    if ph not in ("open", "check"):
        raise HTTPException(status_code=400, detail="phase must be open, check or status")
    if not yes:
        return {"verdict": "NOT_RUN", "line": "SWING PROBE: SKIPPED - tick the confirmation: this places a real 1-share order", "steps": []}
    gate = db.query(models.TradeGateState).filter_by(mode="REAL").first()
    armed = bool(gate is not None and gate.armed)
    fn = (lambda: probe.open_phase(db, repo, armed, symbol, kind)) if ph == "open" else (lambda: probe.check_phase(db, repo, armed))
    return await _aio.to_thread(fn)


@app.get("/review-fixes/status")
@_offload
def review_fixes_status(admin: Optional[str] = Depends(require_admin), db: Session = Depends(get_db)):
    """group 473: one read-only view of the 20 Oct review fixes (groups 470-472): the effective settings, whether the late-entry cut-off is
    blocking now, today's losing stop-outs and their symbols, and the opening-range shadow counters since boot. Nothing reads it to decide."""
    try:
        from entry_engine import calendar_gate, orb_bars, orb_shadow, stopout_guard
        out = {
            "overnight_hold_enabled": bool(config.OVERNIGHT_HOLD_ENABLED),
            "entry_last_time_ist": config.ENTRY_LAST_TIME_IST,
            "late_entry_blocked_now": calendar_gate.late_entry_block_reason(),
            "stop_overshoot_allowance_pct": config.STOP_OVERSHOOT_ALLOWANCE_PCT,
            "entry_min_qty": config.ENTRY_MIN_QTY,
            "entry_min_qty_mode": getattr(config, "ENTRY_MIN_QTY_MODE", "cost"),
            "broker_stop_enabled": bool(config.BROKER_STOP_ENABLED),
            "orb": {"mode": config.ORB_MODE, **orb_shadow.stats(), "bars": orb_bars.stats()},          # E113: bars.hit / miss / stale = how many decisions carried the close-trigger fields
            "stopout_guard": {"enabled": bool(config.STOPOUT_GUARD_ENABLED), "day_pause_n": config.STOPOUT_DAY_PAUSE_N,
                              "symbol_block": bool(config.STOPOUT_SYMBOL_BLOCK)},
        }
        from entry_engine import size_ladder
        out["size_ladder"] = {"enabled": bool(config.SIZE_LADDER_ENABLED), **size_ladder.status(db, "REAL", config.MAX_TRADE_VALUE)}
        for m in ("REAL", "DEMO"):
            n, syms = stopout_guard.stopouts_today(db, m)
            out["stopout_guard"][m.lower()] = {"losing_stopouts_today": n, "symbols": sorted(syms),
                                               "paused": stopout_guard.pause_reason_from(n)}
        return out
    except Exception as e:  # noqa: BLE001 - status route must never 500
        return {"error": str(e)[:200]}


@app.get("/timesfm/status")
async def timesfm_status(admin: Optional[str] = Depends(require_admin)):
    """group 434: TimesFM parameter record (Gate 4g, log only) - config and process counters since boot plus the last verdicts. Read-only; nothing in the entry path reads it."""
    from entry_engine import timesfm_gate as _tg
    return _tg.stats()


@app.get("/regime-rules/status")
async def regime_rules_status(admin: Optional[str] = Depends(require_admin)):
    """E273 round 7: rules that switch by market regime (live soft penalty) - config, the rule table, counters since boot (penalised / skipped included) and the last verdicts. Read-only."""
    from entry_engine import regime_rules as _rr
    return _rr.stats()


@app.get("/structure/status/{mode}")
async def structure_status(
    mode: str, hours: int = 24, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """group 355: how the daily market-structure gate is behaving - config, process counters since boot, and what the stored ENTRY decisions
    of the last `hours` say (coverage = share with a usable structure, would_reject / enforced, reason buckets, the symbols it
    turned away with the move since). Read-only; nothing in the entry path reads it back."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    from entry_engine import structure_gate as _sg
    hours = min(max(int(hours), 1), 24 * 14)
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    rows: list = []
    prices: dict = {}
    try:
        def _load_structure_rows():
            _q = (db.query(models.TradeDecision)
                  .filter(models.TradeDecision.mode == mode, models.TradeDecision.decision_type == "ENTRY",
                          models.TradeDecision.structure_json.isnot(None), models.TradeDecision.created_at >= since)
                  .order_by(models.TradeDecision.created_at.desc()).limit(2000).all())
            return [{"symbol": d.symbol, "created_at": iso_utc(d.created_at), "price": d.proposed_price,
                     "structure_json": d.structure_json} for d in _q]
        rows = await _db_off_loop(_load_structure_rows)   # round 665 (D7c): query off the event loop
        rejected = list(dict.fromkeys(r["symbol"] for r in rows if '"would_reject":true' in (r["structure_json"] or "")))[:30]
        prices = await _live_prices(rejected)
    except Exception as e:  # noqa: BLE001 - a status page must not raise
        logger.warning("structure status query failed: %s", e)
    try:
        from exit_engine import structure_exit as _structure_exit
        _exit_stats = _structure_exit.stats()      # group365: what the daily structure did to OPEN positions (read-only)
    except Exception as e:  # noqa: BLE001
        _exit_stats = {"error": str(e)[:120]}
    def _structure_payload():   # round 665 (D7c): mode_for(mode, db) / oos_count(db, mode) hit the DB
        return {"mode": mode, "gate_mode": _sg.mode_for(mode), "gate_mode_effective": _sg.mode_for(mode, db), "oos_observations": _sg.oos_count(db, mode), "oos_needed": config.STRUCTURE_ENFORCE_MIN_OOS, "hours": hours, "process": _sg.stats(), "stored": _sg.tally_decisions(rows, prices),
                "exit": _exit_stats}
    return await _db_off_loop(_structure_payload)


@app.get("/structure/observations/{mode}")
async def structure_observations(
    mode: str, days: int = 60, recent: int = 40, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """group356/365: the structure-gate edge report - did the stocks it passed / turned away go up or down over the next 1/5/10/20 sessions
    (needs STRUCTURE_EDGE_MIN_N finished rows per side before it draws a conclusion). Read-only."""
    mode = mode.upper()
    if mode not in ("DEMO", "REAL"):
        raise HTTPException(status_code=400, detail="mode must be DEMO or REAL")
    from entry_engine import structure_observation as _so
    import asyncio as _aio
    try:
        return await _aio.to_thread(_so.report, db, mode, days, recent)
    except Exception as e:  # noqa: BLE001 - a report page must not raise
        logger.warning("structure observations report failed: %s", e)
        return {"mode": mode, "error": str(e)[:160]}


class ManualCloseRequest(BaseModel):
    qty: Optional[int] = None  # None = close the whole open qty


@app.post("/positions/{mode}/{position_id}/close")
async def manual_close_position(
    mode: str, position_id: int, body: ManualCloseRequest = ManualCloseRequest(),
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Manual override — close a position right now, independent of
    whether the automatic exit cycle would currently trigger on it.
    Always allowed regardless of armed state, same policy as
    dhan_client.cancel_order: exiting a position is never something the
    system should refuse just because trading is disarmed.

    BUG FIX (2026-09-10, decision #32 follow-up): this route called
    _send_real_sell (REAL) / _pf_close_position (DEMO) with no lock at
    all — a manual close landing at the same instant as auto-pilot's exit
    tick or a full cycle evaluating this SAME position would send two
    independent SELL orders for it (once via this route, once via
    exit_engine), the exact duplicate-order race /cycle/run/{mode} was
    fixed for. Now takes the same per-mode lock, non-blocking, 409 if a
    cycle currently holds it. The position/qty lookup moves inside the
    locked section so a retry after a 409 re-reads current qty_open
    rather than acting on a value read before the race window.

    BUG FIX (session47): switched from the entry lock to the dedicated
    exit lock (_get_exit_lock) — this route has nothing to do with
    candidate screening/entry, so it should never queue behind a slow
    full cycle's entry phase, only behind another exit-side operation
    (which is brief). See execution/auto_pilot.py's _get_exit_lock
    docstring for the full split reasoning; cycle_runner.py's own exit
    stage now acquires this same lock so the two can never race each
    other for the same position."""
    mode = mode.upper()

    from execution.auto_pilot import _get_exit_lock
    lock = _get_exit_lock(mode)
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                f"An exit for {mode} is already being processed — try again in a moment."
            ),
        )
    try:
        position = db.query(models.TradePosition).filter_by(id=position_id, mode=mode).first()
        if position is None:
            raise HTTPException(status_code=404, detail="Position not found")
        if position.status not in ("OPEN", "PARTIALLY_CLOSED"):
            raise HTTPException(status_code=409, detail=f"Position is {position.status} — nothing to close.")

        qty = body.qty or position.qty_open
        qty = min(qty, position.qty_open)
        if qty <= 0:
            raise HTTPException(status_code=400, detail="qty must be positive")

        if mode == "DEMO":
            from market_feed.feed import get_quotes
            ticks = await get_quotes([position.symbol], priority=True)   # open position (group152)
            tick = ticks.get(position.symbol)
            if tick is None:
                raise HTTPException(status_code=503, detail=f"No current price available for {position.symbol} — try again shortly.")
            pnl = _pf_close_position(db, position, tick, qty, "manual_close")
            log_action(db, actor=admin or "admin", action="MANUAL_CLOSE", mode=mode,
                       detail=f"{position.symbol} qty={qty} pnl={pnl:+.2f}")
            return {"ok": True, "mode": mode, "symbol": position.symbol, "qty_closed": qty, "pnl": pnl}
        else:
            from exit_engine.exit import _send_real_sell, _has_pending_real_sell
            # BUG FIX (2026-09-10, session21c real-trade-service audit):
            # missing the same guard manual_engine.evaluate_manual_order's
            # SELL path already carries (see that fix's comment for the
            # full incident reasoning) and auto_pilot._eod_squareoff also
            # carries — this route sent a SELL with no check at all for an
            # earlier SELL still awaiting broker fill confirmation. The
            # per-mode lock above only rules out a SIMULTANEOUS send (e.g.
            # an exit-cycle tick sending its own SELL for this same
            # position right now); it does NOT rule out an EARLIER tick's
            # SELL that already finished sending (and released the lock)
            # but hasn't been broker-confirmed yet — record_real_exit_sent's
            # full=False path (a partial target-hit exit) deliberately
            # leaves the position OPEN/PARTIALLY_CLOSED with qty_open only
            # decremented once reconcile_real_orders() confirms the fill,
            # so this route's own position lookup above would still show
            # the pre-partial-exit qty_open while that first SELL is still
            # working at the broker. A dashboard "Close Position" click
            # landing in that window would fire a SECOND MARKET SELL over
            # shares already covered by a pending order — an oversell risk
            # with real money. Refuse cleanly instead, same as the manual
            # ticket's own SELL confirm does.
            if _has_pending_real_sell(db, position.symbol):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"A SELL for {position.symbol} is already sent to Dhan and awaiting "
                        "fill confirmation — wait for it to settle before closing again."
                    ),
                )
            # BUG FIX (2026-09-10, session21d real-trade-service audit):
            # _send_real_sell is a plain synchronous function — it calls
            # dhan_client.get_security_id (which can trigger a full security-
            # master reload: an httpx GET + pandas parse of Dhan's whole NSE
            # scrip list on a cold/expired cache) and dhan_client.place_order
            # (a synchronous dhanhq SDK call), both real network I/O. Calling
            # it directly here ran that network I/O straight on the shared
            # main event loop while this coroutine sat "awaiting" nothing —
            # the same class of block auto_pilot.py's event-loop-isolation
            # fix (see that module's docstring point 4) exists to prevent,
            # just via a different route than /cycle/run or
            # /manual-order/confirm (already fixed this session). Runs it on
            # a worker thread instead; safe for the same reason those fixes
            # are — this coroutine does nothing else with `db` until the
            # awaited call returns.
            import asyncio as _asyncio

            def _run_close_send_sync() -> bool:
                full = qty >= position.qty_open
                return _send_real_sell(db, position, qty, "manual_close", full=full)

            sent = await _asyncio.to_thread(_run_close_send_sync)
            if not sent:
                raise HTTPException(status_code=502, detail="Dhan rejected the manual close order — see server logs.")
            log_action(db, actor=admin or "admin", action="MANUAL_CLOSE_SENT", mode=mode,
                       detail=f"{position.symbol} qty={qty} sent to Dhan, awaiting confirmation")
            return {"ok": True, "mode": mode, "symbol": position.symbol, "qty_sent": qty, "status": "pending_broker_confirmation"}
    finally:
        lock.release()


@app.post("/orders/{mode}/{order_id}/cancel")
async def manual_cancel_order(
    mode: str, order_id: int,
    admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db),
):
    """Manual override — cancel a still-resting order (PLACED, or PARTIAL —
    Dhan PART_TRADED — where only the unfilled remainder gets cancelled;
    whatever already filled stays booked). Always allowed regardless of
    armed state (matches dhan_client.cancel_order's own policy: backing
    out of a pending order is never gated by arming).

    BUG FIX (2026-09-10, decision #32 follow-up): the local
    order.status = "CANCELLED" write below was unconditional and used the
    `order` object read at the top of this request — if a reconcile pass
    (auto-pilot tick, a Run Cycle, or another admin action) committed a
    FILLED/PARTIAL status for this same order in the gap between that read
    and this write, this request would silently stomp it back to
    CANCELLED, leaving the order looking cancelled here while the shares
    were actually filled and booked at the broker (cash moved, position
    opened) — a misleading, hard-to-notice divergence between this
    system's own records and reality, even though it doesn't double-send
    anything to Dhan. Same per-mode lock as the other manual routes above
    closes the gap: the order is re-read fresh for its status check right
    after acquiring the lock, so a concurrent reconcile's write is always
    visible before this route decides whether there's still anything to
    cancel."""
    mode = mode.upper()

    # BUG FIX (session47): the order being cancelled could be a resting BUY
    # (races entry_engine's check_pending_fills, which runs under the entry
    # lock) or a resting SELL (races reconcile/exit_engine, which now run
    # under the dedicated exit lock — see execution/auto_pilot.py's
    # _get_exit_lock docstring). Rather than guess which from the order row
    # before acquiring anything, this now takes BOTH locks (entry first,
    # then exit — the same fixed ordering cycle_runner.py uses, so this can
    # never deadlock against it), non-blocking, 409 if either is busy. This
    # is intentionally conservative: a cancel is not as time-critical as an
    # exit, so it's fine for it to wait out a slow entry cycle in the rare
    # case it's cancelling a resting BUY.
    from execution.auto_pilot import _get_lock, _get_exit_lock
    entry_lock = _get_lock(mode)
    exit_lock = _get_exit_lock(mode)
    if not entry_lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                f"A cycle for {mode} is already in progress (auto-pilot or a prior manual trigger). "
                "Try again once the current cycle finishes."
            ),
        )
    if not exit_lock.acquire(blocking=False):
        entry_lock.release()
        raise HTTPException(
            status_code=409,
            detail=(
                f"An exit-side operation for {mode} is already in progress — try again in a moment."
            ),
        )
    try:
        db.expire_all()  # force a fresh read — a concurrent reconcile may have just committed
        order = db.query(models.TradeOrder).filter_by(id=order_id, mode=mode).first()
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        if order.status not in ("PLACED", "PARTIAL"):
            raise HTTPException(status_code=409, detail=f"Order is {order.status} — nothing to cancel.")

        if mode == "REAL" and order.dhan_order_id:
            # BUG FIX (2026-09-10, session21d real-trade-service audit):
            # dhan_client.cancel_order is a synchronous dhanhq SDK call
            # (real network I/O) invoked directly on the shared main event
            # loop — same class of block as the manual-close fix just above
            # and the /cycle/run, /manual-order/confirm fixes earlier this
            # session. Runs it on a worker thread instead.
            import asyncio as _asyncio
            try:
                await _asyncio.to_thread(
                    dhan_client.cancel_order, db, is_armed=True, dhan_order_id=order.dhan_order_id
                )
            except Exception as e:
                raise HTTPException(status_code=502, detail=f"Dhan rejected the cancel: {e}")

        order.status = "CANCELLED"
        order.updated_at = datetime.now(timezone.utc)
        db.add(models.TradeOrderEvent(order_id=order.id, event_type="CANCELLED", detail="Manually cancelled by admin"))
        await _commit_off_loop(db)
        log_action(db, actor=admin or "admin", action="MANUAL_CANCEL", mode=mode, detail=f"order {order.id} ({order.symbol})")
        return {"ok": True, "mode": mode, "order_id": order.id, "status": "CANCELLED"}
    finally:
        exit_lock.release()
        entry_lock.release()


# ── E75: trade journal notes (reason + feeling), the Real Trade twin of Position Stocks E30 ─────────────────────────────────────────────────
class JournalNoteRequest(BaseModel):
    reason: Optional[str] = None
    emotion: Optional[str] = None


@app.put("/journal/notes/{mode}/{position_id}")
def journal_put_note(mode: str, position_id: int, body: JournalNoteRequest,
                     admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Save (or, with both fields blank, remove) the reason and feeling of one position. Descriptive only: nothing reads a note to allow, block or size a trade."""
    if not config.JOURNAL_NOTES_ENABLED:
        raise HTTPException(status_code=409, detail="Journal notes are switched off (JOURNAL_NOTES_ENABLED, Real Money Calibration page)")
    try:
        reason, emotion = journal_notes.clean_reason(body.reason), journal_notes.clean_emotion(body.emotion)
    except journal_notes.JournalInputError as e:
        raise HTTPException(status_code=400, detail=str(e))
    pos = db.query(models.TradePosition).filter_by(id=position_id, mode=mode.upper()).first()
    if pos is None:
        raise HTTPException(status_code=404, detail="Position not found for this mode (it may have been cleaned up)")
    row = journal_notes.upsert(db, models.TradeJournalNote, pos, reason, emotion)
    return {"ok": True, "removed": row is None, "note": journal_notes.note_dict(row, iso_utc) if row is not None else None}


@app.get("/journal/notes/{mode}")
def journal_list_notes(mode: str, limit: int = 200, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Newest-first notes of this mode, win rate / P&L by feeling over closed trades, and the recent manual positions that have no note yet."""
    m = mode.upper()
    lim = max(1, min(int(limit), 1000))
    notes = (db.query(models.TradeJournalNote).filter_by(mode=m)
             .order_by(models.TradeJournalNote.updated_at.desc()).limit(lim).all())
    journal_notes.refresh_snapshots(db, models.TradeJournalNote, models.TradePosition, notes)
    recent = (db.query(models.TradePosition).filter_by(mode=m)
              .order_by(models.TradePosition.opened_at.desc()).limit(lim).all())
    return {
        "enabled": bool(config.JOURNAL_NOTES_ENABLED),
        "emotions": list(journal_notes.EMOTIONS),
        "max_reason": journal_notes.MAX_REASON,
        "notes": [journal_notes.note_dict(n, iso_utc) for n in notes],
        **journal_notes.summarize(notes),
        "manual_without_note": journal_notes.untagged_manual(recent, [n.position_id for n in notes]),
    }


@app.post("/reconcile/{mode}")
async def manual_reconcile(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Manual trigger for the same broker reconciliation that also runs
    automatically at the end of every REAL Run Cycle — exposed on its own
    so a stuck/PLACED order can be re-checked against Dhan without waiting
    for (or re-running) a full cycle.

    BUG FIX (2026-09-10, decision #32 follow-up): this endpoint called
    reconcile_real_orders() completely unguarded — a click here could run
    concurrently with a manual Run Cycle or an in-flight auto-pilot tick
    for the same mode, double-booking a fill or double-closing a position
    exactly like the /cycle/run/{mode} race. Now takes the same per-mode
    lock, non-blocking, and returns 409 immediately if a cycle already
    holds it — same contract as /cycle/run/{mode}, so the admin gets an
    explicit "try again" instead of a silent race.

    BUG FIX (session47): switched from the entry lock to the dedicated
    exit lock (_get_exit_lock) — this was the exact route the dashboard
    screenshot showed failing with "cycle already in progress" while a
    full cycle's slow candidate-screening phase was running, even though
    reconcile has nothing to do with candidate screening. cycle_runner.py's
    own reconcile step now also runs under this same exit lock, so this
    route only ever contends with another brief exit-side operation, never
    the slow entry phase. See execution/auto_pilot.py's _get_exit_lock
    docstring for the full split reasoning."""
    mode = mode.upper()
    if mode != "REAL":
        return {"ok": True, "mode": mode, "note": "DEMO has nothing to reconcile — fills are simulated, not broker-confirmed."}
    from execution.auto_pilot import _get_exit_lock
    from execution.reconcile import reconcile_real_orders
    lock = _get_exit_lock(mode)
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                f"An exit-side operation for {mode} is already in progress — try again in a moment."
            ),
        )
    try:
        # BUG FIX (2026-09-10, session21d real-trade-service audit):
        # reconcile_real_orders() is `async def` but its actual work
        # (dhan_client.get_order_list, import_broker_holdings,
        # holdings_sync_reconcile, every db.query/commit) is entirely
        # synchronous underneath — awaiting it directly here ran all of
        # that network I/O + DB work straight on the shared main event
        # loop. The exact same function, called from auto_pilot's ticks,
        # already runs on a worker thread (see that module's docstring
        # point 4); this manual trigger route never got the same
        # treatment. Runs it the same way.
        import asyncio as _asyncio

        def _run_reconcile_sync():
            return _asyncio.run(reconcile_real_orders(db))

        result = await _asyncio.to_thread(_run_reconcile_sync)
        from execution.auto_pilot import _mark_reconciled
        _mark_reconciled(mode)  # see auto_pilot.py's REAL_RECONCILE_MIN_INTERVAL_SECONDS comment
    finally:
        lock.release()
    return {"ok": True, "mode": mode, **result}


@app.post("/reconcile/{mode}/holdings-sync")
@_offload
def manual_holdings_sync(mode: str, admin: Optional[str] = Depends(require_admin_if_real), db: Session = Depends(get_db)):
    """Manual, on-demand trigger for JUST the ghost-position sweep (see
    portfolio.holdings_sync_reconcile) — the same check that also runs
    automatically as part of every full reconcile_real_orders() pass
    (manual_reconcile above, or every REAL Run Cycle). Exposed on its own
    so a known DB-vs-broker mismatch (e.g. Stockky showing more OPEN
    positions than Dhan's own Portfolio page) can be fixed immediately
    without waiting for or re-running everything else reconcile does.

    BUG FIX (2026-09-10, decision #32 follow-up): same unguarded race as
    manual_reconcile above — holdings_sync_reconcile force-closes
    positions and refunds cash, so it must not run concurrently with a
    cycle that's also touching those same rows. Same lock, same
    non-blocking acquire, same 409-on-busy contract.

    BUG FIX (session47): switched to the dedicated exit lock, same reason
    and same effect as manual_reconcile above — see execution/
    auto_pilot.py's _get_exit_lock docstring."""
    mode = mode.upper()
    if mode != "REAL":
        return {"ok": True, "mode": mode, "note": "DEMO positions are simulated — nothing to sync against a broker."}
    from execution.auto_pilot import _get_exit_lock
    from portfolio.portfolio import holdings_sync_reconcile
    lock = _get_exit_lock(mode)
    if not lock.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                f"An exit-side operation for {mode} is already in progress — try again in a moment."
            ),
        )
    try:
        result = holdings_sync_reconcile(db)
    finally:
        lock.release()
    return {"ok": True, "mode": mode, **result}


@app.get("/audit-log")
@_offload
def audit_log(mode: Optional[str] = None, limit: int = 50, authorization: str = Header(default=""), db: Session = Depends(get_db)):
    # mode=None (all modes) or mode=REAL both require admin, since either
    # could surface REAL-mode activity; only an explicit mode=DEMO query
    # is open. Manual check (not Depends) since mode is optional here and
    # "no mode" must still resolve to "treat as REAL for auth purposes".
    require_admin_if_real(mode or "REAL", authorization)
    q = db.query(models.TradeAuditLog)
    if mode:
        q = q.filter_by(mode=mode.upper())
    rows = q.order_by(models.TradeAuditLog.occurred_at.desc()).limit(min(max(limit, 1), 200)).all()
    return [
        {"actor": r.actor, "action": r.action, "detail": r.detail, "mode": r.mode, "occurred_at": iso_utc(r.occurred_at)}
        for r in rows
    ]


# ── Routes: Live Dhan account data (read-only, admin-gated) ─────────────────

@app.get("/dhan/positions")
async def dhan_live_positions(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Live intraday + CNC positions from Dhan broker — not the service's own
    trade_positions table. Used by the dashboard to show what's actually
    open at the broker level, independent of reconciliation state."""
    try:
        positions = await _db_off_loop(dhan_client.get_positions, db)   # round 665 (D7c): broker HTTP + token read off the event loop
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.warning("dhan get_positions failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Dhan API error: {e}")
    # Group 208 (item 13): Dhan's positions carry no LTP and keep closed rows (netQty 0). `positions`
    # stays the raw list for compatibility; `rows` is the normalised view the dashboard should render.
    ltps: dict[str, float] = {}
    open_syms = broker_view.open_symbols(positions)
    if open_syms:
        try:
            from market_feed.feed import get_quotes
            ticks = await get_quotes(open_syms, priority=True)    # open holdings: reserved lane
            ltps = {sym: t.price for sym, t in ticks.items() if t is not None and t.price}
        except Exception as e:  # a quote failure must not hide the positions themselves
            logger.warning("dhan positions: LTP lookup failed (%s) — showing positions without LTP", e)
    rows = broker_view.normalize(positions, ltps)
    return {"ok": True, "positions": positions, "rows": rows,
            "open_count": sum(1 for r in rows if r["is_open"])}


@app.get("/dhan/holdings")
@_offload
def dhan_live_holdings(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Live demat holdings from Dhan."""
    try:
        holdings = dhan_client.get_holdings(db)
        return {"ok": True, "holdings": holdings}
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.warning("dhan get_holdings failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Dhan API error: {e}")


@app.get("/dhan/orders")
@_offload
def dhan_live_orders(admin: str = Depends(require_admin), db: Session = Depends(get_db)):
    """Live today's order list from Dhan broker."""
    try:
        orders = dhan_client.get_order_list(db)
        # group 261: the Dhan account is shared with position-stocks-service, so tag which orders are ours.
        import dhan_order_scope
        orders = dhan_order_scope.tag_dhan_orders(db, orders)
        return {"ok": True, "orders": orders}
    except dhan_client.DhanNotConnectedError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.warning("dhan get_order_list failed: %s", e)
        raise HTTPException(status_code=502, detail=f"Dhan API error: {e}")