"""
entry_engine/entry.py

ADAPTIVE THRESHOLD SYSTEM (improvement over previous fixed-snapshot approach):
═══════════════════════════════════════════════════════════════════════════════
The Aug-2026 patch hard-coded ENTRY_REGIME_MIN_SCORE=38. This was correct
for that market but freezes silently. This version uses adaptive_thresholds.py
to compute the regime gate dynamically from the 20th percentile of trailing
90-day market scores:
  - Bull market (scores 60-80): gate auto-loosens to ~55
  - Correction (scores 25-45):  gate tightens to ~28-32
  - Falls back to static 38 if < 30 days of history

Every WAIT reasoning string now includes the threshold age so the dashboard
shows: "market_score=31 < gate=38 (set 2026-08-28, 12d ago)" — making
frozen judgments visible at decision time, not just at code-review time.

All other entry logic (drift, R:R, conviction sizing, Dhan placement) unchanged.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
from env_util import env_float_safe, env_int_safe  # E503: a typo / blank setting must not stop the import
import threading
import time as _time_r600
from datetime import datetime, timedelta, timezone
import write_behind as _write_behind   # A3
from typing import Any, Optional

import httpx
from sqlalchemy.orm import Session

import config
from control.kit import current_profile as _ms_current_profile
from strategy_version import current as _sv_current
import cost_model
import entry_product
import models
from audit.logger import log_action, log_action_behind
from execution import dhan_client, heat_state, shared_daily_pnl, shared_exposure, shared_order_budget, shared_symbol_lock
from market_feed.feed import get_quotes, get_preview_quotes, MARKET_DATA_URL
from notifier import notify_async
from portfolio.portfolio import get_account, held_exposure_positions, record_real_order_sent, today_entry_count, today_loss_streak, working_buy_symbols
from risk_engine.effective_risk import effective_max_positions, effective_risk_pct
from risk_engine.engine import AccountState, OrderIntent, RiskVerdict, evaluate as risk_evaluate
from tz_utils import ist_now, is_market_open_ist
import pipeline_status as pstat
from watchlist_engine import symbol_filter as _symbol_filter
from execution.dhan_client import round_to_tick
from entry_engine import size_floor, gap_event, setup_live, setup_stamp, approve_first, calendar_gate, circuit_gate, event_risk, gate_or, kronos_gate, liquidity_gate, soft_gates, opening_gate, order_flow, opening_guard, opening_protect, orb_shadow, preopen, prev_day, regime_rules, stopout_guard, structure_gate, timesfm_gate, tm_gate, vix_gate, vwap_gate
from entry_engine import day_spike_gate, flow_gate, gap_rank, open_cues
from entry_engine import board_client as _board_client, shortlist as _shortlist
from entry_engine import pullback_rearm as _rearm
from entry_engine import size_ladder
from entry_engine import or_live as _or_live   # round 612: live OR rescue (soft gates only)
from entry_engine import or_shadow as _or_shadow   # round 599: shadow-only OR rules (record, never change an entry)
from entry_engine import setup_inputs as _setup_inputs   # E276 round 68
from entry_engine import conviction_size as _conviction_size   # E266

# §6 — corporate-action clamp for ATR inputs (return_sanity.py in service root)
try:
    from return_sanity import clamp_for_atr as _clamp_for_atr
except ImportError:
    def _clamp_for_atr(x):
        return None if x is None or not math.isfinite(x) or abs(x) > 30.0 else x

logger = logging.getLogger("real-trade-entry")


# Round 600: how many times the setup walk raised since this process started, and when each symbol was last warned about (one WARNING per symbol per 300 s).
SETUP_WALK_ERRORS = {"count": 0}
_WALK_ERR_WARNED: "dict[str, float]" = {}


def _walk_error_note(symbol: str, exc: BaseException) -> None:
    """Round 600: count a setup-walk failure and log it at WARNING (throttled per symbol). Never raises."""
    try:
        SETUP_WALK_ERRORS["count"] += 1
        now = _time_r600.time()
        if now - _WALK_ERR_WARNED.get(symbol, 0.0) >= 300.0:
            _WALK_ERR_WARNED[symbol] = now
            logger.warning("entry_engine: setup walk FAILED for %s (%s: %s); inside the no-setup window the entry waits instead of going on as a plain entry "
                           "(%d walk failure(s) since start)", symbol, type(exc).__name__, exc, SETUP_WALK_ERRORS["count"], exc_info=True)
    except Exception:  # noqa: BLE001 - a diagnostics failure must not matter
        logger.debug("entry_engine: walk error note failed", exc_info=True)


# ── Stop / target constants ───────────────────────────────────────────────────
ATR_STOP_MULTIPLIER   = 1.5
ATR_TARGET_MULTIPLIER = 3.0
MIN_STOP_PCT  = 2.0
MAX_STOP_PCT  = 6.0
FLAT_STOP_PCT   = 3.2
FLAT_TARGET_PCT = 6.5

# ── Entry quality gates (env-overridable, adaptive layer applies on top) ──────
MIN_REWARD_RISK_RATIO = env_float_safe("ENTRY_MIN_REWARD_RISK", 2.0, lo=0)
MAX_ENTRY_DRIFT_ATR   = env_float_safe("ENTRY_MAX_DRIFT_ATR", 0.75, lo=0)

# Static fallback for regime gate — adaptive layer overrides this at runtime.
REGIME_MIN_SCORE_STATIC = env_int_safe("ENTRY_REGIME_MIN_SCORE", 38)

# Conviction sizing
CONVICTION_MIDPOINT  = env_float_safe("ENTRY_CONVICTION_MIDPOINT", 65.0)
CONVICTION_MAX_SCALE = env_float_safe("ENTRY_CONVICTION_MAX_SCALE", 0.25, lo=0)

# BUG FIX (31-Aug-2026): this set used to be {"BUY NOW", "PREPARE TO BUY"}
# only — a straight copy-paste of candidate_engine/candidates.py's own
# _ACTIONABLE_DECISIONS at the time. When the volume-shock momentum track
# was added there (see candidates.py's _refresh_volume_shock_candidates —
# "Option A (Issue 1 fix)"), it started inserting TradeCandidate rows with
# decision_label "VOLUME_SHOCK" / "VOLUME_SHOCK_HIGH_CONVICTION" /
# "VOLUME_SHOCK_UPPER_CIRCUIT", but this file's copy of the set was never
# updated to match. Every volume-shock candidate — the entire point of that
# track — was therefore permanently stuck on WAIT with "Source decision
# 'VOLUME_SHOCK' is not actionable for entry.", visible in the dashboard's
# Live Cycle Status (candidates found, 0 entered, all WAIT) even though
# candidate_engine was finding and inserting them correctly. There is
# nothing else gating these labels anywhere else in the entry path, so this
# was a straight dead-end for that whole feature, not a deliberate filter.
_ACTIONABLE_DECISIONS = {
    "BUY NOW", "PREPARE TO BUY",
    "VOLUME_SHOCK", "VOLUME_SHOCK_HIGH_CONVICTION", "VOLUME_SHOCK_UPPER_CIRCUIT",
}

# 2026-09-18 fix (user audit finding): candidate_engine's own backtest note
# (see candidate_engine/candidates.py, the "HIGH CONVICTION classification"
# block) shows the base VOLUME_SHOCK tier at a 48.1% win rate with a mean
# +0.66% next-day return — essentially a coin flip with an edge too thin to
# survive round-trip transaction costs (see cost_model.py / Gate 5.6 below),
# while VOLUME_SHOCK_HIGH_CONVICTION (55.7% win, +2.28%) and
# VOLUME_SHOCK_UPPER_CIRCUIT (69.7% win, +5.22%) are real edges. Off by
# default: base-tier candidates still get written (visible on the dashboard
# as WAIT, same as any other gate) but never auto-entered until explicitly
# turned back on — e.g. once account size makes the cost-to-edge ratio less
# punishing, or a recalibration shows a better live win rate than the
# original backtest.
VOLUME_SHOCK_BASE_TIER_AUTO_ENTRY_ENABLED = os.getenv(
    "VOLUME_SHOCK_BASE_TIER_AUTO_ENTRY_ENABLED", "false"
).lower() == "true"

# ── Adaptive regime cache (2-minute TTL to avoid DB hit every candidate) ─────
_regime_cache: dict = {"score": None, "threshold": None, "source": None, "ts": 0.0}
_REGIME_TTL_S = 120.0
# 2026-09-12 fix (audit finding): auto_pilot.py's 2026-09-10 event-loop-
# isolation change moved DEMO/REAL full-cycle ticks onto separate OS
# threads (see that file's module docstring, "Known residual" section,
# which explicitly named this cache as the one place the change mattered).
# _regime_cache is a plain module-level dict read/written without any lock,
# so two threads could each see it as stale, both fetch, then both write —
# last-writer-wins. That was flagged there as benign (worst case: one
# wasted duplicate fetch, never a correctness issue for order placement or
# sizing) but is trivially fixable, so it's fixed here: a threading.Lock
# around the read-check-write block below. This does NOT change the
# TTL/staleness semantics at all — it only serializes which thread gets to
# be the one that refreshes the cache when it's stale.
_regime_cache_lock = threading.Lock()


def _early_cash_gate_enabled() -> bool:
    """Round 209: ENTRY_EARLY_CASH_GATE (default on) - skip, before any fetch, a candidate whose single share costs more than the spendable cash."""
    return ((os.getenv("ENTRY_EARLY_CASH_GATE") or "").strip() or "1").lower() not in ("0", "false", "no", "off")


def _one_share_cash_reason(price, cash) -> Optional[str]:
    """Round 209: the risk engine's check 5b (cash // entry_price <= 0 -> REJECTED "cash_available_cap") asked early, on the live price, which is never
    above the entry price. Same wording as that check. None = one share fits, or the price / cash is unknown (fail open). Never raises."""
    try:
        p, c = float(price), float(cash)
    except (TypeError, ValueError):
        return None
    if not (p > 0) or c != c:                       # no price, or NaN cash
        return None
    if c >= p:
        return None
    return f"\u20b9{c:.2f} available is not enough for even 1 share at \u20b9{p:.2f}."


def _regime_threshold_ttl_s() -> float:
    """Round 207: how long the history-based regime threshold is reused (REGIME_THRESHOLD_CACHE_S, default 600 s, 0 = read every time)."""
    try:
        return max(0.0, float(((os.getenv("REGIME_THRESHOLD_CACHE_S") or "").strip() or "600")))
    except ValueError:
        return 600.0


async def _get_market_regime(db: Session) -> tuple[bool, int, int, str]:
    """
    Returns (regime_ok, market_score, threshold_used, threshold_source).

    NEW vs original:
      - Persists the fetched score to MarketRegimeHistory for adaptive learning.
      - Gets threshold from adaptive_thresholds.adaptive_regime_threshold(db)
        instead of the static REGIME_MIN_SCORE_STATIC.
      - threshold_source is 'adaptive_Nd_p20' or 'static' — included in
        WAIT reasoning so the dashboard shows threshold age at every block.
    """
    import time as _t
    now = _t.time()
    with _regime_cache_lock:
        if (
            _regime_cache["score"] is not None
            and (now - _regime_cache["ts"]) < _REGIME_TTL_S
        ):
            score     = _regime_cache["score"]
            threshold = _regime_cache["threshold"]
            source    = _regime_cache["source"]
            return score >= threshold, score, threshold, source

    score     = 50
    threshold = REGIME_MIN_SCORE_STATIC
    source    = "static"

    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"{config.API_GATEWAY_URL}/market/indices",
                params={"force_refresh": "false"},
                timeout=8.0,
            )
            if r.status_code == 200:
                data  = r.json()
                # BUG FIX (item C.12): "or 50" treats a genuine 0 (worst possible market) as
                # neutral 50. Use explicit None-check so a real score of 0 passes through.
                _raw_score = data.get("market_score")
                score = int(_raw_score) if _raw_score is not None else 50
    except Exception as e:
        logger.debug("regime fetch failed (fail-open): %s", e)

    # Persist score for adaptive learning (non-blocking, best-effort).
    # Round 207 (4 Nov log: "oracle slow exec 3174 ms INSERT INTO market_regime_history" inside this cycle): the reading goes through the write-behind
    # queue (the old synchronous insert + commit + delete + commit stays when write-behind is off), and the 90-day history read that gives the threshold
    # is repeated only every REGIME_THRESHOLD_CACHE_S (default 600 s; 0 = every time, as before). The score is still fetched every 2 minutes.
    thr_ttl = _regime_threshold_ttl_s()
    with _regime_cache_lock:
        _cached_thr = (_regime_cache.get("threshold"), _regime_cache.get("source"), float(_regime_cache.get("thr_ts") or 0.0))
    _reuse_thr = thr_ttl > 0 and _cached_thr[0] is not None and (now - _cached_thr[2]) < thr_ttl
    _thr_ts = _cached_thr[2] if _reuse_thr else 0.0
    try:
        from adaptive_thresholds import record_market_score, adaptive_regime_threshold
        if not _write_behind.submit("regime_score", {"score": float(score)}):
            record_market_score(db, score)
        if _reuse_thr:
            threshold, source = _cached_thr[0], _cached_thr[1]
        else:
            threshold, source = adaptive_regime_threshold(db)
            _thr_ts = now
    except Exception as e:
        logger.debug("adaptive threshold fetch failed (using static): %s", e)

    with _regime_cache_lock:
        _regime_cache.update({"score": score, "threshold": threshold, "source": source, "ts": _t.time(), "thr_ts": _thr_ts})
    return score >= threshold, score, threshold, source


# ── Stop / target helpers ─────────────────────────────────────────────────────

def _resolve_cost_gate_knobs(db: Session, mode: str) -> tuple[float, float]:
    """2026-09-18 fix (follow-on item #5 from the cost-model audit): Gate 5.6's
    two knobs (min trade value, min edge-to-cost ratio) were env-var-only
    (config.MIN_TRADE_VALUE / MIN_EDGE_TO_COST_RATIO) while every other risk
    knob is admin-editable per-mode via TradeRiskConfig + POST /risk-config.
    Reads that row's min_trade_value/min_edge_to_cost_ratio (models.py) when
    an admin has set them; NULL (the row's default) falls back to the exact
    same config.py/env-var value as before — zero behavior change until an
    admin explicitly overrides one via the dashboard."""
    try:
        risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
    except Exception as e:
        logger.warning("entry: could not read the %s risk config (%s) - using built-in minimum trade value", mode, e)
        risk = None
    min_trade_value = (
        risk.min_trade_value if risk is not None and risk.min_trade_value is not None
        else config.MIN_TRADE_VALUE
    )
    min_edge_to_cost_ratio = (
        risk.min_edge_to_cost_ratio if risk is not None and risk.min_edge_to_cost_ratio is not None
        else config.MIN_EDGE_TO_COST_RATIO
    )
    return min_trade_value, min_edge_to_cost_ratio


def _rr_floor(base=None) -> float:
    """Round 206: the reward:risk floor in force now - the owner's value (`base`; default config.ENTRY_MIN_REWARD_RISK; the gate and the composite
    pass MIN_REWARD_RISK_RATIO, the same env variable) raised, never lowered, by regime_adaptive. Round 207: a `base` above the adapted value is the
    floor, so a caller that sets the module floor higher still gets that floor."""
    try:
        b = float(config.ENTRY_MIN_REWARD_RISK if base is None else base)
    except (TypeError, ValueError):
        b = 2.0
    try:
        import regime_adaptive
        return max(b, float(regime_adaptive.effective("ENTRY_MIN_REWARD_RISK", b)))
    except Exception:  # noqa: BLE001
        return b


def _atr_stop_target_pct(atr_pct: Optional[float]) -> tuple[float, float]:
    if atr_pct is None or atr_pct <= 0:
        return FLAT_STOP_PCT, FLAT_TARGET_PCT
    stop_pct   = max(MIN_STOP_PCT, min(atr_pct * ATR_STOP_MULTIPLIER, MAX_STOP_PCT))
    target_pct = stop_pct * (ATR_TARGET_MULTIPLIER / ATR_STOP_MULTIPLIER)
    return round(stop_pct, 2), round(target_pct, 2)


def _atr_stop_basis(atr_pct: Optional[float]) -> str:
    """group 396: \"atr\" when _atr_stop_target_pct used the ATR, \"flat\" when it fell back to the flat percentages. Never raises."""
    try:
        return "atr" if atr_pct is not None and atr_pct > 0 else "flat"
    except TypeError:
        return "flat"


def _range_adjusted_stop_target_core(
    stop_pct: float,
    target_pct: float,
    tick,                      # market_feed.Tick — may have day_high/day_low
    entry_price: float,
) -> tuple[float, float]:
    """2026-09-15 (session42): apply intraday range-position adjustment to
    stop/target BEFORE placing the order, so the position starts with the
    right levels rather than correcting them after entry via the exit engine.

    near_high (range_pos ≥ 0.80): less upside room → tighter target (0.75×),
        tighter stop (0.80×) to exit faster on reversal.
    near_low  (range_pos ≤ 0.20): discount entry → wider target (1.10×).
    neutral: unchanged.
    R:R floor (config.ENTRY_MIN_REWARD_RISK) re-enforced after adjustment.
    Returns (stop_pct, target_pct) — both adjusted and clamped."""
    dh = getattr(tick, "day_high", None)
    dl = getattr(tick, "day_low", None)
    if not dh or not dl or (dh - dl) <= 1e-6 or entry_price <= 0:
        return stop_pct, target_pct

    rpos = max(0.0, min(1.0, (entry_price - dl) / (dh - dl)))
    _rr = _rr_floor()

    if rpos >= 0.80:
        target_pct = max(MIN_STOP_PCT * _rr,
                         min(target_pct * 0.75, MAX_STOP_PCT * _rr))
        stop_pct   = max(MIN_STOP_PCT, min(stop_pct * 0.80, MAX_STOP_PCT))
        logger.debug(
            "entry range-adjust: near-high (pos=%.2f) → stop=%.2f%% target=%.2f%%",
            rpos, stop_pct, target_pct,
        )
    elif rpos <= 0.20:
        target_pct = max(MIN_STOP_PCT * _rr,
                         min(target_pct * 1.10, MAX_STOP_PCT * _rr))
        logger.debug(
            "entry range-adjust: near-low (pos=%.2f) → target=%.2f%%",
            rpos, target_pct,
        )

    # Re-enforce R:R floor after adjustment
    min_rr = _rr
    if stop_pct > 0 and (target_pct / stop_pct) < min_rr:
        target_pct = round(stop_pct * min_rr, 2)
        target_pct = min(target_pct, MAX_STOP_PCT * min_rr)

    return round(stop_pct, 2), round(target_pct, 2)


def _range_adjusted_stop_target(stop_pct: float, target_pct: float, tick: Any, entry_price: float) -> tuple[float, float]:
    """Round 206: the old range adjustment, then - only when regime_adaptive has RAISED the reward:risk floor above the owner's
    value - the target is moved out so the setup still carries that floor (the ATR setup is exactly 2:1 by design, so a raised
    floor with the target left alone would refuse every trade). Floor == owner's value -> returns the old result untouched."""
    stop_pct, target_pct = _range_adjusted_stop_target_core(stop_pct, target_pct, tick, entry_price)
    try:
        floor = _rr_floor()
        if floor > float(config.ENTRY_MIN_REWARD_RISK) + 1e-9 and stop_pct > 0 and (target_pct / stop_pct) < floor:
            target_pct = math.ceil(stop_pct * floor * 100.0) / 100.0
            target_pct = min(target_pct, MAX_STOP_PCT * floor)
    except Exception:  # noqa: BLE001
        pass
    return round(stop_pct, 2), round(target_pct, 2)


def _reward_risk_ratio(entry: float, stop: float, target: float) -> float:
    risk   = entry - stop
    reward = target - entry
    if risk <= 0:
        return 0.0
    return round(reward / risk, 2)


def _conviction_adjusted_risk_pct(base_risk_pct: float, conviction_score: Optional[float]) -> float:
    """Scale risk ±25% based on conviction. Score 100→+25%, 65→0%, 0→-25%."""
    if conviction_score is None:
        return base_risk_pct
    score = max(0.0, min(100.0, float(conviction_score)))
    if score >= CONVICTION_MIDPOINT:
        delta = (score - CONVICTION_MIDPOINT) / max(100.0 - CONVICTION_MIDPOINT, 1.0)
    else:
        delta = (score - CONVICTION_MIDPOINT) / max(CONVICTION_MIDPOINT, 1.0)
    adjust = max(-CONVICTION_MAX_SCALE, min(CONVICTION_MAX_SCALE, delta * CONVICTION_MAX_SCALE))
    return round(base_risk_pct * (1.0 + adjust), 4)


DRIFT_VWAP_ANCHOR = ((os.getenv("ENTRY_DRIFT_VWAP_ANCHOR") or "").strip() or "1") not in ("0", "false", "False")


def _entry_drift_ok(
    current_price: float,
    signal_price: Optional[float],
    atr_pct: Optional[float],
    vwap: Optional[float] = None,
) -> tuple[bool, str, float, float]:
    """Returns (ok, reason, drift_pct, max_drift_pct). drift_pct/max_drift_pct
    are exposed (2026-09-08 fix, part of the cycle-level quality filter — see
    _composite_quality_score below) so callers can score HOW close a
    candidate still is to its signal, not just whether it cleared the gate —
    a candidate that's drifted +0.05% is a meaningfully safer entry than one
    that's drifted +0.74% against a 0.75×ATR limit, even though both pass."""
    if signal_price is None or signal_price <= 0 or current_price <= 0:
        return True, "", 0.0, 0.0
    drift_pct     = (current_price - signal_price) / signal_price * 100
    one_atr_pct   = atr_pct if (atr_pct and atr_pct > 0) else 3.0
    max_drift_pct = one_atr_pct * MAX_ENTRY_DRIFT_ATR
    # 2026-10-19: a signal priced BEFORE a gap/breakout (JUSTDIAL signal 711 = previous close, trading 780) makes
    # every later cycle read "ran +9.6% - chasing" for the whole day. When the move is past the limit measured from
    # the signal, re-measure from the day's VWAP (where today's average buyer is) - a stock still within the same
    # ATR-based limit of VWAP is not being chased. Only a HIGHER anchor is used, VWAP must be sane (within 15% of the
    # price) and price must not be under it, so a genuinely extended stock is still refused.
    if DRIFT_VWAP_ANCHOR and drift_pct > max_drift_pct:
        try:
            _v = float(vwap) if vwap is not None else 0.0
        except (TypeError, ValueError):
            _v = 0.0
        if _v > signal_price and _v <= current_price and (current_price - _v) / _v <= 0.15:
            _vd = (current_price - _v) / _v * 100
            if _vd <= max_drift_pct:
                return True, "", _vd, max_drift_pct
    if drift_pct > max_drift_pct:
        return False, (
            f"Price ₹{current_price:.2f} ran +{drift_pct:.1f}% above signal "
            f"₹{signal_price:.2f} (limit {max_drift_pct:.1f}% = {MAX_ENTRY_DRIFT_ATR}×ATR). Chasing — skip."
        ), drift_pct, max_drift_pct
    if drift_pct < -max_drift_pct:
        return False, (
            f"Price ₹{current_price:.2f} fell {drift_pct:.1f}% below signal "
            f"₹{signal_price:.2f} (limit {max_drift_pct:.1f}%). Move may be done — re-evaluate next cycle."
        ), drift_pct, max_drift_pct
    return True, "", drift_pct, max_drift_pct


def _composite_quality_score(
    conviction_score: Optional[float], rr: float, drift_pct: float, max_drift_pct: float,
) -> float:
    """0-100 composite used ONLY to rank candidates that have already
    individually passed gates 1-5 and risk_engine, against each other,
    within the same cycle (2026-09-08 fix — see config.py's
    ENTRY_CYCLE_QUALITY_FILTER_ENABLED docstring for the full incident).
    Never used as a pass/fail gate on its own except against the
    ENTRY_MIN_COMPOSITE_SCORE floor.

    Three sub-scores, each 0-100:
      conviction_norm  — the pipeline's own conviction_score, taken as-is
                          (already 0-100 scale upstream).
      rr_norm           — reward:risk scaled linearly from the MIN_REWARD_
                          RISK_RATIO floor (0 credit — it only just cleared
                          gate 5) up to ENTRY_COMPOSITE_RR_CEILING (100
                          credit — an excellent setup), clamped both ends.
      drift_safety_norm — 100 at zero drift from signal, linearly down to 0
                          at the drift gate's own limit — rewards a candidate
                          that hasn't run away from its signal yet over one
                          that barely still qualifies.
    """
    conviction_norm = max(0.0, min(100.0, float(conviction_score) if conviction_score is not None else 50.0))

    _floor = _rr_floor(MIN_REWARD_RISK_RATIO)
    rr_span = max(config.ENTRY_COMPOSITE_RR_CEILING - _floor, 0.01)
    rr_norm = max(0.0, min(100.0, (rr - _floor) / rr_span * 100.0))

    if max_drift_pct > 0:
        drift_safety_norm = max(0.0, min(100.0, (1.0 - abs(drift_pct) / max_drift_pct) * 100.0))
    else:
        drift_safety_norm = 100.0  # no signal_price to drift from — treat as neutral/safe

    return round(
        conviction_norm * config.ENTRY_COMPOSITE_WEIGHT_CONVICTION
        + rr_norm * config.ENTRY_COMPOSITE_WEIGHT_RR
        + drift_safety_norm * config.ENTRY_COMPOSITE_WEIGHT_DRIFT,
        2,
    )


# A1b: symbols whose BUY errored AND could not be verified in Dhan's order book. (mode, symbol) -> IST date. In-memory on purpose:
# the entry cycle is one process, and the order itself is reconciled from the broker the next time it can be read.
_UNCERTAIN_BUYS: dict = {}


def _mark_uncertain_buy(mode: str, symbol: str) -> None:
    from tz_utils import ist_today_str
    _UNCERTAIN_BUYS[(mode, symbol)] = ist_today_str()


# E217: symbols whose BUY Dhan rejected today for being outside the exchange price band. The reject branch of evaluate_mode always said
# "skipping this candidate for the rest of today" but nothing enforced it: the next candidate row for the symbol was evaluated again, sent again
# and rejected again (each try also spends the shared Dhan order budget). Process memory, like _UNCERTAIN_BUYS; a restart forgets it (Dhan then
# simply rejects once more). {(mode, symbol): IST date}
_CIRCUIT_REJECTED: dict = {}


def _mark_circuit_rejected(mode: str, symbol: str) -> None:
    from tz_utils import ist_today_str
    _CIRCUIT_REJECTED[(mode, symbol)] = ist_today_str()


def _circuit_rejected_today(mode: str, symbol: str) -> bool:
    try:
        from tz_utils import ist_today_str
        return _CIRCUIT_REJECTED.get((mode, symbol)) == ist_today_str()
    except Exception:  # noqa: BLE001
        return False


def _commit_rejection(db: Session, order, detail: str) -> bool:
    """E357: record a failed BUY placement (order REJECTED + its REJECTED event row) and COMMIT it, before anything else touches the session.
    shared_symbol_lock.release() commits on success but ROLLS BACK on failure, and the REJECTED status used to still be uncommitted when it
    ran, so a failing release threw the rejection away: the order stayed PLACED with no event and nothing said it had been refused. One retry
    after a rollback (a dropped connection often recovers on the next try); a second failure is logged at ERROR and returns False. Never raises."""
    try:
        oid = order.id
    except Exception:  # noqa: BLE001
        oid = None
    for attempt in (1, 2):
        try:
            order.status = "REJECTED"
            db.add(models.TradeOrderEvent(order_id=oid if oid is not None else order.id, event_type="REJECTED", detail=detail))
            db.commit()
            return True
        except Exception as _c:  # noqa: BLE001
            logger.error("entry_engine: could not commit the REJECTED status of order %s (attempt %d of 2): %s", oid, attempt, _c)
            try:
                db.rollback()
            except Exception as _rb:  # noqa: BLE001
                logger.error("entry_engine: rollback after the failed REJECTED commit of order %s also failed: %s", oid, _rb)
    return False


def _uncertain_buy_active(mode: str, symbol: str) -> bool:
    try:
        from tz_utils import ist_today_str
        return _UNCERTAIN_BUYS.get((mode, symbol)) == ist_today_str()
    except Exception:  # noqa: BLE001
        return False


def _account_state(db: Session, mode: str, gate_armed: bool, reserved_cash: float = 0.0, open_pnl: float = 0.0) -> AccountState:
    if mode == "REAL":
        from execution.equity_sync import sync_real_equity
        sync_real_equity(db)
    account   = get_account(db, mode)
    risk      = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
    # BUG FIX (2026-09-07): open_positions() deliberately excludes
    # PENDING_EXIT (an exit sent to Dhan but not yet fill-confirmed) — that's
    # correct for the exit cycle's own re-evaluation loop, but this function
    # feeds risk_engine's no-pyramiding check and portfolio-risk cap, where
    # "does this symbol still have real held shares" is the right question.
    # Using open_positions() here meant a symbol mid-exit looked exposure-free
    # to the risk engine, so a fresh BUY candidate for that same symbol could
    # sail through the no-pyramiding guard while the prior exit was still in
    # flight at the broker. See portfolio/portfolio.py's held_exposure_positions().
    positions = held_exposure_positions(db, mode)
    # GROUP 193: age of position-stocks-service's published exposure (shown in the reject message).
    _peer_age = shared_exposure.get_other_service_exposure_age(db) if mode == "REAL" else None
    # GROUP 289: today's consecutive realized losses, for risk_engine's loss_streak_pause.
    _streak, _streak_at = today_loss_streak(db, mode)
    _entries_today = today_entry_count(db, mode)   # A12: overtrading cap
    return AccountState(
        equity=account.current_equity,
        risk_per_trade_pct=effective_risk_pct(risk),
        max_daily_loss_pct=risk.max_daily_loss_pct,
        max_concurrent_positions=effective_max_positions(risk),
        max_portfolio_risk_pct=risk.max_portfolio_risk_pct,
        stale_data_seconds=risk.stale_data_seconds,
        max_tick_volatility_mult=risk.max_tick_volatility_mult,
        allow_pyramiding=risk.allow_pyramiding,
        realized_pnl_today=account.realized_pnl_today,
        open_position_count=len(positions),
        open_position_symbols={p.symbol for p in positions} | working_buy_symbols(db, mode),   # group297
        open_positions_total_risk=sum(
            # BUG FIX (2026-09-01): was abs(avg_entry_price - current_stop) —
            # for a position whose stop has been moved to/above entry (see
            # exit_engine/exit.py's breakeven-stop and age-aware ATR-trail
            # logic, both of which explicitly ratchet current_stop upward
            # once a trade is in profit), avg_entry_price - current_stop is
            # negative: hitting that stop locks in a GAIN, not a loss. abs()
            # turned that guaranteed-profit distance into a positive "risk"
            # figure and added it to open_positions_total_risk, which feeds
            # directly into risk_engine's max_portfolio_risk cap just below
            # (§6: prospective_total = open_positions_total_risk + order_risk).
            # That overstated the portfolio's real downside exposure for
            # every position that had moved favorably, and could reject a
            # genuinely safe new entry because already-de-risked winners were
            # still being counted at their full original risk. Clamping to 0
            # means a position whose stop is at/above entry contributes
            # nothing to the portfolio risk cap, matching what
            # max_portfolio_risk is actually meant to measure: capital that
            # would be lost if every open stop got hit right now.
            max(0.0, p.avg_entry_price - (p.current_stop or p.avg_entry_price)) * p.qty_open
            for p in positions
        ),
        trading_globally_paused=not gate_armed,
        market_is_open=is_market_open_ist(),
        cash_available=max(0.0, account.cash_available - reserved_cash),
        # ADDED (session52, capital-split fix) — feeds risk_engine's new
        # capital_share_cap check. account.broker_cash_available is only
        # ever synced for REAL (see execution/equity_sync.py); for DEMO it
        # stays 0.0, which correctly no-ops that check (DEMO doesn't share
        # a real Dhan account with position-stocks-service, so there's
        # nothing to split). open_positions_market_value reuses the exact
        # same avg_entry_price*qty_open formula as portfolio.py's
        # _open_positions_market_value() — computed inline here since
        # `positions` (held_exposure_positions) is already fetched above,
        # avoiding a second DB round trip for the same data.
        broker_cash_available=account.broker_cash_available,
        open_positions_market_value=sum(p.avg_entry_price * p.qty_open for p in positions),
        # AUDIT FIX (2026-09-20): completes the capital_share_cap total —
        # see AccountState's field comment and execution/shared_exposure.py.
        # REAL-only, same gating reasoning as broker_cash_available just
        # above (DEMO shares no real Dhan account, so 0.0 correctly no-ops
        # the check for DEMO).
        other_service_open_positions_market_value=(
            shared_exposure.get_other_service_exposure(db) if mode == "REAL" else 0.0
        ),
        # GROUP 193: BUYs Dhan is still working (not yet booked as positions)
        # and the age of the peer figure (shown in the reject message).
        in_flight_buy_value=shared_exposure.get_in_flight_buy_value(db, mode),
        other_service_exposure_age_s=_peer_age,
        # E276 round 50: shared portfolio heat (gap allowance on carried holds + position-stocks-service's open risk); zeros when DEMO / off / peer stale.
        open_positions_gap_allowance=heat_state.own_heat(db, mode, positions)[1],
        other_service_open_risk=heat_state.peer_heat(db, mode)[0],
        other_service_capital_base=heat_state.peer_heat(db, mode)[1],
        open_positions_sector_risk=heat_state.own_sector_risk(db, mode, positions),
        other_service_sector_risk=heat_state.peer_sector_risk(db, mode),
        loss_streak=_streak,
        entries_today=_entries_today,
        open_unrealized_pnl=float(open_pnl or 0.0),      # E368
        # A11: combined loss of both engines today (REAL only; DEMO has no peer).
        account_wide_daily_loss_pct=(
            shared_daily_pnl.account_wide_loss_pct(db, account.realized_pnl_today, account.current_equity)
            if mode == "REAL" else 0.0
        ),
        loss_streak_last_close_at=_streak_at,
        # 2026-09-21 (session79): flat max-trade-value cap — DB override
        # first, config.py default second, same resolution order as every
        # other admin-editable cost-gate knob on this row.
        # group 481: REAL only, grows past the base cap only while the stored daily net P&L has earned it (entry_engine/size_ladder.py)
        max_trade_value=size_ladder.effective_cap(
            db, mode,
            risk.max_trade_value if risk.max_trade_value is not None else config.MAX_TRADE_VALUE,
        ),
    )


# -- group 214b (A7): capital is claimed best-conviction-first, not first-come ------------------------------
# The loop below reserves cash (`reserved_cash`) the moment a candidate is staged, and the next candidate is sized and
# cash-checked against what is left. Gate 6 only ranks candidates that were ALREADY approved, so with the old
# received_at order a weak early candidate could use up the cash / per-trade room and a stronger one queued a few
# seconds later was rejected for cash before Gate 6 ever saw it. Now the batch is walked highest conviction first
# (ties keep received_at order, the sort is stable). Only the ORDER changes: the 20-row fetch, every gate, the
# cash maths and Gate 6 are untouched. A duplicate-symbol pair now keeps the higher-conviction row.
# ENTRY_CAPITAL_ORDER_BY_CONVICTION=0 restores received_at order.
def _order_candidates_for_capital(candidates: list) -> list:
    raw = (os.getenv("ENTRY_CAPITAL_ORDER_BY_CONVICTION") or "").strip().lower()
    if raw in ("0", "false", "no", "off") or len(candidates) < 2:
        return candidates
    try:
        return sorted(candidates, key=lambda c: -(float(getattr(c, "conviction_score", None) or 0.0)))
    except Exception as e:  # never let ordering break a cycle
        logger.debug("capital ordering skipped (%s)", e)
        return candidates


def _fetch_candidates(db: Session, mode: str) -> list:
    """The unconsumed candidates one entry pass looks at. group332: with ENTRY_FETCH_BY_CONVICTION (default on) these are the 20
    HIGHEST-conviction rows plus the 5 oldest (so a manual / low-score row cannot starve), instead of only the 20 oldest - otherwise
    a strong candidate queued late never reached the ranking while 20 weaker ones sat ahead of it. Off (or
    ENTRY_CAPITAL_ORDER_BY_CONVICTION=0) = the old 20 oldest."""
    base = db.query(models.TradeCandidate).filter_by(mode=mode, consumed=False)
    _cap_raw = (os.getenv("ENTRY_CAPITAL_ORDER_BY_CONVICTION") or "").strip().lower()
    if not getattr(config, "ENTRY_FETCH_BY_CONVICTION", True) or _cap_raw in ("0", "false", "no", "off"):
        return base.order_by(models.TradeCandidate.received_at.asc()).limit(20).all()
    try:
        from sqlalchemy import func
        best = (base.order_by(func.coalesce(models.TradeCandidate.conviction_score, 0.0).desc(),
                              models.TradeCandidate.received_at.asc()).limit(20).all())
        oldest = base.order_by(models.TradeCandidate.received_at.asc()).limit(5).all()
        seen, out = set(), []
        for c in sorted(best + oldest, key=lambda c: (c.received_at is None, c.received_at)):
            if c.id not in seen:
                seen.add(c.id)
                out.append(c)
        return out
    except Exception as e:  # never let the fetch break a cycle
        logger.debug("fetch by conviction failed (%s) - falling back to oldest 20", e)
        return base.order_by(models.TradeCandidate.received_at.asc()).limit(20).all()


# ── Main evaluation cycle ─────────────────────────────────────────────────────

async def _rearm_requeue(db: Session, mode: str) -> int:
    """2026-10-19 pullback re-arm: look at the symbols refused for chasing (entry_engine/pullback_rearm.py) and, for each that has pulled back
    and is bouncing, queue a fresh copy of the refused candidate. The chase checks are waived for it for a short time; every other gate,
    the risk engine and sizing are the normal path. Never raises into the entry loop."""
    try:
        if not _rearm.enabled(mode):
            return 0
        syms = _rearm.armed_symbols(mode)
        if not syms:
            return 0
        hits = _rearm.scan(mode, await get_quotes(syms))
        if not hits:
            return 0
        held = _held_symbols_for_trigger(db, mode)
        queued = 0
        for h in hits:
            sym = h["symbol"]
            if sym in held:
                _rearm.consume(mode, sym)          # already in the position: nothing to re-queue
                continue
            if db.query(models.TradeCandidate).filter_by(mode=mode, symbol=sym, consumed=False).first() is not None:
                _rearm.consume(mode, sym)          # a candidate is already queued: it gets the waiver
                continue
            tmpl = db.get(models.TradeCandidate, h["template_candidate_id"]) if h.get("template_candidate_id") else None
            if tmpl is None:
                tmpl = (db.query(models.TradeCandidate).filter_by(mode=mode, symbol=sym)
                        .order_by(models.TradeCandidate.received_at.desc()).first())
            if tmpl is None:
                _rearm.consume(mode, sym)
                continue
            db.add(models.TradeCandidate(
                mode=mode, symbol=sym, source_tab=tmpl.source_tab, decision_label=tmpl.decision_label,
                conviction_score=tmpl.conviction_score, signal_price=tmpl.signal_price, raw_payload=tmpl.raw_payload,
                consumed=False, watchlist_entry_id=getattr(tmpl, "watchlist_entry_id", None),
                overnight_priority=bool(getattr(tmpl, "overnight_priority", False)),
                us_sector_bonus=float(getattr(tmpl, "us_sector_bonus", 0.0) or 0.0)))
            _rearm.consume(mode, sym)
            queued += 1
            logger.info("pullback-rearm[%s]: RE-QUEUED %s at %.2f - %s (chase checks waived for %.0fs)", mode, sym, h["ltp"], h["why"],
                        float(getattr(config, "REARM_WAIVER_S", 420.0)))
        if queued:
            db.commit()
        return queued
    except Exception as e:  # noqa: BLE001 - never stop the entry loop
        logger.warning("pullback-rearm[%s]: requeue failed (ignored): %s", mode, e)
        try:
            db.rollback()
        except Exception as e2:  # noqa: BLE001
            logger.debug("pullback-rearm[%s]: rollback after failed requeue also failed: %s", mode, e2)
        return 0


def _or_live_allow(decision, mode: str, symbol: str, hit: Optional[dict]) -> bool:
    """Round 612: True when a live OR rule lets this refused entry go on to the hard gates (logged and stamped in flow_json["or_live"]). Fails closed: False on any doubt."""
    try:
        if not hit or not _or_live.allow(hit, ist_now(), key=(mode, symbol)):
            return False
        decision.flow_json = _or_live.stamp(getattr(decision, "flow_json", None), hit)
        logger.info("OR_LIVE[%s/%s] rule %s let the entry through (%s); rescue %d of %d today (budget: %s)", mode, symbol, hit.get("rule"),
                    "; ".join(f"{k}={v}" for k, v in hit.items() if k != "refused"), _or_live.used_today(), int(getattr(config, "OR_LIVE_MAX_PER_DAY", 4)), _or_live.budget_source())
        return True
    except Exception:  # noqa: BLE001
        logger.debug("or_live allow failed for %s (no rescue)", symbol, exc_info=True)
        return False


def _or_shadow_record(decision, mode: str, symbol: str, hit: Optional[dict]) -> None:
    """Round 599: log one OR_SHADOW line and stamp flow_json["or_shadow"] for a rule that WOULD have let this refused entry in. Record only: the entry stays refused. Never raises."""
    try:
        if not hit or not _or_shadow.enabled(getattr(config, "OR_SHADOW_MODE", "log")):
            return
        decision.flow_json = _or_shadow.stamp(getattr(decision, "flow_json", None), hit)
        logger.info("OR_SHADOW[%s/%s] rule %s would %s (%s) - recorded only, the entry stays refused", mode, symbol, hit.get("rule"), hit.get("would"),
                    "; ".join(f"{k}={v}" for k, v in hit.items() if k not in ("rule", "would", "refused")))
    except Exception:  # noqa: BLE001 - evidence only, never changes an entry
        logger.debug("or_shadow record failed for %s", symbol, exc_info=True)


def _preopen_gap_or_waive(symbol: str, db, waived: list, pen: Optional[dict] = None) -> Optional[str]:
    """preopen.gap_reason, except that a gap-UP refusal explained by a fresh typed positive event (gap_event) is waived and noted in `waived` (S1 must confirm later). Never raises."""
    reason = preopen.gap_reason(symbol)
    try:
        if reason and gap_event.gap_kind(reason) in ("up", "down") and gap_event.enabled():
            from watchlist_engine.intraday_news import positive_event
            ev = positive_event(db, symbol)
            if gap_event.explains_gap(ev):
                if gap_event.gap_kind(reason) == "down":
                    return gap_event.against_reason(reason, ev)          # E273 round 21: good news, the market gaps down: skipped under its own name
                waived.append(reason)
                return None
    except Exception:  # noqa: BLE001
        pass
    if reason and pen is not None:        # E273 round 25: an unexplained gap shrinks the size; only a gap at twice its limit is still refused (soft_gates.preopen_gap)
        _why, _m = soft_gates.preopen_gap(symbol, reason)
        if _why is None and _m < 1.0:
            pen["preopen_gap"] = _m
        return _why
    return reason


def _or_live_settle(mode: str, res: Any) -> None:
    """Round 614: after a cycle, give back the live OR rescues of this mode whose entry did not become an order. `res` is evaluate_mode's result (None when the cycle raised: nothing is
    given back). A rescue stays spent when its symbol has an ENTER row, an uncertain / circuit-rejected BUY, or when anything is in doubt. Never raises."""
    try:
        keys = [k for k in _or_live.pending_keys() if isinstance(k, tuple) and len(k) == 2 and k[0] == mode]
        if not keys:
            return
        details = res.get("entry_details") if isinstance(res, dict) else None
        entered = {d.get("symbol") for d in details if isinstance(d, dict) and d.get("action") == "ENTER"} if isinstance(details, list) else None
        for k in keys:
            sym = k[1]
            if entered is None or sym in entered or _uncertain_buy_active(mode, sym):
                _or_live.keep(k)
            elif _or_live.give_back(k):
                logger.info("OR_LIVE[%s/%s] rescue given back (no order followed); %d of %d used today", mode, sym, _or_live.used_today(), int(getattr(config, "OR_LIVE_MAX_PER_DAY", 4)))
    except Exception:  # noqa: BLE001 - a budget note never changes a cycle
        logger.debug("or_live settle failed (rescues stay spent)", exc_info=True)


def _or_live_settled(fn):
    """Round 616: decorator for evaluate_mode. After the entry cycle it settles the live OR rescues (_or_live_settle): a rescue whose symbol got no ENTER is given back.
    The decorated function body is untouched on purpose: several tests pin the source of evaluate_mode, and functools.wraps keeps its name and source."""
    import functools

    @functools.wraps(fn)
    async def _wrapper(db, mode, gate_armed):
        for _k in [k for k in _or_live.pending_keys() if isinstance(k, tuple) and len(k) == 2 and k[0] == mode]:
            _or_live.keep(_k)      # left over from a cycle that never finished: stays spent
        res = None
        try:
            res = await fn(db, mode, gate_armed)
            return res
        finally:
            _or_live_settle(mode, res)
    return _wrapper


@_or_live_settled
async def evaluate_mode(db: Session, mode: str, gate_armed: bool) -> dict:
    await _rearm_requeue(db, mode)
    candidates = _fetch_candidates(db, mode)
    if not candidates:
        return {"evaluated": 0, "entered": 0, "waited": 0, "rejected": 0, "entry_details": []}
    candidates = _order_candidates_for_capital(candidates)
    _open_pnl_box: dict = {}                   # E368: this cycle's open unrealized P&L, filled on first use
    try:                                       # E272 round 8: tell position-stocks which symbols to record bars for (record only, never raises)
        from entry_engine import candidate_outcomes as _co_wanted
        _co_wanted.note_candidates(candidates)
    except Exception:  # noqa: BLE001
        pass

    # group 220 (review item 6): no automatic entries in the first minutes after the open. Returns BEFORE the loop
    # below, so no candidate is consumed or rejected: they stay queued and are evaluated normally once the guard lifts.
    # See entry_engine/opening_guard.py (off with OPENING_ENTRY_GUARD_ENABLED=false).
    _opening_reason = opening_guard.reason(mode)
    if _opening_reason:
        if opening_guard.should_log(mode):
            logger.info("entry_engine: %s %s (%d candidate(s) left queued)", mode, _opening_reason, len(candidates))
        return {"evaluated": 0, "entered": 0, "waited": len(candidates), "rejected": 0,
                "entry_details": [], "opening_guard": _opening_reason}

    # group 394: after OPENING_PAUSE_STOPOUTS losing stop-outs since the bell, no automatic entry is evaluated until the opening window ends.
    # Same shape as the guard above: returns BEFORE the loop, so candidates stay queued (not consumed, not rejected) and are looked at normally
    # once the pause lifts. See entry_engine/opening_protect.py (off with OPENING_PROTECT_ENABLED=false).
    _protect_reason = opening_protect.pause_reason(db, mode)
    if _protect_reason:
        if opening_guard.should_log(mode + ":protect"):
            logger.info("entry_engine: %s %s (%d candidate(s) left queued)", mode, _protect_reason, len(candidates))
        return {"evaluated": 0, "entered": 0, "waited": len(candidates), "rejected": 0,
                "entry_details": [], "opening_protect": _protect_reason}

    # Round 624 (E649): past the day's entry cut-off (ENTRY_LAST_TIME_IST, or the expiry / pre-holiday / Friday one) nothing can be bought, and gate 4d
    # would WAIT every candidate. Until now each cycle still priced, sized (`intraday width cap` lines) and ran gates 1-4c on all of them first (your
    # 18 Nov 14:27 log: 20 queued symbols, MEESHO ... AMBUJACEM, every 3 minutes). Same shape as the three guards around it: return BEFORE the loop,
    # candidates stay queued (not consumed, not rejected, no decision rows), one INFO line per mode per day. Gate 4d stays as the last word.
    if _wl_late_cutoff_hold(mode, who="entry_engine", note="%d candidate(s) left queued, none priced or sized" % len(candidates)):
        return {"evaluated": 0, "entered": 0, "waited": len(candidates), "rejected": 0,
                "entry_details": [], "late_cutoff": 1}

    # group 471: whole-day stop-out guard. After STOPOUT_DAY_PAUSE_N losing stop-outs today, no automatic entry is evaluated (candidates stay
    # queued); a symbol stopped out today is WAITed below (Gate 4d). Off with STOPOUT_GUARD_ENABLED=false. See entry_engine/stopout_guard.py.
    _so_syms: set = set()
    if stopout_guard.covers(mode):
        _so_n, _so_syms = stopout_guard.stopouts_today(db, mode)
        _so_reason = stopout_guard.pause_reason_from(_so_n)
        if _so_reason:
            if opening_guard.should_log(mode + ":stopout"):
                logger.info("entry_engine: %s %s (%d candidate(s) left queued)", mode, _so_reason, len(candidates))
            return {"evaluated": 0, "entered": 0, "waited": len(candidates), "rejected": 0,
                    "entry_details": [], "stopout_guard": _so_reason}

    # Fetch adaptive regime once per cycle (not per candidate)
    regime_ok    = True
    market_score = 50
    threshold    = REGIME_MIN_SCORE_STATIC
    threshold_src = "static"
    if mode == "REAL":
        regime_ok, market_score, threshold, threshold_src = await _get_market_regime(db)
        if not config.ENTRY_REGIME_GATE_ENABLED:
            # group 332: a weak market must not stop BUYs. Score is still fetched/recorded (dashboard + adaptive history).
            regime_ok = True
        if not regime_ok:
            # Get age annotation for the threshold
            try:
                from adaptive_thresholds import threshold_age_note
                age_note = threshold_age_note("ENTRY_REGIME_MIN_SCORE", effective=threshold)
            except Exception:
                age_note = ""
            # group257: the line used to end "BUYs blocked." even though ENTRY_REGIME_OVERRIDE_TOP_N lets the single
            # strongest candidate through at reduced size - a BUY right after it looked like a gate leak (2026-10-08 09:42).
            _ovr_n = int(getattr(config, "ENTRY_REGIME_OVERRIDE_TOP_N", 0) or 0)
            _ovr_note = (
                " (except the top %d conviction candidate(s), let through at %.0f%% risk)"
                % (_ovr_n, float(getattr(config, "ENTRY_REGIME_OVERRIDE_RISK_SCALE", 0.5)) * 100.0)
            ) if _ovr_n > 0 else ""
            logger.info(
                "entry_engine: REAL regime WEAK score=%d < gate=%d (%s) %s — BUYs blocked%s.",
                market_score, threshold, threshold_src, age_note, _ovr_note,
            )

    # group332: Market Board rows (position-stocks /board), cached + fail-open; feeds the per-candidate composite nudge below.
    # group337: DEMO now ranks with the same board nudge as REAL (it used to be REAL-only, so the two modes ordered the same candidates differently).
    _board_rows = await _board_client.get_rows()

    symbols = list({c.symbol for c in candidates})
    ticks   = await get_quotes(symbols)

    # Preview (last-close) prices ONLY for symbols with no live tick, so a WAIT
    # can still show Waiting-at / Stop / Target instead of blank '—' columns and
    # can name why the live quote is missing. These are non-tradeable: the ENTER
    # path below never runs on a preview (it requires a real live tick).
    missing_syms = [s for s in symbols if ticks.get(s) is None]
    preview_ticks: dict = {}
    if missing_syms:
        try:
            preview_ticks = await get_preview_quotes(missing_syms)
        except Exception as e:
            logger.debug("preview quote fetch failed (non-fatal): %s", e)
            preview_ticks = {}

    # ── Regime-gate override (2026-08-31) ───────────────────────────────────
    # When the market-wide gate is blocking everything, still let the
    # handful of strongest candidates this cycle through it — see the
    # config.py docstring on ENTRY_REGIME_OVERRIDE_TOP_N for why. Picking the
    # override set BEFORE the main loop (rather than "first N seen") means it
    # is actually the highest-conviction names, not just whichever happened
    # to be queued first.
    override_ids: set[int] = set()
    if mode == "REAL" and not regime_ok and config.ENTRY_REGIME_OVERRIDE_TOP_N > 0:
        override_eligible = [
            c for c in candidates
            if (c.decision_label or "").upper() in _ACTIONABLE_DECISIONS and ticks.get(c.symbol) is not None
        ]
        override_eligible.sort(key=lambda c: (c.conviction_score or 0), reverse=True)
        override_ids = {c.id for c in override_eligible[:config.ENTRY_REGIME_OVERRIDE_TOP_N]}

    entered = waited = rejected = 0
    entry_details: list[dict] = []
    reserved_cash = 0.0
    _cash_synced = False

    def _early_cash_reason(price) -> Optional[str]:
        """Round 209 (4 Nov log: MRF at about \u20b91.4 lakh and MARUTI at \u20b911.9k went through flow, 1-year history and structure fetches against about
        \u20b94.8k of spendable cash, then died on the risk engine's cash cap). The cash is the account row minus what earlier candidates of this cycle
        reserved - the figure _account_state hands the risk engine. A row that says a share is unaffordable may be stale, so for REAL it is confirmed
        ONCE per cycle with Dhan (equity_sync is not throttled); an unreadable figure fails open. Never raises."""
        nonlocal _cash_synced
        try:
            if not _early_cash_gate_enabled():
                return None
            cash = max(0.0, float(get_account(db, mode).cash_available) - reserved_cash)
            if _one_share_cash_reason(price, cash) is None:
                return None
            if mode == "REAL" and not _cash_synced:
                _cash_synced = True
                from execution.equity_sync import sync_real_equity
                sync_real_equity(db)
                cash = max(0.0, float(get_account(db, mode).cash_available) - reserved_cash)
            return _one_share_cash_reason(price, cash)
        except Exception:  # noqa: BLE001 - fail open: the risk engine still has the last word
            logger.debug("entry: early cash check skipped (fail-open)", exc_info=True)
            return None
    # 2026-09-08 fix: candidates that clear every individual gate + risk_engine
    # are staged here instead of being placed immediately — see config.py's
    # ENTRY_CYCLE_QUALITY_FILTER_ENABLED docstring. Ranked against each other
    # AFTER the loop below finishes, so the ranking sees this cycle's full
    # candidate batch, not just whichever happened to be evaluated first.
    approved_entries: list[dict] = []
    # BUG FIX (2026-09-10, session21 audit): guards against TWO unconsumed
    # TradeCandidate rows for the SAME symbol landing in the same cycle's
    # batch — e.g. a standard-track candidate still unconsumed from a
    # moment ago plus an admin's manual "queue from Scan Market" click for
    # the same symbol, or (pre-fix) evaluate_watchlist_entries' own dedup
    # only ever checked other watchlist-sourced rows (watchlist_entry_id
    # is not null), never a standard/manual candidate already unconsumed
    # for that symbol. Nothing before this point in the pipeline prevents
    # that: candidate_engine's cooldown dedup only stops a NEW row from
    # being inserted while one is already queued, it does not collapse
    # two rows that already exist; and risk_engine's no-pyramiding check
    # is computed once per candidate against the DB's existing positions,
    # which are still empty for both rows until an order actually fills —
    # so both candidates could independently clear every gate and risk
    # check, both get staged into approved_entries, and (for REAL) both
    # get placed as separate BUY orders at Dhan for the same symbol in
    # the same cycle. Tracked here and enforced right before staging
    # (below) so at most one candidate per symbol survives into
    # approved_entries/Gate 6 per cycle; whichever row is processed
    # first this cycle wins (received_at ascending, per the query above),
    # the other is WAIT'd and re-evaluated fresh next cycle like any
    # other WAIT.
    staged_symbols: set[str] = set()
    _gate_cache: dict = {}   # group 264: per-cycle memo (symbols closed today)

    _og_held = 0
    if opening_gate.is_active(mode):
        prev_day.prefetch(symbols)          # group 270: previous-day candles, background threads, never blocks
    for idx, cand in enumerate(candidates):
        try:
            pstat.set_symbol_progress(mode, cand.symbol, idx, len(candidates))
        except Exception:  # noqa: BLE001 - a dashboard progress note must never stop an entry cycle
            logger.debug("entry: progress note failed for %s (ignored)", cand.symbol, exc_info=True)

        # group 268: opening-quality gate (09:15 until OPENING_GATE_SETTLE_IST). A held-back candidate stays queued
        # (consumed stays False, nothing logged as a decision) and is checked again next cycle. Fails closed while active.
        _og_tick = ticks.get(cand.symbol)
        _og_stop = None
        try:
            if _og_tick is not None and _og_tick.atr and _og_tick.price:
                _og_stop = _atr_stop_target_pct(_clamp_for_atr(_og_tick.atr / _og_tick.price * 100.0))[0]
        except Exception:
            _og_stop = None
        _og_reason = opening_gate.reject_reason(mode, _og_tick, stop_pct=_og_stop)
        _gap_waived: list = []                      # E273 round 20: gap-up refusals waived for a positive typed event; S1 must confirm below (gap_event.unconfirmed_reason)
        _gap_ev = None
        _gap_against = None                         # E273 round 21: a gap DOWN against a positive event is skipped (GAP_AGAINST_EVENT), not held and retried
        if _og_reason and gap_event.gap_kind(_og_reason) in ("up", "down") and gap_event.enabled():
            try:
                from watchlist_engine.intraday_news import positive_event as _pos_ev
                _gap_ev = _pos_ev(db, cand.symbol)
                if gap_event.explains_gap(_gap_ev):
                    if gap_event.gap_kind(_og_reason) == "up":
                        _gap_waived.append(_og_reason)
                        _og_reason = opening_gate.reject_reason(mode, _og_tick, stop_pct=_og_stop, waive_gap_up=True)      # the other opening checks still apply
                    else:
                        _gap_against = gap_event.against_reason(_og_reason, _gap_ev)
                        _og_reason = None
            except Exception:  # noqa: BLE001
                logger.debug("entry_engine: gap-event check failed for %s (gap refusal stands)", cand.symbol, exc_info=True)
        if not _og_reason and not _gap_against and gap_event.enabled():     # E273 round 27: a SIZED-DOWN gap down against a positive event is still skipped (round 21 rule)
            try:
                _soft_down = opening_gate.soft_down_reason(mode, _og_tick)
                if _soft_down:
                    from watchlist_engine.intraday_news import positive_event as _pos_ev2
                    _gap_ev2 = _pos_ev2(db, cand.symbol)
                    if gap_event.explains_gap(_gap_ev2):
                        _gap_against = gap_event.against_reason(_soft_down, _gap_ev2)
            except Exception:  # noqa: BLE001
                logger.debug("entry_engine: gap-down event check failed for %s (size penalty stands)", cand.symbol, exc_info=True)
        if _og_reason:
            _og_held += 1
            waited += 1
            if _og_held == 1 and opening_guard.should_log(mode + ":gate"):
                logger.info("entry_engine: %s %s %s (candidate left queued)", mode, cand.symbol, _og_reason)
            continue
        # (group370: the group 269 opening-gate shadow branch was removed; the gate above is always live.)
        _og_pen = opening_gate.penalty(mode, _og_tick)          # E273 round 17: near-day-high / weak previous close shrink the size instead of refusing (1.0 = none)

        cand.consumed = True
        tick     = ticks.get(cand.symbol)
        decision = models.TradeDecision(
            mode=mode, candidate_id=cand.id, symbol=cand.symbol, decision_type="ENTRY",
        )

        def _wait(reason: str) -> None:
            nonlocal waited
            decision.action    = "WAIT"
            decision.reasoning = reason
            decision._wb_divertable = True      # A3: a plain WAIT row is evidence only; write_behind.divert_pending_waits moves it off this cycle's commit
            waited += 1

        if _gap_against:                                           # E273 round 21: from the opening gate above (the pre-open gap down is named in Gate 4d)
            _wait(_gap_against)
            decision.gate_tag = "gap_against_event"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _gap_against, "risk_verdict": None, "gate_tag": "gap_against_event"})
            continue

        # ── Gate 1: actionable decision label ─────────────────────────────────
        _label_upper = (cand.decision_label or "").upper()
        if _label_upper not in _ACTIONABLE_DECISIONS:
            _wait(f"Source decision '{cand.decision_label}' is not actionable for entry.")
            decision.gate_tag = "not_actionable"            # round 690 (E712): was untagged
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # ── Gate 1b: base VOLUME_SHOCK tier auto-entry off by default ───────────
        # (2026-09-18 fix — see VOLUME_SHOCK_BASE_TIER_AUTO_ENTRY_ENABLED's
        # docstring above.) HIGH_CONVICTION/UPPER_CIRCUIT are unaffected —
        # only the plain base tier is held back.
        if _label_upper == "VOLUME_SHOCK" and not VOLUME_SHOCK_BASE_TIER_AUTO_ENTRY_ENABLED:
            _wait(
                "Base VOLUME_SHOCK tier auto-entry is off (48.1% backtested win rate, "
                "+0.66% mean — too thin an edge after transaction costs). Set "
                "VOLUME_SHOCK_BASE_TIER_AUTO_ENTRY_ENABLED=true to re-enable."
            )
            decision.gate_tag = "vs_base_off"            # round 690 (E712): was untagged
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # ── Gate 1c (E217): Dhan already rejected this symbol today as outside its price band ─────────────────
        if _circuit_rejected_today(mode, cand.symbol):
            _wait(f"{cand.symbol}: Dhan rejected a BUY today as outside the exchange price band - not tried again until tomorrow.")
            decision.gate_tag = "circuit_rejected_today"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": decision.reasoning,
                                   "risk_verdict": None, "gate_tag": "circuit_rejected_today"})
            continue

        # ── Gate 2: price available ───────────────────────────────────────────
        if tick is None:
            # No live tick. Try a preview (last-close) price so the dashboard
            # shows Waiting-at / Stop / Target instead of blank columns, and so
            # the WAIT explains itself (which market-data host we tried). This
            # is informational ONLY — with no live tick we never reach ENTER, so
            # no order is ever priced off this preview.
            pv = preview_ticks.get(cand.symbol)
            if pv is not None:
                _pstop_pct, _ptgt_pct = _atr_stop_target_pct(
                    _clamp_for_atr(pv.atr / pv.price * 100.0) if pv.atr else None
                )
                _p_entry = round_to_tick(pv.price * (1 + config.ENTRY_ZONE_UPPER_PCT / 100.0 / 2))
                # 2026-09-01 fix: stop/target anchored to _p_entry (the actual
                # price this preview implies you'd pay), not the raw pv.price —
                # see the matching fix + comment on the live-tick path below
                # for why anchoring to pre-premium price systematically breaks R:R.
                _p_stop  = round(_p_entry * (1 - _pstop_pct / 100.0), 2)
                _p_tgt   = round(_p_entry * (1 + _ptgt_pct / 100.0), 2)
                _wait(
                    f"No live quote (showing preview from last close ₹{pv.price:.2f}). "
                    f"Waiting for a fresh tick from market-data before entry — "
                    f"if this persists the market-data service ({MARKET_DATA_URL}) "
                    "may be cold-starting, rate-limited, or MARKET_DATA_URL is misconfigured."
                )
                decision.gate_tag = "no_quote"            # round 689 (E711): was untagged, so the daily gate read could not price it
                decision.proposed_price  = _p_entry
                decision.proposed_stop   = _p_stop
                decision.proposed_target = _p_tgt
            else:
                _wait(
                    "No current price available — market_feed returned nothing "
                    f"(tried live_quotes + {MARKET_DATA_URL}/quote and last-close). "
                    "The market-data service may be asleep (Render cold start), "
                    "rate-limited, or MARKET_DATA_URL may be unset/misconfigured."
                )
                decision.gate_tag = "no_quote"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning,
                                   "risk_verdict": None})
            continue

        # ── Gate 2b (group 290): the price an order is built on must be fresh ─────────────────────────────────
        # Entry, stop and target are all computed from tick.price below and a LIMIT order is sent at it. A price older
        # than ENTRY_MAX_QUOTE_AGE_S (default 10 s, 0 = off) is re-read ONCE through the priority lane; if the newest
        # reading is still too old the candidate is held (or WAITs) and judged again later.
        _age_reason = _entry_quote_age_reason(tick)
        if _age_reason is not None:
            _fresh = await _refetch_fresh_tick(cand.symbol)
            if _fresh is not None:
                tick = _fresh                      # the newest reading, so a WAIT names its real age
                ticks[cand.symbol] = _fresh
                _age_reason = _entry_quote_age_reason(_fresh)
        if _age_reason is not None:
            if _hold_candidate_for_fresh_price(cand):
                # An old price is a data problem, not a verdict on the candidate: like the opening gate, leave it
                # queued (consumed back to False, no decision row) and judge it again next cycle.
                cand.consumed = False
                waited += 1
                if opening_guard.should_log(f"{mode}:stale_quote:{cand.symbol}"):
                    logger.info("entry_engine: %s %s held back, %s (candidate left queued)", mode, cand.symbol, _age_reason)
                continue
            _wait(f"Price too old to enter on: {_age_reason}.")
            decision.gate_tag = "stale_price"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # §6 — clamp ATR: exclude corporate-action day jumps > 30%
        raw_atr_pct = (tick.atr / tick.price * 100.0) if tick.atr else None
        atr_pct = _clamp_for_atr(raw_atr_pct) if raw_atr_pct is not None else None

        # ── Compute prices (moved ahead of gates 3/4 — a tick is all this
        # needs, so every WAIT from here on can carry a preview entry/stop/
        # target instead of leaving the dashboard's "Waiting at" / "Stop
        # loss" columns blank. This is informational only: it does not
        # affect qty, risk sizing, or order placement, which still happen
        # only after gates 3-5 pass below.) ───────────────────────────────
        stop_pct, target_pct = _atr_stop_target_pct(atr_pct)
        decision.stop_basis = _atr_stop_basis(atr_pct)                  # group 396: stop source tag (evidence only)
        order_flow.record(decision, tick)                               # group 427: order-flow numbers, record only (never raises)
        orb_shadow.record(decision, tick)                               # group 470: opening range and breakout verdict onto flow_json (E273 round 15: live input, orders nothing itself; never raises)
        # 2026-09-01 fix: entry_price is the actual LIMIT price sent to Dhan —
        # must be a valid NSE tick (₹0.05 multiple) or the broker rejects the
        # order outright. See execution/dhan_client.py's TICK_SIZE comment —
        # this was previously a plain 2dp round, which is off-tick ~80% of
        # the time and was silently killing risk-approved BUYs at the
        # "Dhan placement failed" step below with no distinct signal that
        # tick size was the cause. stop_price/target_price stay plain
        # rounding — they're internal trigger levels compared against a
        # continuous LTP, never sent to the broker as an order price.
        entry_price  = round_to_tick(tick.price * (1 + config.ENTRY_ZONE_UPPER_PCT / 100.0 / 2))
        # 2026-09-15 (session42): apply range-position adjustment at entry time
        # so the position starts with correctly calibrated levels. The exit
        # engine also adjusts breakeven/trail in real-time, but setting the
        # right initial stop/target here means the order placed with Dhan
        # already has the correct legs from the start.
        # Must come AFTER entry_price is computed (range adjustment uses it).
        stop_pct, target_pct = _range_adjusted_stop_target(
            stop_pct, target_pct, tick, entry_price
        )
        # E286 round 214: an old-rule shortlist entry (BUY NOW / PREPARE TO BUY) that is sold today does not get a multi-day 4-6 % stop / 10-12 % target; width is capped to
        # INTRADAY_WIDTH_ATR_FRAC x the daily ATR % (R:R ratio kept). INTRADAY_WIDTH_MODE live | log | off. A label that may be carried overnight keeps its width. Never raises.
        try:
            if (config.INTRADAY_WIDTH_MODE != "off" and mode == "REAL" and atr_pct is not None
                    and (cand.decision_label or "").strip().upper() in config.INTRADAY_WIDTH_LABELS
                    and not entry_product.may_hold_overnight(db, mode, cand.decision_label)):
                from entry_engine import intraday_width as _iw
                _iw_s, _iw_t, _iw_note = _iw.cap_for_intraday(stop_pct, target_pct, atr_pct, config.INTRADAY_WIDTH_ATR_FRAC, config.INTRADAY_WIDTH_FLOOR_PCT)
                if _iw_note:
                    logger.info("entry_engine: %s %s %s%s", mode, cand.symbol, _iw_note, " (log only)" if config.INTRADAY_WIDTH_MODE == "log" else "")
                    if config.INTRADAY_WIDTH_MODE == "live":
                        stop_pct, target_pct = _iw_s, _iw_t
                        decision.stop_basis = "atr_intraday_cap"
        except Exception:  # noqa: BLE001 - width is advisory; the old width stands
            logger.debug("entry_engine: intraday width cap failed for %s (ignored)", cand.symbol, exc_info=True)
        # 2026-09-01 fix (R:R-floor false-reject bug): stop_price/target_price
        # used to be computed off tick.price (raw current LTP) while
        # entry_price is tick.price PLUS the ENTRY_ZONE_UPPER_PCT/2 premium
        # (added by the tick-size fix so the limit order lands on a valid
        # ₹0.05 grid point). Reward/risk was then measured between entry_price
        # and those tick.price-anchored levels — mixing two different base
        # prices — which silently added the premium to risk and subtracted it
        # from reward on every single candidate, every time, regardless of
        # symbol. For the ATR-based case (stop=1.5x, target=3x ATR — a clean,
        # by-design 2.0:1) and the flat fallback (3.2%/6.5% — 2.03:1), that
        # fixed erosion (2 x ENTRY_ZONE_UPPER_PCT/2 = 0.5% of price, split
        # between the two legs) was enough to push literally every setup
        # below MIN_REWARD_RISK_RATIO=2.0 — e.g. FLAT case computed to exactly
        # 1.81:1 every time, matching the dashboard's identical R:R across
        # unrelated symbols (ENGINERS, GRAPHITE, REDINGTON, VTL all showing
        # 1.81:1) that admin flagged as "why isn't it picking any stock."
        # Anchoring stop_price/target_price to entry_price instead — the
        # price this trade would actually be filled at — makes reward/risk
        # exactly target_pct/stop_pct again (2.0:1 ATR case, 2.03:1 flat
        # case), independent of the entry premium, and is also the more
        # correct number: your real risk/reward is relative to what you'd
        # actually pay, not to a stale pre-premium tick.
        stop_price   = round(entry_price * (1 - stop_pct   / 100.0), 2)
        target_price = round(entry_price * (1 + target_pct / 100.0), 2)
        per_share_risk = entry_price - stop_price

        def _wait_with_preview(reason: str) -> None:
            _wait(reason)
            decision.proposed_price  = entry_price
            decision.proposed_stop   = stop_price
            decision.proposed_target = target_price

        # ── Gate 3: adaptive market regime (REAL only) ─────────────────────────
        is_regime_override = mode == "REAL" and not regime_ok and cand.id in override_ids
        if mode == "REAL" and not regime_ok and not is_regime_override:
            try:
                from adaptive_thresholds import threshold_age_note
                age_note = threshold_age_note("ENTRY_REGIME_MIN_SCORE", effective=threshold)
            except Exception:
                age_note = ""
            _wait_with_preview(
                f"Market regime score {market_score} < adaptive gate {threshold} "
                f"({threshold_src}) {age_note}. "
                "Nifty regime is weak — deferring new BUY entries until recovery."
            )
            decision.gate_tag = "regime"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # ── Gate 4: entry drift ───────────────────────────────────────────────
        drift_ok, drift_reason, drift_pct, max_drift_pct = _entry_drift_ok(tick.price, cand.signal_price, atr_pct, getattr(tick, "vwap", None))
        if not drift_ok and drift_pct > 0 and _rearm.has_waiver(mode, cand.symbol):
            # 2026-10-19 pullback re-arm: this symbol was refused for chasing, pulled back and is bouncing - the chase check is waived once.
            logger.info("pullback-rearm[%s]: %s drift chase check waived (re-armed after a pullback)", mode, cand.symbol)
            drift_ok = True
            drift_pct = 0.0     # the pullback was confirmed: score it as "not extended" so the 50-point composite floor does not silently re-block it
        _drift_pen = None       # E273 round 28: an up-chase between the drift limit and DRIFT_HARD_MULT x it is sized down, not refused (soft_gates.drift)
        if not drift_ok and drift_pct > 0 and _rearm.is_chase_reason(drift_reason):
            _dr_why, _dr_m = soft_gates.drift(drift_reason, drift_pct, max_drift_pct)
            if not _dr_why and _dr_m < 1.0:
                drift_ok, _drift_pen = True, _dr_m
                logger.info("entry_engine: %s %s drift +%.1f%% over the %.1f%% limit sized down instead of refused (x%.2f)", mode, cand.symbol, drift_pct, max_drift_pct, _dr_m)
        if not drift_ok:
            if drift_pct > 0 and _rearm.is_chase_reason(drift_reason):
                _rearm.arm(mode, cand.symbol, drift_reason, float(tick.price), _tick_day_change_pct(tick) or 0.0,
                           getattr(tick, "day_high", None), candidate_id=cand.id)
            _wait_with_preview(drift_reason)
            decision.gate_tag = "entry_drift"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": drift_reason, "risk_verdict": None})
            continue

        if per_share_risk <= 0:
            _wait_with_preview("Computed stop is not below entry — invalid risk setup.")
            decision.gate_tag = "bad_stop"            # round 690 (E712): was untagged
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # ── Gate 4a (E264): can Dhan trade it at all? ──────────────────────────────────────────────────────────────────
        # 30 Oct 2026: HFCL passed every gate, was ENTER-approved, then Dhan refused the order ("No Dhan NSE_EQ security_id found": listed
        # on NSE only in series BE). REAL only; fails open when the Dhan list is not loaded. Off with ENTRY_TRADABLE_GATE_ENABLED=false.
        if mode == "REAL" and config.ENTRY_TRADABLE_GATE_ENABLED:
            _tradable_reason = dhan_client.untradable_reason(db, cand.symbol)
            if _tradable_reason:
                _wait_with_preview(_tradable_reason)
                decision.gate_tag = "not_tradable"
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _tradable_reason,
                                       "risk_verdict": None, "gate_tag": "not_tradable"})
                continue

        # ── Gate 4b (group 329): exchange circuit band ────────────────────────────────────────────────────────────
        # No BUY at / next to the upper circuit (cannot fill, no room) or close to the lower circuit (a stop or square-off may
        # not execute). Unknown limits never block. See entry_engine/circuit_gate.py (off with CIRCUIT_GATE_ENABLED=false).
        _circuit_reason = circuit_gate.reject_reason_tick(tick)
        if _circuit_reason:
            _wait_with_preview(_circuit_reason)
            decision.gate_tag = "circuit_band"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _circuit_reason,
                                   "risk_verdict": None, "gate_tag": "circuit_band"})
            continue

        # ── Gate 4c (group 329): spread / book re-check on the fresh tick ──────────────────────────────────────────
        # The queue-time check can be minutes old. Unknown depth never blocks (same helper, same limits, as the queue-time check).
        if config.ENTRY_DEPTH_RECHECK:
            _depth_reason = _watchlist_depth_reason(tick)
            if _depth_reason:
                _depth_reason = f"DEPTH_AT_ENTRY: {_depth_reason}"
                _wait_with_preview(_depth_reason)
                decision.gate_tag = "depth_at_entry"
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _depth_reason,
                                       "risk_verdict": None, "gate_tag": "depth_at_entry"})
                continue

        # -- Gate 4c-2 (round 209): can even ONE share be paid for? Before the first fetch-based gate (4d: VIX; then order flow, structure, forecasts). --
        # Recorded exactly as the risk engine's own cash rejection would be later (WAIT, verdict REJECTED, a TradeRiskEvent "cash_available_cap"),
        # so the dashboard and the no-trade diagnosis read the same; only the wasted fetches are gone. ENTRY_EARLY_CASH_GATE=0 turns it off.
        _cash_reason = _early_cash_reason(tick.price)
        if _cash_reason:
            _wait_with_preview(_cash_reason)
            decision.gate_tag = "cash_below_one_share"
            decision.risk_verdict = RiskVerdict.REJECTED.value
            decision.risk_verdict_reason = _cash_reason
            db.add(models.TradeRiskEvent(mode=mode, symbol=cand.symbol, check_name="cash_available_cap",
                                         verdict=RiskVerdict.REJECTED.value, detail=_cash_reason))
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _cash_reason,
                                   "risk_verdict": RiskVerdict.REJECTED.value, "gate_tag": "cash_below_one_share"})
            continue

        # -- Gate 4d (group 330; liquidity floor group 333): India VIX, VWAP, pre-open gap, volume / turnover -------------------------------------------------------
        # VIX: no new BUY while fear is high (and a smaller position while it is elevated, applied at sizing below). VWAP: no long under
        # the day's volume-weighted average. Pre-open gap: no chasing a big gap-up / catching a big gap-down recorded at 09:08.
        # Every one fails open on missing data. See entry_engine/vix_gate.py, vwap_gate.py, preopen.py.
        _vix_snap = await asyncio.to_thread(vix_gate.snapshot)
        _g4d_reason, _g4d_tag = None, None
        _soft_pen = {"drift_chase": _drift_pen} if _drift_pen else {}          # E273 round 24 (+ round 28 drift chase): VWAP-below / spike chase / gain room size multipliers (soft_gates.py); a refusal only past a hard ceiling

        def _soft(name, fn):
            _why, _m = fn()
            if not _why and _m < 1.0:
                _soft_pen[name] = _m
            return _why
        for _fn, _tag in ((lambda: vix_gate.entry_block_reason(_vix_snap), "vix_high"),
                          (lambda: _soft("vwap", lambda: soft_gates.vwap(tick)), "vwap_below"),
                          (lambda: _soft("spike_chase", lambda: soft_gates.spike(tick)), "spike_chase"),     # E252 / round 24: no market buy at the top of a day spike (penalty below the ceiling)
                          (lambda: _soft("gain_room", lambda: soft_gates.gain_room(tick, target_pct)), "gain_room"),   # E252 / round 24: the day's normal range is not already used up
                          (lambda: _preopen_gap_or_waive(cand.symbol, db, _gap_waived, _soft_pen), "preopen_gap"),
                          (lambda: stopout_guard.symbol_reason(cand.symbol, _so_syms), "stopout_symbol"),   # group471: no same-day re-buy after a stop-out
                          (lambda: calendar_gate.late_entry_block_reason(), "late_day"),           # group470: one cut-off every day (ENTRY_LAST_TIME_IST)
                          (lambda: calendar_gate.entry_block_reason(), "calendar"),                # group336: expiry / pre-holiday / Friday cut-off
                          (lambda: _soft("rvol", lambda: soft_gates.liquidity(tick)), "liquidity")):      # group333: volume / turnover floor; E273 round 29: the relative-volume test is a size penalty
            _g4d_reason = _fn()
            if _g4d_reason:
                _g4d_tag = _tag
                break
        if _g4d_reason:
            _wait_with_preview(_g4d_reason)
            decision.gate_tag = _g4d_tag
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _g4d_reason,
                                   "risk_verdict": None, "gate_tag": _g4d_tag})
            continue

        # ── Gate 4d-2 (E268): intraday order-flow tape ───────────────────────
        # Six-point order-flow checklist from market-data's tape (value area, HVN wall, aggressor, absorption / exhaustion, delta, big prints).
        # Refuses only on a RELIABLE tape with FLOW_GATE_MIN_AGAINST adverse checks; no tape / unreliable / slow = no opinion. FLOW_GATE_MODE live|log|off.
        _or_ref: dict = {}                    # round 709 (E731): refusals of the OR group (order_flow, structure, time_machine), judged together after the last of them
        _or_arm = None                        # a structure chase re-arm, applied only if the group ends up blocking
        _flow_reason = await flow_gate.check(decision, cand.symbol, "LONG")
        if _flow_reason and gate_or.defers("order_flow"):
            _or_ref["order_flow"] = _flow_reason
            _flow_reason = None
        if _flow_reason:
            _wait_with_preview(_flow_reason)
            decision.gate_tag = "order_flow"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _flow_reason,
                                   "risk_verdict": None, "gate_tag": "order_flow"})
            continue

        # ── Gate 4e (group 351): daily market-structure ("good stock, bad entry?") ───────────────────────────────────────
        # Chase above the nearest demand/imbalance zone, stretched price, no room to resistance, poor structure R:R, bearish structure.
        # ALWAYS LIVE (group370): a rejection is a WAIT (gate_tag "structure"); the verdict is stored on decision.structure_json.
        # No / stale / insufficient structure data is "no opinion" (never blocks) unless STRUCTURE_REQUIRE_DATA. Never raises.
        # An optional structural stop (STRUCTURE_STOP_MODE=on) replaces the ATR stop only when sane. See entry_engine/structure_gate.py.
        _sg_mode = structure_gate.mode_for(mode, db)      # B15: db lets the gate downgrade enforce -> log until enough outcomes exist
        if _sg_mode != "off":
            try:
                _sg_sum, _sg_src = await structure_gate.get_summary(cand.symbol, getattr(cand, "raw_payload", None))
                _sg_ver = structure_gate.evaluate(_sg_sum, tick.price)
                _sg_lv = structure_gate.structural_levels(_sg_sum, entry_price, stop_price, target_price)
                _sg_block = None
                _sg_tag = structure_gate.TAG
                if _sg_ver["would_reject"]:
                    _sg_block = _sg_ver["reason"]
                elif _sg_ver["opinion"] == "no_opinion" and config.STRUCTURE_REQUIRE_DATA:
                    _sg_block = f"STRUCTURE_NODATA: no usable daily structure ({_sg_ver.get('no_data')})"
                    _sg_tag = structure_gate.TAG_NODATA
                _sg_enforced = bool(_sg_block) and _sg_mode == "enforce"
                _sg_reasons = list(_sg_ver.get("reasons") or [])
                _sg_chase_only = bool(_sg_ver.get("would_reject")) and bool(_sg_reasons) and all(_rearm.is_chase_reason(r, structure=True) for r in _sg_reasons)
                if _sg_enforced and _sg_chase_only and _rearm.has_waiver(mode, cand.symbol):
                    logger.info("pullback-rearm[%s]: %s structure chase/stretch check waived (re-armed after a pullback)", mode, cand.symbol)
                    _sg_enforced = False
                if _sg_enforced and _sg_ver.get("would_reject"):
                    # E273 round 26: chase / stretch / room / R:R are size penalties, refused only past a ceiling or together with a hard reason (soft_gates.structure)
                    _sg_why, _sg_pens = soft_gates.structure(_sg_ver)
                    if _sg_why is None and _sg_pens:
                        _sg_enforced = False
                        _soft_pen.update(_sg_pens)
                        logger.info("entry_engine: %s %s structure verdict sized down instead of refused (%s)", mode, cand.symbol, ", ".join(f"{k} x{v:.2f}" for k, v in _sg_pens.items()))
                decision.structure_json = structure_gate.snapshot(_sg_sum, _sg_ver, _sg_mode, _sg_enforced, _sg_lv, _sg_src)
                structure_gate.record(cand.symbol, mode, _sg_ver, _sg_mode, _sg_enforced, tick.price, _sg_src)   # group 355: counters + recent ring
                try:                                                                                              # group356: what did the stock do next?
                    from entry_engine import structure_observation as _so
                    _so.record(db, cand.symbol, mode, tick.price, _sg_ver, _sg_sum, _sg_mode, _sg_enforced)
                except Exception:  # noqa: BLE001 - evidence only, never changes an entry
                    logger.warning("structure_observation.record failed for %s[%s] (evidence only, entry unaffected)",
                                   cand.symbol, mode, exc_info=True)
                _sg_deferred = False
                if _sg_enforced and gate_or.defers("structure"):          # round 709 (E731): judged with order_flow and time_machine below
                    _or_ref["structure"] = _sg_block
                    if _sg_chase_only:
                        _or_arm = (_sg_block, float(tick.price), _tick_day_change_pct(tick) or 0.0, getattr(tick, "day_high", None))
                    _sg_enforced, _sg_deferred = False, True
                if _sg_enforced:
                    if _sg_chase_only:
                        _rearm.arm(mode, cand.symbol, _sg_block, float(tick.price), _tick_day_change_pct(tick) or 0.0,
                                   getattr(tick, "day_high", None), candidate_id=cand.id)
                    _wait_with_preview(_sg_block)
                    decision.gate_tag = _sg_tag
                    db.add(decision)
                    entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _sg_block,
                                           "risk_verdict": None, "gate_tag": _sg_tag})
                    continue
                if _sg_lv.get("use") and _sg_lv.get("stop") and not _sg_deferred:      # a structure verdict that refused keeps the ATR stop
                    stop_price = round(float(_sg_lv["stop"]), 2)
                    per_share_risk = entry_price - stop_price
                    decision.stop_basis = "structure"                   # group 396
            except Exception as _sg_err:  # noqa: BLE001 - a gate bug must never stop an entry
                logger.warning("entry_engine: structure gate failed for %s (allowing): %s", cand.symbol, _sg_err)

        # ── Gate 4f (group 425): Kronos forecast ("does a sampled 5-bar forecast leave any edge after costs?") ────────────────────────
        # OFF by default (config.KRONOS_GATE_MODE). log = ask the worker and record the verdict, never block; enforce = a rejection is a WAIT
        # (gate_tag "kronos") and Gate 5.6 below uses min(fixed target, forecast EV) as its edge. A worker that is down / slow / unsure is
        # "no opinion" and never blocks. Never raises. See entry_engine/kronos_gate.py.
        _kg_mode = kronos_gate.mode_for(mode)
        _kg_verdict = None
        if _kg_mode != "off":
            try:
                _kg_stop_pct = (entry_price - stop_price) / entry_price * 100.0
                _kg_tgt_pct = (target_price - entry_price) / entry_price * 100.0
                _kg_fc = await kronos_gate.fetch_forecast(cand.symbol, tick.price, _kg_stop_pct, _kg_tgt_pct)
                _kg_verdict = kronos_gate.evaluate(_kg_fc, kronos_gate.cost_pct_for(entry_price))
                _kg_enforced = bool(_kg_verdict["would_reject"]) and _kg_mode == "enforce"
                kronos_gate.record(cand.symbol, mode, _kg_verdict, _kg_mode, _kg_enforced, tick.price)
                if _kg_enforced:
                    _wait_with_preview(_kg_verdict["reason"])
                    decision.gate_tag = kronos_gate.TAG
                    db.add(decision)
                    entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _kg_verdict["reason"],
                                           "risk_verdict": None, "gate_tag": kronos_gate.TAG})
                    continue
            except Exception as _kg_err:  # noqa: BLE001 - a gate bug must never stop an entry
                _kg_verdict = None
                logger.warning("entry_engine: kronos gate failed for %s (allowing): %s", cand.symbol, _kg_err)

        # ── Gate 4g (group 434): TimesFM parameters ("what would the nightly range / volatility / volume forecast say?") ──────────────────
        # LOG ONLY, OFF by default (config.TIMESFM_GATE_MODE). Reads the timesfm-forecast-service CACHE (no model call here), records a hypothetical
        # verdict and one TIMESFM_GATE log line, and NEVER blocks or changes a stop / target / size: there is no enforce mode until the probe and the
        # replay pass. A service that is down / slow / stale is "no opinion". Never raises. See entry_engine/timesfm_gate.py.
        _tg_mode = timesfm_gate.mode_for(mode)
        if _tg_mode != "off":
            try:
                _tg_stop_pct = (entry_price - stop_price) / entry_price * 100.0
                _tg_tgt_pct = (target_price - entry_price) / entry_price * 100.0
                _tg_ft = await timesfm_gate.fetch_features(cand.symbol, _tg_stop_pct, _tg_tgt_pct)
                timesfm_gate.record(cand.symbol, mode, timesfm_gate.evaluate(_tg_ft), _tg_mode, tick.price, _tg_stop_pct, _tg_tgt_pct)
            except Exception as _tg_err:  # noqa: BLE001 - a record-only gate must never stop an entry
                logger.warning("entry_engine: timesfm gate failed for %s (ignored): %s", cand.symbol, _tg_err)

        # ── Gate 4h (E115): Time Machine ("at this time of day, do this trade's own stop % / target % have the odds after charges?") ───────────
        # Replays the stock's recent 5-minute sessions and made-up sessions. AGAINST (both negative after charges and slippage) = WAIT (gate_tag
        # "time_machine"). It can only say NO: no data / slow data (inline budget TM_GATE_INLINE_BUDGET_S) = no opinion, the entry goes on. TM_GATE_MODE live |
        # log | off; log records the verdict without blocking. The verdict is stamped on decision.flow_json["tm"] and feeds the shortlist ranking below. Never raises.
        _tm_ev = None
        if tm_gate.mode() != "off":
            try:
                _tm_stop_pct = (entry_price - stop_price) / entry_price * 100.0
                _tm_tgt_pct = (target_price - entry_price) / entry_price * 100.0
                _tm_reason, _tm_ev = await asyncio.to_thread(tm_gate.evaluate, cand.symbol, _tm_stop_pct, _tm_tgt_pct, tick.price)
                decision.flow_json = tm_gate.stamp(getattr(decision, "flow_json", None), _tm_ev)
                if _tm_reason and gate_or.defers("time_machine"):
                    _or_ref["time_machine"] = _tm_reason
                    _tm_reason = None
                if _tm_reason:
                    _wait_with_preview(_tm_reason)
                    decision.gate_tag = tm_gate.TAG
                    db.add(decision)
                    entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _tm_reason, "risk_verdict": None, "gate_tag": tm_gate.TAG})
                    continue
            except Exception as _tm_err:  # noqa: BLE001 - a gate bug must never stop an entry
                _tm_ev = None
                logger.warning("entry_engine: time machine gate failed for %s (allowing): %s", cand.symbol, _tm_err)

        # ── Gate 4i (round 709, E731): OR group result for order_flow / structure / time_machine ───────────────────────────────────────────
        # Blocked only when too few of the three passed (ENTRY_GATE_OR_MIN_PASS); an out-voted refusal shrinks the size (soft penalty "or_gate").
        if _or_ref:
            _or_blocked, _or_hit, _or_pen, _or_reason = gate_or.evaluate(_or_ref)
            if _or_blocked:
                if _or_arm is not None:
                    _rearm.arm(mode, cand.symbol, _or_arm[0], _or_arm[1], _or_arm[2], _or_arm[3], candidate_id=cand.id)
                _or_tag = {"structure": structure_gate.TAG, "time_machine": tm_gate.TAG}.get(_or_hit[0], _or_hit[0])
                _wait_with_preview(_or_reason)
                decision.gate_tag = _or_tag
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _or_reason, "risk_verdict": None, "gate_tag": _or_tag})
                continue
            if _or_pen and _or_pen < 1.0:
                _soft_pen["or_gate"] = _or_pen
                logger.info("entry_engine: %s %s ENTRY_GATE_OR: passed although %s refused (x%.2f size) - %s", mode, cand.symbol, "+".join(_or_hit), _or_pen,
                            " | ".join(f"{g}: {str(_or_ref[g])[:90]}" for g in _or_hit))

        # ── Gate 5: reward:risk floor ─────────────────────────────────────────
        rr = _reward_risk_ratio(entry_price, stop_price, target_price)
        _rr_gate = _rr_floor(MIN_REWARD_RISK_RATIO)
        _rr_gate_txt = f"{_rr_gate:.1f}" if abs(_rr_gate * 10 - round(_rr_gate * 10)) < 1e-9 else f"{_rr_gate:.2f}"   # "2.0" as before until the floor is raised to e.g. 2.25
        if rr < _rr_gate:
            _wait_with_preview(
                f"R:R {rr:.2f}:1 below floor {_rr_gate_txt}:1 — "
                "setup does not offer enough reward for the risk. Skip."
            )
            decision.gate_tag = "rr_floor"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # ── Regime rules (E273 round 7): LIVE soft penalty. A candidate that passes the live floors but misses the stricter weak-market floors is sized
        # down (the multiplier is applied to adj_risk_pct below); one that misses by a lot is refused. Neutral / strong markets never change a size. A failure
        # here never stops an entry (no penalty). See entry_engine/regime_rules.py.
        _regime_mode = regime_rules.mode_for(mode)
        _regime_pen_mult, _regime_skip, _regime_reason = 1.0, False, ""
        if _regime_mode == "live":
            try:
                _rv = regime_rules.evaluate(market_score, threshold, cand.conviction_score, rr)
                _rp = regime_rules.penalty(_rv)
                _rv["penalty_mult"], _rv["skipped"] = _rp["mult"], _rp["skip"]
                regime_rules.record(cand.symbol, mode, _rv, tick.price)
                _regime_pen_mult, _regime_skip, _regime_reason = _rp["mult"], _rp["skip"], _rp["reason"]
            except Exception as _rr_err:  # noqa: BLE001 - a penalty bug must never stop an entry
                _regime_pen_mult, _regime_skip = 1.0, False
                logger.debug("entry_engine: regime rules failed for %s (no penalty): %s", cand.symbol, _rr_err)
        if _regime_skip:
            _wait_with_preview(f"Regime rules: {_regime_reason}. The weak-market floors are missed by too much to trade this one. Skip.")
            decision.gate_tag = "regime_rules"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # ── Conviction-adjusted sizing ─────────────────────────────────────────
        if _open_pnl_box.get("v") is None:               # E368: once per cycle, fresh quotes only, fail-open 0
            from portfolio import open_pnl as _open_pnl_mod
            _open_pnl_box["v"] = await _open_pnl_mod.open_unrealized_pnl(db, mode, quotes_fn=get_quotes)
        account_state  = _account_state(db, mode, gate_armed, reserved_cash, open_pnl=_open_pnl_box["v"])
        adj_risk_pct   = _conviction_adjusted_risk_pct(
            account_state.risk_per_trade_pct, cand.conviction_score
        )
        if is_regime_override:
            # Extra caution on top of the normal conviction scaling — this
            # trade is going in against a still-weak market read, so it gets
            # a smaller slice of equity than the same candidate would on a
            # healthy regime day.
            adj_risk_pct *= config.ENTRY_REGIME_OVERRIDE_RISK_SCALE
        _risk_base_pct = adj_risk_pct          # E285 round 132: the size penalties below stack on this; size_floor.py keeps the stack from taking the size under SIZE_STACK_FLOOR of it
        # group330: elevated / spiking India VIX -> smaller position (config.VIX_CAUTION_SIZE_MULT). 1.0 when VIX is unknown or calm.
        _vix_mult = vix_gate.size_mult(_vix_snap)
        if _vix_mult < 1.0:
            adj_risk_pct *= _vix_mult
        # group336: expiry / pre-holiday / Friday session -> smaller position (config.CALENDAR_*_SIZE_MULT). 1.0 on an ordinary day.
        _cal_mult = calendar_gate.size_mult()
        if _cal_mult < 1.0:
            adj_risk_pct *= _cal_mult
        # E273 round 7: weak-market soft penalty (regime_rules.penalty); 1.0 in every other case
        if _regime_pen_mult < 1.0:
            adj_risk_pct *= _regime_pen_mult
            logger.info("entry_engine: %s %s sized x%.2f by the regime rules (%s)", mode, cand.symbol, _regime_pen_mult, _regime_reason)
        # E273 round 17 / 27: opening-gate soft tests (day-high position, weak previous close, price under the previous close) as a size penalty
        if _og_pen["mult"] < 1.0:
            adj_risk_pct *= _og_pen["mult"]
            logger.info("entry_engine: %s %s sized x%.2f by the opening gate (%s)", mode, cand.symbol, _og_pen["mult"], "; ".join(_og_pen["reasons"]))
        # E273 round 24: VWAP-below / spike chase / gain room as a size penalty (soft_gates.py), floor SOFT_GATE_FLOOR
        try:                                    # E285 round 102: a weak overseas lead at 08:30 sizes the morning's longs down (entry_engine/open_cues.py); never a refusal
            _oc_m, _oc_why = open_cues.multiplier()
            if _oc_m < 1.0:
                _soft_pen["open_cues"] = _oc_m
                logger.info("entry_engine: %s %s %s", mode, cand.symbol, _oc_why)
        except Exception:  # noqa: BLE001 - fail open (entry unaffected), but never silent: group 322 pins the count of bare `pass` handlers on this path
            logger.debug("entry_engine: open_cues multiplier failed for %s (entry unaffected)", cand.symbol, exc_info=True)
        _soft_mult = soft_gates.combine(_soft_pen.values()) if _soft_pen else 1.0
        if _soft_mult < 1.0:
            adj_risk_pct *= _soft_mult
            logger.info("entry_engine: %s %s sized x%.2f by soft gates (%s)", mode, cand.symbol, _soft_mult, ", ".join(f"{k} x{v:.2f}" for k, v in _soft_pen.items()))
        # E273 round 19 / E276 round 68: the setup walk (entry_engine/setup_live.py). S1_CATALYST_UP: a fresh typed positive event + price over the pre-open price + a closed bar above
        # the opening-range high + two confirmations. S2_RS_BREAKOUT (from 09:30) and S3_EXHAUSTION long (from 09:45) need no event: they read the Market Board rank, the daily structure,
        # the closed 1-minute bars and the book / tape (entry_engine/setup_inputs.py). A match is stamped with its id and sets the size multiplier (0.25 in the 09:20 slot, 0.5 later);
        # no match keeps the legacy stamp and full size. A candidate with no event only costs a cached bar read (non-blocking), and only from 09:30. Never raises, never blocks an entry.
        _setup_res, _setup_mult = None, None
        _stamp_event = None                       # E285 round 115: the fresh typed positive event this entry saw (record only: the stamp carries it)
        _or_ctx = None                            # round 599: facts for the shadow OR rule B (set only when the setup walk ran)
        _ns_all_ran = False                       # E276 round 70: True only when the walk ran with S1, S2 and S3 all able to fire (NO_SETUP refusal below)
        _s1_on = bool(config.SETUP_S1_ENABLED)
        if config.SETUP_ENGINE_ENABLED and (_s1_on or config.SETUP_S2_ENABLED or config.SETUP_S3_ENABLED):
            try:
                from watchlist_engine.intraday_news import positive_event
                from entry_engine import orb_bars, order_flow as _of
                _now_ist = ist_now()
                _mnt = _now_ist.hour * 60 + _now_ist.minute
                _s2_on = bool(config.SETUP_S2_ENABLED) and _mnt >= 9 * 60 + 30
                _s3_on = bool(config.SETUP_S3_ENABLED) and _mnt >= 9 * 60 + 45
                _pev = positive_event(db, cand.symbol) if _s1_on else None
                _stamp_event = _pev
                if tick is not None and (_pev is not None or _s2_on or _s3_on):
                    if _pev is not None:
                        _bars = await asyncio.to_thread(lambda s=cand.symbol: orb_bars.fetch_now(s) or orb_bars.get_bars(s, priority=True))
                    else:
                        _bars = orb_bars.get_bars(cand.symbol, priority=True)    # cached, never blocks; round 610: a free slot or the queue serves it, the next cycle has it
                    _orb = orb_bars.range_trigger(_bars)
                    _flow = _of.parse(getattr(decision, "flow_json", None))
                    _gap_now = preopen.gap_for(cand.symbol)
                    _inputs = None
                    if _bars:
                        _pd = prev_day.peek(cand.symbol)
                        _board = await _board_client.get_payload()
                        _ssum, _sreason = None, None
                        if _s2_on:
                            _ssum, _ = await structure_gate.get_summary(cand.symbol, getattr(cand, "raw_payload", None))
                            _sreason = structure_gate.no_data_reason(_ssum, tick.price)
                        try:
                            from risk_engine import sector_map as _sector_map
                            _sector = _sector_map.sector_of(cand.symbol)
                        except Exception:  # noqa: BLE001
                            _sector = None
                        _inputs = _setup_inputs.gather_long(
                            symbol=cand.symbol, price=tick.price, now_ts=_now_ist.timestamp(), bars=_bars, board_payload=_board, structure_summary=_ssum, structure_reason=_sreason,
                            prev_close=getattr(tick, "prev_close", None), atr_pct=getattr(_pd, "atr_pct", None) if _pd is not None else None, gap_pct=_gap_now,
                            day_open=getattr(tick, "open_price", None), vwap=_orb.get("vwap") if isinstance(_orb, dict) and _orb.get("vwap") else getattr(tick, "vwap", None),
                            orb=_orb, tape=_flow.get("tape"), imbalance_5=_flow.get("imbalance_5"),
                            avg_turnover=getattr(_pd, "avg_turnover", None) if _pd is not None else None, sector=_sector,
                            liquid_min_cr=getattr(config, "SETUP_S3_LIQUID_MIN_TURNOVER_CR", 100.0), want_s2=_s2_on, want_s3=_s3_on)
                    _gp = gap_rank.pctile(cand.symbol, _gap_now)                 # E285 round 103: the gap's rank among the stock's own gaps (above the 95th percentile halves the size)
                    if _gp is not None:
                        _inputs = dict(_inputs) if isinstance(_inputs, dict) else {}
                        _inputs["gap_pctile"] = _gp
                    _setup_res = setup_live.classify_long(
                        price=tick.price, prev_close=getattr(tick, "prev_close", None), gap_pct=_gap_now, event=_pev,
                        bars_facts=_orb, imbalance_5=_flow.get("imbalance_5"), inputs=_inputs,
                        allowed=setup_live.allowed_set(s1=_s1_on, s2=_s2_on, s3=_s3_on),
                        now=_now_ist, penalties={k: v for k, v in (("opening_gate", 1.0 - _og_pen["mult"]), ("regime", 1.0 - _regime_pen_mult),
                                                                    (gap_event.LARGE_KEY, (gap_event.large_gap_penalty(_gap_now) or 0.0) if _gap_waived else 0.0),
                                                                    *((k, 1.0 - v) for k, v in _soft_pen.items())) if v > 0})
                    try:                                                                                         # round 599: facts for shadow rule B (record only)
                        _vw_or = _orb.get("vwap") if isinstance(_orb, dict) else None
                        _or_ctx = {"event": _pev, "above_vwap": (bool(float(tick.price) > float(_vw_or)) if _vw_or else None),
                                   "sector_third": (_inputs or {}).get("sector_third") if isinstance(_inputs, dict) else None,
                                   "priced_in": (_inputs or {}).get("event_priced_in") if isinstance(_inputs, dict) else None,
                                   "imbalance": _flow.get("imbalance_5") if isinstance(_flow, dict) else None}
                    except Exception:  # noqa: BLE001
                        _or_ctx = None
                    _ns_all_ran = bool(_s1_on and _s2_on and _s3_on)
                    if _setup_res.get("id"):
                        _setup_mult = float(_setup_res.get("size_mult") or 1.0)
                        adj_risk_pct *= _setup_mult
                        logger.info("entry_engine: %s %s matched %s (%s), sized x%.2f", mode, cand.symbol, _setup_res["id"], "; ".join(_setup_res.get("confirmations") or []), _setup_mult)
                        if mode == "REAL":                                                       # E285 round 95: a setup that earned a ladder stage risks more per trade (only ever raises; stage 0 = 1.0)
                            try:
                                from entry_engine import risk_stage as _rs_r
                                _rm = _rs_r.risk_mult_for(db, _setup_res["id"])
                                if _rm > 1.0:
                                    adj_risk_pct *= _rm
                                    logger.info("entry_engine: %s %s risk x%.2f for its ladder stage", mode, cand.symbol, _rm)
                            except Exception:  # noqa: BLE001 - the ladder only loosens; a failure keeps the base risk
                                logger.debug("entry: ladder risk multiple failed (base risk)", exc_info=True)
            except Exception as _walk_exc:  # noqa: BLE001 - the setup walk must not crash the cycle; round 600: but a failed walk no longer lets a plain entry through
                # Round 600: this used to log at DEBUG and leave _setup_res None, which window_no_setup_refusal reads as "no walk result" and lets the entry go on, so a broken
                # walk silently turned every candidate into a plain shortlist entry. Now the failure is counted, logged at WARNING (once per symbol per 300 s) and marked
                # why="walk_error": inside the OPENING_NO_SETUP window that WAITs (looked at again next cycle); a pullback re-arm entry is still exempt there.
                _setup_res, _setup_mult = {"id": None, "skip": "NO_SETUP", "why": "walk_error"}, None
                _walk_error_note(cand.symbol, _walk_exc)
        # E273 round 20: a gap-up refusal that was waived for a positive event stands unless S1 matched (closed bar above the opening-range high, price over the pre-open price).
        _gu_reject = gap_event.unconfirmed_reason(_gap_waived, (_setup_res or {}).get("id"))
        if _gu_reject:
            _wait_with_preview(_gu_reject)
            decision.gate_tag = "gap_unconfirmed"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _gu_reject, "risk_verdict": None, "gate_tag": "gap_unconfirmed"})
            continue
        # E276 round 70: "no setup, no trade" (NO_SETUP_MODE live; ships off). A WAIT, not a rejection: the candidate is looked at again next cycle. See setup_live.no_setup_refusal.
        _ns_reject = setup_live.no_setup_refusal(_setup_res, mode=getattr(config, "NO_SETUP_MODE", "off"), exempt=bool(_rearm.has_waiver(mode, cand.symbol)), all_ran=_ns_all_ran)
        if _ns_reject:
            _wait_with_preview(_ns_reject)
            decision.gate_tag = "no_setup"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _ns_reject, "risk_verdict": None, "gate_tag": "no_setup"})
            continue
        # round 591: no entry before OPENING_NO_SETUP_SINCE_IST (09:20); from then to OPENING_NO_SETUP_UNTIL_IST (15:30) a long with no matched setup waits (16 Nov: 7 failed-entry exits, all no-setup). A WAIT, looked at again next cycle. Fails open.
        _wns_reject = setup_live.window_no_setup_refusal(
            _setup_res, now=ist_now(), exempt=bool(_rearm.has_waiver(mode, cand.symbol)), enabled=bool(getattr(config, "OPENING_NO_SETUP_REFUSE", True)),
            until=str(getattr(config, "OPENING_NO_SETUP_UNTIL_IST", "09:45")), since=str(getattr(config, "OPENING_NO_SETUP_SINCE_IST", "09:20")))
        if _wns_reject and isinstance(_or_ctx, dict) and not (isinstance(_setup_res, dict) and _setup_res.get("why") == "walk_error"):   # a failed setup walk is never rescued
            _or_shadow_record(decision, mode, cand.symbol, _or_shadow.rule_b(            # round 599: shadow rule B (record only)
                _wns_reject, _or_ctx.get("event"), _or_ctx.get("above_vwap"), _or_ctx.get("sector_third"), _or_ctx.get("priced_in"),
                float(getattr(config, "OR_SHADOW_MIN_EVENT_STRENGTH", 0.5))))
            if _or_live_allow(decision, mode, cand.symbol, _or_live.rule_b(               # round 612: LIVE rule B - VWAP + 2 of event / sector top / order flow; hard gates still follow
                    _wns_reject, _or_ctx.get("event"), _or_ctx.get("above_vwap"), _or_ctx.get("sector_third"), _or_ctx.get("imbalance"), _or_ctx.get("priced_in"))):
                _wns_reject = None
        if _wns_reject:
            _wait_with_preview(_wns_reject)
            decision.gate_tag = "no_setup_window"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _wns_reject, "risk_verdict": None, "gate_tag": "no_setup_window"})
            continue
        adj_risk_pct, _floor_lifted = size_floor.floored_risk_pct(_risk_base_pct, adj_risk_pct)
        _stack_reject = size_floor.stacked_refusal(_soft_pen, _floor_lifted)      # E285 round 152 (plan item 7): stacked soft penalties skip, they are not lifted
        if _stack_reject:
            _or_shadow_record(decision, mode, cand.symbol, _or_shadow.rule_a(_stack_reject, _setup_res))      # round 599: shadow rule A (record only)
            if _or_live_allow(decision, mode, cand.symbol, _or_live.rule_a(_stack_reject, _setup_res)):        # round 612: LIVE rule A - a matched setup; goes in at the floor-lifted size
                _stack_reject = ""
        if _stack_reject:
            _wait_with_preview(_stack_reject)
            decision.gate_tag = "soft_stack"
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _stack_reject, "risk_verdict": None, "gate_tag": "soft_stack"})
            continue
        if _floor_lifted:
            logger.info("entry_engine: %s %s size penalties stacked below x%.2f of the base risk; lifted to the floor (%.2f%% of equity)",
                        mode, cand.symbol, size_floor.floor(), adj_risk_pct)
        max_trade_risk = account_state.equity * (adj_risk_pct / 100.0)
        proposed_qty   = max(0, int(max_trade_risk // per_share_risk))
        # group470: size on the risk a stop-out REALLY costs (stop distance + the usual fill beyond the stop). Floor of 1 share, so a trade
        # that fits the plain cap is never turned into a WAIT by this.
        _ovs_pct = size_floor.overshoot_pct()      # E285 round 152 (plan item 9): same-day book uses the measured, smaller allowance
        if _ovs_pct > 0 and proposed_qty > 0:
            _ovs_qty = max(1, int(max_trade_risk // (per_share_risk + entry_price * _ovs_pct / 100.0)))
            if _ovs_qty < proposed_qty:
                logger.info("entry_engine: %s %s sized down %d -> %d shares (stop-overshoot allowance %.2f%%)",
                            mode, cand.symbol, proposed_qty, _ovs_qty, _ovs_pct)
                proposed_qty = _ovs_qty

        if proposed_qty <= 0:
            _wait_with_preview(
                f"Even 1 share exceeds conviction-adjusted risk cap "
                f"({adj_risk_pct:.2f}% of equity = ₹{max_trade_risk:.2f})."
            )
            decision.gate_tag = "risk_cap"            # round 689 (E711): was untagged, so the daily gate read could not price it
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": None})
            continue

        # group 394: half size (OPENING_SIZE_MULT) inside the opening window; unchanged outside it. Applied to the quantity, after the risk cap
        # check above, so a 1-share trade that fits the full cap is not turned into a WAIT (same rule as position-stocks group 392).
        _open_mult = size_floor.open_window_mult(_risk_base_pct, adj_risk_pct, opening_protect.size_mult(mode))      # E285 round 132: eased when the stack is already at the floor
        if _open_mult < 1.0 and proposed_qty > 1:
            _oq = opening_protect.scaled_qty(proposed_qty, _open_mult)
            if _oq < proposed_qty:
                logger.info("entry_engine: %s %s sized down %d -> %d shares (opening window x%.2f)",
                            mode, cand.symbol, proposed_qty, _oq, _open_mult)
                proposed_qty = _oq

        # E273 round 18: the rule that took this entry, stamped into flow_json["setup"] (entry_engine/setup_stamp.py). Real Trade has no setup walk yet, so this is the
        # legacy shortlist stamp: trigger = the shortlist label, confirmations = what was true, penalties = every size factor below 1. Record only; never blocks.
        try:
            _stp_pen = {k: v for k, v in (("vix", _vix_mult), ("calendar", _cal_mult), ("regime", _regime_pen_mult), ("opening_gate", _og_pen["mult"]), ("opening_window", _open_mult), *_soft_pen.items()) if v < 1.0}
            _stp_mult = 1.0
            for _v in _stp_pen.values():
                _stp_mult *= _v
            if isinstance(_setup_res, dict) and _setup_res.get("id") and isinstance(_setup_res.get("stamp"), dict):      # E273 round 19: a matched setup is the stamped reason
                _mst = dict(_setup_res["stamp"])
                _mev = setup_stamp.event_part(_stamp_event)                                          # E285 round 115: and the typed event it was taken on
                if _mev and "event" not in _mst:
                    _mst["event"] = _mev
                decision.flow_json = setup_stamp.attach(getattr(decision, "flow_json", None), _mst)
            decision.flow_json = setup_stamp.attach(getattr(decision, "flow_json", None), setup_stamp.build(
                trigger=str(cand.decision_label or "shortlist"), confirmations=setup_stamp.confirmations_from(getattr(decision, "flow_json", None), tick),
                penalties=_stp_pen, size_mult=_stp_mult, now=ist_now(), side="LONG", event=_stamp_event))
        except Exception:  # noqa: BLE001 - a stamp bug must never stop an entry
            logger.debug("entry_engine: setup stamp failed for %s (entry unaffected)", cand.symbol, exc_info=True)

        # ── Risk engine ───────────────────────────────────────────────────────
        # §5 — pass avg_traded_value for liquidity floor check in risk_engine
        # Try to get from tick, then from candidate raw payload, fail-open to None
        avg_traded_value = None
        try:
            vol = getattr(tick, 'volume', None) or 0
            if vol and tick.price:
                avg_traded_value = float(vol) * float(tick.price)
        except Exception as _atv_err:
            logger.debug("entry_engine: traded value unavailable for %s (fail-open): %s", getattr(cand, 'symbol', '?'), _atv_err)

        # E266: conviction score of this entry -> a size multiple for risk_engine's two RUPEE caps (None = feature off / too little known = the old fixed caps).
        # REAL only (DEMO keeps the plain caps). Never raises: any problem leaves the old size.
        _cv, _cv_note = None, ""
        if mode == "REAL":
            try:
                _cv_hold = _conviction_size.hold_reasons(
                    realized_pnl_today=account_state.realized_pnl_today, regime_override=bool(is_regime_override),
                    vix_mult=_vix_mult, calendar_mult=_cal_mult, opening_mult=_open_mult, regime_rules_mult=_regime_pen_mult)
                _cv = _conviction_size.long_decision(
                    cand, rr=rr, rr_floor=_rr_gate, market_score=market_score, threshold=threshold,
                    regime_override=bool(is_regime_override), drift_pct=drift_pct, max_drift_pct=max_drift_pct,
                    board_row=_board_rows.get(cand.symbol), hold=_cv_hold)
                _cv_note = _conviction_size.note(_cv)
                if _cv:
                    logger.info("entry_engine: %s %s %s parts=%s", mode, cand.symbol, _cv_note, _cv.get("detail"))
            except Exception as _cv_err:  # noqa: BLE001 - sizing extras must never stop an entry
                _cv, _cv_note = None, ""
                logger.warning("entry_engine: conviction sizing failed for %s (using the fixed caps): %s", cand.symbol, _cv_err)

        intent = OrderIntent(
            mode=mode, symbol=cand.symbol, side="BUY", qty=proposed_qty,
            entry_price=entry_price, stop_price=stop_price, target_price=target_price,
            market_data_timestamp=tick.as_of,
            recent_atr_pct=atr_pct,
            latest_tick_move_pct=None,
            avg_traded_value=avg_traded_value,
            size_mult=(_cv or {}).get("mult"),                       # E266
            size_ceiling_pct=(_conviction_size.ceiling_pct() if _cv else None),
            # 2026-09-01 fix: without this, risk_engine's own per-trade cap
            # check re-derives max_trade_risk from the raw (non-conviction)
            # account.risk_per_trade_pct and silently claws proposed_qty
            # back down to the base-percentage amount — nullifying the
            # conviction upsize we just computed above.
            adj_risk_pct=adj_risk_pct,
        )
        try:                                                                  # E276 round 59: a setup that proved itself has the total open-risk limit raised (entry_engine/risk_stage.py)
            from entry_engine import risk_stage as _rs
            account_state.max_portfolio_risk_pct = _rs.heat_limit_pct(db, (_setup_res or {}).get("id"), float(account_state.max_portfolio_risk_pct))
        except Exception:  # noqa: BLE001 - the ladder only loosens; a failure leaves the base limit
            logger.debug("entry: ignored error (fail-open)", exc_info=True)
        try:                                                                  # E285 round 166: value already held in this symbol, for the per-symbol exposure cap (pyramiding on)
            account_state.symbol_held_value = float(sum(
                (p.avg_entry_price or 0.0) * (p.qty_open or 0) for p in held_exposure_positions(db, mode) if p.symbol == cand.symbol
            ))
        except Exception:  # noqa: BLE001 - fail open: 0 = the old maths
            logger.debug("entry: held value lookup failed (fail-open)", exc_info=True)
        result = risk_evaluate(intent, account_state)
        try:                                                                  # round 223: say what cut the quantity (AMBUJACEM 18 -> 7 had no log line)
            from entry_engine import qty_trace as _qt
            _cut = _qt.cut_line(mode, cand.symbol, proposed_qty, result.approved_qty, result.check_name, result.reason, (_cv or {}).get("mult"))
            if _cut:
                logger.info(_cut)
        except Exception:  # noqa: BLE001 - a log line must never stop an entry
            logger.debug("entry: qty cut line failed (ignored)", exc_info=True)

        decision.proposed_qty        = result.approved_qty or proposed_qty
        decision.proposed_price      = entry_price
        decision.proposed_stop       = stop_price
        decision.proposed_target     = target_price
        decision.risk_verdict        = result.verdict.value
        decision.risk_verdict_reason = result.reason

        db.add(models.TradeRiskEvent(
            mode=mode, symbol=cand.symbol, check_name=result.check_name,
            verdict=result.verdict.value, detail=result.reason,
        ))

        if result.verdict != RiskVerdict.APPROVED:
            # 2026-09-03 fix: this branch has always labeled the candidate
            # "WAIT" (both decision.action and the entry_details row below)
            # — correctly, since risk_engine's REJECTED verdicts here are
            # temporary conditions (position cap full, per-trade risk cap,
            # etc. — see risk_engine/engine.py) that can clear on a later
            # cycle, not permanent rejections. But the summary counter
            # incremented was `rejected`, not `waited` — so the dashboard's
            # top-line "N waited / M rejected" never matched the actual
            # per-row "WAIT ..." labels underneath it (e.g. 18 rows all
            # reading "WAIT ... 3 positions already open" while the summary
            # said "2 waited · 18 rejected"). Counting `waited` here makes
            # the summary agree with what's actually shown per-candidate.
            # TradeRiskEvent (above) still separately records the granular
            # risk_engine verdict/reason for every check — unaffected.
            decision.action = "WAIT"
            waited += 1
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": result.reason, "risk_verdict": result.verdict.value})
            continue

        # ── Gate 5.55: same-day re-entry guard (group 264) ───────────────────────
        # A symbol whose position was already closed today pays a second full set of STT / stamp / exchange charges
        # (plus DP on carried holdings) for what is mostly churn. Blocked until tomorrow; stops are never affected.
        if config.REENTRY_SAME_DAY_BLOCK and mode == "REAL":
            if "closed_today" not in _gate_cache:
                _gate_cache["closed_today"] = entry_product.closed_today_symbols(db, mode)
            if cand.symbol in _gate_cache["closed_today"]:
                _re_reason = (f"{cand.symbol} was already traded and closed today - a same-day re-entry would pay a second "
                              "round of charges. Re-evaluated tomorrow.")
                decision.action = "WAIT"
                decision.reasoning = _re_reason
                decision.gate_tag = "reentry_same_day"
                waited += 1
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _re_reason,
                                       "risk_verdict": decision.risk_verdict, "gate_tag": "reentry_same_day"})
                continue

        # group 472: minimum shares per REAL entry (ENTRY_MIN_QTY, 0 = off). Too few shares cannot be scaled out or trailed.
        _min_q = int(getattr(config, "ENTRY_MIN_QTY", 0) or 0)
        _fq = int(result.approved_qty or proposed_qty or 0)
        if mode == "REAL" and _min_q > 1:
            # E273 round 23: the floor follows the cost gate (ENTRY_MIN_QTY_MODE cost), same knobs and target as Gate 5.6 below; never above the flat floor
            _mq_tv, _mq_ratio = _resolve_cost_gate_knobs(db, mode)
            _min_q = cost_model.effective_min_qty(
                entry_price, kronos_gate.effective_target_pct(target_pct, _kg_verdict, _kg_mode), _min_q,
                min_trade_value=_mq_tv, min_edge_to_cost_ratio=_mq_ratio)
        if mode == "REAL" and _min_q > 0 and _fq < _min_q:
            _mq_reason = (f"MIN_QTY: only {_fq} share(s) fit the risk cap (minimum {_min_q}) - too few to take a partial profit or trail; "
                          "waiting for a cheaper stock or a tighter stop.")
            decision.action = "WAIT"
            decision.reasoning = _mq_reason
            decision.gate_tag = "min_qty"
            waited += 1
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _mq_reason,
                                   "risk_verdict": decision.risk_verdict, "gate_tag": "min_qty"})
            continue

        # group 264: CNC vs INTRADAY for this entry (see entry_product.py) - decided once, used by the cost gate below and
        # by the order placement further down (carried on the staged dict).
        entry_prod, entry_prod_reason = entry_product.choose_entry_product(db, mode, cand.symbol, cand.decision_label)
        _carry_overnight = entry_prod == "CNC" and entry_product.may_hold_overnight(db, mode, cand.decision_label)

        # ── Gate 5.6: transaction-cost / minimum-edge floor (2026-09-18) ────────
        # Audit finding: nothing anywhere compared a candidate's expected ₹
        # edge against what it actually costs to round-trip the position.
        # Small per-trade risk sizing on ATR stops routinely produces 1-2
        # share positions where brokerage/STT/exchange charges/GST/stamp
        # duty are a large fraction of trade value — this closes that gap.
        # See cost_model.py and config.py's "Transaction-cost model" section.
        if config.COST_MODEL_ENABLED:
            final_qty_for_cost = result.approved_qty or proposed_qty
            min_trade_value, min_edge_to_cost_ratio = _resolve_cost_gate_knobs(db, mode)
            cost_check = cost_model.evaluate_entry_cost_gate(
                entry_price, final_qty_for_cost,
                kronos_gate.effective_target_pct(target_pct, _kg_verdict, _kg_mode),     # group 425: forecast EV instead of the fixed target (enforce only)
                product_type=entry_prod,
                min_trade_value=min_trade_value, min_edge_to_cost_ratio=min_edge_to_cost_ratio,
                include_dp=_carry_overnight,
            )
            logger.info("entry_engine: %s %s cost gate: qty %d, target edge Rs%.2f x %.0f%% win chance = Rs%.2f vs estimated charges Rs%.2f (%s)",
                        mode, cand.symbol, final_qty_for_cost, cost_check.expected_edge, 100.0 * cost_check.win_prob, cost_check.weighted_edge,
                        cost_check.estimated_cost, "pass" if cost_check.passes else "refused")      # round 153: expected charges recorded for every candidate
            if not cost_check.passes:
                if not cost_check.passes_min_value:
                    cost_reason = (
                        f"Position value ₹{cost_check.trade_value:,.0f} < "
                        f"₹{min_trade_value:,.0f} minimum — too small for fixed/"
                        "percentage transaction costs to make sense against."
                    )
                elif not cost_check.passes_min_net:
                    cost_reason = (
                        f"Expected edge ₹{cost_check.weighted_edge:,.2f} (target ₹{cost_check.expected_edge:,.2f} x {cost_check.win_prob:.0%} win chance) minus "
                        f"charges ₹{cost_check.estimated_cost:,.2f} is under the ₹{config.MIN_NET_EDGE_RS:,.0f} minimum net gain — too small an order to be worth taking."
                    )
                else:
                    cost_reason = (
                        f"Expected edge ₹{cost_check.weighted_edge:,.0f} (target ₹{cost_check.expected_edge:,.0f} x {cost_check.win_prob:.0%} win chance) is only "
                        f"{cost_check.ratio:.1f}x the estimated round-trip cost "
                        f"₹{cost_check.estimated_cost:,.0f} (floor {min_edge_to_cost_ratio:.1f}x). "
                        "Not enough real edge left after brokerage/STT/charges/slippage."
                    )
                decision.action = "WAIT"
                decision.reasoning = cost_reason
                decision.gate_tag = "cost_model"
                waited += 1
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                       "reasoning": cost_reason, "risk_verdict": decision.risk_verdict,
                                       "gate_tag": "cost_model"})
                continue

        # ── Gate 5.7 (group 329): results / earnings day ──────────────────────────────────────────────────────────
        # A stock reporting today can gap 5-10 % straight through its stop. Checked last among the per-candidate gates so the
        # (cached, at most one per symbol per day) event-service lookup only runs for a candidate everything else approved.
        # Fail-open: unknown date / event service down never blocks. See entry_engine/event_risk.py.
        if config.EARNINGS_DAY_BLOCK:
            _earn_reason = await asyncio.to_thread(event_risk.reject_reason, cand.symbol)
            if _earn_reason:
                decision.action = "WAIT"
                decision.reasoning = _earn_reason
                decision.gate_tag = "earnings_day"
                waited += 1
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _earn_reason,
                                       "risk_verdict": decision.risk_verdict, "gate_tag": "earnings_day"})
                continue

        # -- Gate 5.8 (group 330): negative news / events --------------------------------------------------------------
        # Same cached event-service answer as Gate 5.7 (no second call): event score at / below NEWS_NEGATIVE_BLOCK_SCORE, a regulatory
        # action, delisting risk or a fresh earnings miss. Fail-open on unknown. See event_risk.negative_news_reason.
        if config.NEWS_NEGATIVE_BLOCK_ENABLED:
            _news_reason = await asyncio.to_thread(event_risk.news_reason, cand.symbol)
            if _news_reason:
                decision.action = "WAIT"
                decision.reasoning = _news_reason
                decision.gate_tag = "negative_news"
                waited += 1
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _news_reason,
                                       "risk_verdict": decision.risk_verdict, "gate_tag": "negative_news"})
                continue

        # -- Gate 5.9 (E272 round 7): fresh NEGATIVE typed event -------------------------------------------------------
        # watchlist_engine/intraday_news.event_veto_reason: the typed event feed (probe, downgrade, results miss...) seen today, or a veto row kept from the
        # after-hours / 09:05 scan. A hard veto on a new long; unknown polarity never vetoes; unreadable = fail-open. Switch: INTRADAY_EVENT_VETO.
        if config.INTRADAY_EVENT_VETO:
            try:
                from watchlist_engine.intraday_news import event_veto_reason
                _ev_reason = event_veto_reason(db, mode, cand.symbol)   # cached snapshot + one indexed query: run inline, the session is not thread-safe
            except Exception:  # noqa: BLE001
                _ev_reason = None
            if _ev_reason:
                decision.action = "WAIT"
                decision.reasoning = _ev_reason
                decision.gate_tag = "event_veto"
                waited += 1
                db.add(decision)
                entry_details.append({"symbol": cand.symbol, "action": "WAIT", "reasoning": _ev_reason,
                                       "risk_verdict": decision.risk_verdict, "gate_tag": "event_veto"})
                continue

        # ── Gate 5.5: same-symbol duplicate guard (within this cycle) ──────────
        # See staged_symbols' declaration above the loop for the full incident
        # this closes. Checked here — after risk_evaluate has APPROVED this
        # candidate, right before it would be staged — so a legitimately
        # rejected/waited duplicate still gets its normal WAIT/REJECT reason;
        # only a candidate that would otherwise have produced a second
        # same-symbol entry this cycle is caught by this specific message.
        if cand.symbol in staged_symbols:
            decision.action = "WAIT"
            decision.reasoning = (
                f"Another candidate for {cand.symbol} was already approved and staged "
                "for entry earlier this same cycle — refusing a second BUY for the same "
                "symbol in one cycle (duplicate candidate rows, e.g. a manual queue plus "
                "an auto-sourced row). Re-evaluated fresh next cycle if still applicable."
            )
            decision.gate_tag = "dup_staged"            # round 691 (E713): was untagged
            waited += 1
            db.add(decision)
            entry_details.append({"symbol": cand.symbol, "action": "WAIT",
                                   "reasoning": decision.reasoning, "risk_verdict": decision.risk_verdict})
            continue
        await order_flow.add_d20(decision, cand.symbol, proposed_qty)    # group 427: 20-level book for the record, never blocks
        staged_symbols.add(cand.symbol)

        # ── Approved — stage for this cycle's cross-candidate ranking ──────────
        # 2026-09-08 fix: used to place the order immediately right here. Now
        # stashes everything place_approved_entry (below, after the main loop)
        # needs, and defers the actual entered/reserved_cash/order-placement
        # side effects until Gate 6 has ranked this cycle's full approved batch
        # — see config.py's ENTRY_CYCLE_QUALITY_FILTER_ENABLED docstring.
        raw_composite_score = _composite_quality_score(cand.conviction_score, rr, drift_pct, max_drift_pct)
        # 2026-09-10 (session22, user request): candidates carried over by
        # auto_pilot's EOD signal scan (see _prepick /
        # _requeue_overnight_priority_candidates) already survived a full
        # day's price action plus a second end-of-day re-scan of the source
        # feeds — more confirmation than an intraday candidate gets. Give
        # them a flat ranking bonus for Gate 6 only; every individual gate
        # above (extension/drift caps, risk_engine, cash) still applies to
        # them exactly like any other candidate.
        is_overnight_priority = bool(getattr(cand, "overnight_priority", False))
        if is_overnight_priority:
            raw_composite_score = min(100.0, raw_composite_score + config.ENTRY_OVERNIGHT_PRIORITY_BONUS)
        # 2026-09-11 (session23, user request): small, capped +/- nudge from
        # how this candidate's NSE sector's closest US sector ETF closed
        # overnight (see market_context/sector_signal.py and config's
        # US_SECTOR_SIGNAL_ENABLED). 0.0 for every candidate when the
        # feature is off/unmapped/no data — same "ranking nudge only,
        # never a gate" posture as the overnight-priority bonus above.
        us_sector_bonus = float(getattr(cand, "us_sector_bonus", 0.0) or 0.0)
        if us_sector_bonus:
            raw_composite_score = max(0.0, min(100.0, raw_composite_score + us_sector_bonus))
        # 2026-10-04 (user request): small CAPPED nudge from fresh market-hours news on this symbol
        # (watchlist_engine/intraday_news.py - +bonus for fresh positive news, -penalty for fresh
        # negative news such as a probe/downgrade). 0.0 when there is none / it expired / the
        # feature is off. Ranking nudge only, never a gate; every gate above still applied.
        try:
            from watchlist_engine.intraday_news import intraday_news_bonus
            news_bonus = float(intraday_news_bonus(db, cand.symbol) or 0.0)
        except Exception:
            news_bonus = 0.0
        if news_bonus:
            raw_composite_score = max(0.0, min(100.0, raw_composite_score + news_bonus))
        # E115: Time Machine odds of this trade's own levels (verdict from Gate 4h, +/- TM_PICK_NUDGE_PTS), ranking only, never a gate.
        _tm_pts = tm_gate.rank_points(_tm_ev)
        if _tm_pts:
            raw_composite_score = max(0.0, min(100.0, raw_composite_score + _tm_pts))
        # group332: Market Board verdict on this symbol (conviction/rank/zone/chase), capped +/- nudge, ranking only.
        board_bonus = _shortlist.board_nudge(_board_rows.get(cand.symbol))
        if board_bonus:
            raw_composite_score = max(0.0, min(100.0, raw_composite_score + board_bonus))
        is_upper_circuit = (cand.decision_label or "").upper() == "VOLUME_SHOCK_UPPER_CIRCUIT"
        # BUG FIX (2026-09-10): comment at Gate 6 said "UC scores now 85
        # so they sort first" but _composite_quality_score() was never told
        # about UPPER_CIRCUIT and computed the same blended score as any
        # other candidate — a low-conviction UC with poor drift (e.g. already
        # at the band edge) could score 35 and sort BELOW non-UC candidates
        # that cleared the 50 floor, violating the stated design where UC
        # always sorts ahead. Gate 6's floor-bypass (is_upper_circuit check
        # in the filter below) already ensures they enter regardless of their
        # own score, but the sort itself was still wrong: a UC candidate
        # at position 4 of 6 (i.e. beyond ENTRY_MAX_NEW_PER_CYCLE=3) would
        # be dropped by the max-per-cycle cap while weaker non-UC candidates
        # ahead of it in the sort were selected. Now UC candidates are always
        # assigned composite_score = max(raw_score, 85) so they ALWAYS sort
        # ahead of any non-UC candidate with a score below 85 — 85 matches
        # the value the original comment promised, and still respects
        # relative ordering between multiple UC candidates (both stay at 85
        # unless their raw score was already above 85, in which case the
        # higher raw score is kept).
        composite_score = max(raw_composite_score, 85.0) if is_upper_circuit else raw_composite_score
        approved_entries.append({
            "cand": cand, "decision": decision,
            "entry_price": entry_price, "stop_price": stop_price, "target_price": target_price,
            "rr": rr, "adj_risk_pct": adj_risk_pct, "is_regime_override": is_regime_override,
            "size_note": _cv_note,                                  # E266
            "composite_score": composite_score,
            "raw_composite_score": raw_composite_score,
            "is_upper_circuit": is_upper_circuit,
            "is_overnight_priority": is_overnight_priority,
            "us_sector_bonus": us_sector_bonus,
            "intraday_news_bonus": news_bonus,
            "board_bonus": board_bonus,
            "board_side": (_board_rows.get(cand.symbol) or {}).get("side"),     # group338: lets Gate 6 drop board-bearish picks (long-only)
            "entry_product": entry_prod,
        })

        # BUG FIX (2026-09-10, session21c audit): reserved_cash exists to make
        # _account_state's cash_available (line ~297: account.cash_available -
        # reserved_cash) reflect what earlier candidates THIS SAME CYCLE have
        # already tentatively committed, so candidate #2 in a batch doesn't get
        # sized as if candidate #1 (already staged) never happened. That only
        # works if the increment lands here — the moment a candidate is staged,
        # while the per-candidate loop above is still running and will call
        # _account_state again for the NEXT candidate. The increment used to be
        # deferred to the "for e in selected" loop below, which only starts
        # running AFTER this entire per-candidate loop has already finished —
        # every _account_state() call this cycle had already happened by then,
        # so every candidate was sized against the FULL account.cash_available
        # with reserved_cash permanently 0, no matter how many earlier
        # candidates in the same cycle had already been staged for the same
        # pool of cash. Concretely: with ₹100,000 cash and three ₹50,000
        # candidates, each was independently approved (each individually fits
        # under ₹100,000 per risk_engine's cash_available_cap check), and if
        # Gate 6 selected more than one of them, the second and third REAL
        # placement would be sent to Dhan and rejected for insufficient funds
        # — a risk-approved entry failing at the broker for a reason this
        # system's own sizing was supposed to prevent. Reserving here, as soon
        # as a candidate is staged, means the NEXT candidate evaluated in this
        # same loop sees the reduced cash and sizes (or rejects on
        # cash_available_cap) accordingly — conservative if a staged candidate
        # later gets bumped by Gate 6's ranking (see below), but undersizing a
        # later candidate is a far smaller problem than sending a doomed order
        # to the broker. Gate 6 itself runs after this entire loop finishes, so
        # a candidate it later drops (see "for e in skipped" below) can't be
        # un-reserved in time to matter — nothing left in this cycle reads
        # reserved_cash for sizing once the loop below has started — so it's
        # deliberately not released for skipped candidates either.
        reserved_cash += (result.approved_qty or proposed_qty) * entry_price

    # ── Gate 6: cycle-level cross-candidate quality ranking ─────────────────
    # Only ever narrows what was already risk-approved — never overrides
    # gates 1-5 or risk_engine, and never turns a WAIT/REJECT into an ENTER.
    # 2026-09-09 fix: UPPER_CIRCUIT candidates (69.7% backtest win rate) bypass
    # the composite floor — their signal strength is established by the backtest,
    # not by the R:R/drift blend that composite measures. They still count toward
    # ENTRY_MAX_NEW_PER_CYCLE and must rank above non-UC entries when slots are
    # limited (sorted by composite_score desc, UC scores now 85 so they sort first).
    reserve: list = []
    if approved_entries and config.ENTRY_CYCLE_QUALITY_FILTER_ENABLED:
        # group332: best-3-to-5 shortlist (entry_engine/shortlist.py) - same ordering/floor/UC-bypass/max-new rules as before, now
        # visible: the shortlist (up to ENTRY_SHORTLIST_MAX) is logged and the entries are its first ENTRY_MAX_NEW_PER_CYCLE.
        _sl = _shortlist.build(approved_entries)
        tm_gate.note_shortlist(_sl["shortlist"])                    # E115: trigger - background Time Machine verdicts for the shortlist, kept on the 15-minute timer
        selected, skipped = _sl["selected"], _sl["skipped"]
        # group335: shortlist picks beyond ENTRY_MAX_NEW_PER_CYCLE are kept in reserve - if a selected pick's broker placement fails, the next
        # reserve pick is placed in its slot this same cycle instead of waiting a whole cycle. Whatever is left unused is marked WAIT below.
        if getattr(config, "ENTRY_SHORTLIST_FALLTHROUGH", True):
            _sel_ids = {id(x) for x in selected}
            reserve = [x for x in _sl["shortlist"] if id(x) not in _sel_ids]
            _res_ids = {id(x) for x in reserve}
            skipped = [x for x in skipped if id(x) not in _res_ids]
        _shortlist.record(mode, _sl, len(approved_entries), selected, reserve)           # group337: for GET /shortlist/{mode}
        logger.info(
            "entry_engine: %s shortlist %d of %d approved - %s | entering %d",
            mode, len(_sl["shortlist"]), len(approved_entries),
            ", ".join(f"{e['cand'].symbol}={e['composite_score']:.1f}" for e in _sl["shortlist"]) or "none", len(selected),
        )
    else:
        selected, skipped = approved_entries, []

    def _mark_skipped_wait(entries, note: str = "") -> None:
        """Mark risk-approved entries that lose out this cycle as WAIT (unchanged text; group335 made it callable twice)."""
        nonlocal waited
        for e in entries:
            decision = e["decision"]
            decision.action = "WAIT"
            # 2026-09-09 fix (session20): this used to say "not among top N, OR
            # below floor" for every skipped candidate regardless of which one
            # actually applied — leaving no way to tell, from the message alone,
            # whether a candidate lost out to stronger competition this cycle or
            # never had a chance to clear the floor at all. State the real reason.
            below_floor = (
                e["composite_score"] < config.ENTRY_MIN_COMPOSITE_SCORE
                and not e["is_upper_circuit"]
            )
            if below_floor:
                why = (
                    f"below the {config.ENTRY_MIN_COMPOSITE_SCORE:.0f} composite floor "
                    "(setup quality itself, not competition from other candidates)"
                )
            else:
                why = (
                    f"not among this cycle's top {config.ENTRY_MAX_NEW_PER_CYCLE} candidates "
                    "(cleared the floor but ranked below stronger setups this cycle)"
                )
            decision.reasoning = (
                f"Risk-approved (composite quality score {e['composite_score']:.1f}/100 — "
                f"conviction/R:R/drift-safety blend) but {why}. Concentrating capital in "
                "the strongest setups this cycle rather than every setup that merely cleared the "
                "individual gates — re-evaluated fresh next cycle."
            )
            if note:
                decision.reasoning += f" {note}"
            decision.gate_tag = "auto_pause_reserve" if note else ("below_floor" if below_floor else "not_top_n")            # round 691 (E713): was untagged
            waited += 1
            db.add(decision)
            entry_details.append({
                "symbol": e["cand"].symbol, "action": "WAIT",
                "reasoning": decision.reasoning, "risk_verdict": decision.risk_verdict,
            })

    _mark_skipped_wait(skipped)

    _queue = list(selected)
    _qi = 0
    while _qi < len(_queue):
        e = _queue[_qi]
        _qi += 1
        _slot_failed = False          # group335: set when this pick's broker placement failed for a reason specific to it
        cand, decision = e["cand"], e["decision"]
        entry_price, stop_price, target_price = e["entry_price"], e["stop_price"], e["target_price"]
        rr, adj_risk_pct, is_regime_override = e["rr"], e["adj_risk_pct"], e["is_regime_override"]

        # group468 (item 11): approve-first mode. OFF unless APPROVE_FIRST_N > 0; REAL only. While the first N entries after a
        # settings change are unapproved the candidate is held like a stale-price one (queued again, no decision row) and you are told
        # once. Fails open: any error inside the helper lets the entry proceed exactly as before.
        if approve_first.active(mode):
            _ap = approve_first.gate(db, mode, cand.symbol, {
                "qty": decision.proposed_qty, "price": entry_price, "stop": stop_price, "target": target_price,
                "conviction": cand.conviction_score})
            if not _ap["allowed"]:
                cand.consumed = False
                waited += 1
                if _ap.get("new_pending"):
                    await notify_async(
                        f"🕵️ *Approval needed* — {cand.symbol}\n{decision.proposed_qty} @ ₹{entry_price:.2f} | stop ₹{stop_price:.2f} | "
                        f"target ₹{target_price:.2f} | conviction {cand.conviction_score}\n"
                        f"Settings changed recently; approve with POST /approvals/REAL/{cand.symbol}/approve "
                        f"({_ap['remaining']} approval(s) left). Not approved within {approve_first.ttl_s() / 60:.0f} min = not bought."
                    )
                elif opening_guard.should_log(f"{mode}:approve_first:{cand.symbol}"):
                    logger.info("entry_engine: %s %s held back, %s (candidate left queued)", mode, cand.symbol, _ap["reason"])
                continue

        decision.action = "ENTER"
        if is_regime_override:
            decision.reasoning = (
                f"Regime override: score {market_score} < gate {threshold} ({threshold_src}), "
                f"but this was the top-conviction candidate this cycle (conviction "
                f"{cand.conviction_score}) — let through at {config.ENTRY_REGIME_OVERRIDE_RISK_SCALE:.0%} "
                "of normal risk sizing instead of blocking every entry until the regime recovers."
            )
        entered        += 1
        # 2026-09-10 session21c audit fix: NOT incremented again here — this
        # candidate's cash was already reserved the moment it was staged in
        # the loop above (see that fix's comment). Incrementing a second time
        # here would double-reserve it against nothing (there are no more
        # _account_state() calls left this cycle for it to protect), silently
        # inflating reserved_cash and, via account_state's max(0.0, ...)
        # floor, eventually making cash_available look artificially lower
        # than it really is for any LATER cycle that (incorrectly) carried
        # this variable forward — it doesn't today (reserved_cash is function-
        # local, reset to 0.0 every call), but doubling it here served no
        # purpose even within this cycle, since the loop that reads it is
        # already finished.
        db.add(decision)
        _write_behind.divert_pending_waits(db)   # A3: earlier plain WAIT rows must not ride this flush
        db.flush()

        order = models.TradeOrder(
            mode=mode, decision_id=decision.id, symbol=cand.symbol, side="BUY",
            order_type=config.ENTRY_ORDER_TYPE, qty=decision.proposed_qty,
            limit_price=entry_price,
            valid_until=datetime.now(timezone.utc) + timedelta(minutes=config.ENTRY_VALIDITY_MINUTES),
            status="PLACED",
            # 2026-09-02 Short-Term Trading Upgrade: carry the watchlist origin
            # forward so portfolio.py can stamp the resulting TradePosition.
            watchlist_entry_id=getattr(cand, "watchlist_entry_id", None),
            # 2026-09-12 fix: carry the candidate's source_tab forward too,
            # same reasoning — lets exit_engine._load_profile recognize a
            # volume_shock-origin position even when it has no
            # watchlist_entry_id (volume_shock candidates never go through
            # the watchlist engine — see candidate_engine's
            # _refresh_volume_shock_candidates).
            source_tab=getattr(cand, "source_tab", None),
            # Market Weather: the state in force when this order was placed (None when no state is active).
            market_state=_ms_current_profile()["market_state"],
            profile_version=_ms_current_profile()["profile_version"],
            strategy_version=_sv_current(),                       # round 557: the calibrated strategy switches in force (None = could not be read)
            # 2026-09-18 fix (selective overnight hold): carry the candidate's
            # decision_label/conviction_score forward too, so portfolio.py can
            # stamp the resulting TradePosition and EOD square-off can decide
            # overnight-hold eligibility without a join. See models.py
            # TradeOrder.entry_decision_label's docstring.
            entry_decision_label=cand.decision_label,
            entry_conviction_score=cand.conviction_score,
            # 2026-09-18 audit fix #2 (regime-override win-rate tracking):
            # carries this cycle's regime-override bypass flag onto the
            # order so portfolio.py can stamp it onto the resulting
            # TradePosition at fill time. See models.py TradeOrder.
            # is_regime_override's docstring.
            is_regime_override=is_regime_override,
            # 2026-09-15 fix (session38): this automated entry path has
            # always bought CNC (dhan_client.place_order's default — never
            # passed explicitly a few lines below), but that fact was never
            # persisted anywhere, so exit_engine couldn't later tell CNC and
            # INTRADAY-bought positions apart. Now explicit and stored — see
            # models.py TradeOrder.product_type's docstring.
            product_type=e.get("entry_product", "CNC"),   # group 264: INTRADAY for same-day exits
        )
        db.add(order)
        db.flush()
        _raw = e.get("raw_composite_score", e["composite_score"])
        _uc_note = f" [UC floor→{e['composite_score']:.0f}]" if e.get("is_upper_circuit") and _raw < e["composite_score"] else ""
        _op_note = f" [overnight-priority +{config.ENTRY_OVERNIGHT_PRIORITY_BONUS:.0f}]" if e.get("is_overnight_priority") else ""
        _sb = e.get("us_sector_bonus", 0.0)
        _sb_note = f" [US-sector {'+' if _sb >= 0 else ''}{_sb:.1f}]" if _sb else ""
        _nb = e.get("intraday_news_bonus", 0.0)
        _sb_note += f" [news {'+' if _nb >= 0 else ''}{_nb:.1f}]" if _nb else ""
        db.add(models.TradeOrderEvent(
            order_id=order.id, event_type="PLACED",
            detail=(
                f"Limit ₹{entry_price:.2f} | stop ₹{stop_price:.2f} | "
                f"target ₹{target_price:.2f} | R:R {rr:.2f} | "
                f"conviction {cand.conviction_score} | adj_risk {adj_risk_pct:.2f}% | "
                f"regime_score {market_score} (gate={threshold},{threshold_src}) | "
                f"composite {_raw:.1f}{_uc_note}{_op_note}{_sb_note}"
                f"{' | REGIME OVERRIDE' if is_regime_override else ''} | "
                f"{(e.get('size_note') + ' | ') if e.get('size_note') else ''}"
                f"valid {config.ENTRY_VALIDITY_MINUTES}m"
            ),
        ))

        # ── REAL: place at Dhan ────────────────────────────────────────────────
        if mode == "REAL":
            _order_tag = f"stk{order.id}"                       # A1b: correlation tag sent to Dhan, used to find the order again after an error
            _broker_call_started = False
            _blocked_uncertain = _uncertain_buy_active(mode, cand.symbol)
            _blocked_dup = False
            _uncertain = False
            try:
                if _blocked_uncertain:
                    raise RuntimeError(f"{cand.symbol}: an earlier BUY today could not be verified at Dhan - not buying it again until checked.")
                security_id   = dhan_client.get_security_id(db, cand.symbol)
                # E285 round 165: ask Dhan itself (positions + live BUY orders) before sending. The database guard missed JSW Energy's second BUY.
                from entry_engine import broker_dup_guard
                _dup, _dup_why = broker_dup_guard.check(db, cand.symbol, security_id)
                if _dup:
                    _blocked_dup = True
                    logger.critical("entry_engine: BUY %s refused - %s (not sent; the database guard did not see it)", cand.symbol, _dup_why)
                    raise RuntimeError(f"{cand.symbol}: duplicate BUY refused - {_dup_why}.")
                # AUDIT FIX (this session): the shared cross-service Dhan
                # account-wide order-rate guard (execution/shared_order_budget.py)
                # was wired into manual_engine.py's manual BUY path and into
                # exit_engine.py's exits, but never into this — the AUTOMATIC
                # entry path, by far the highest-volume order-placement route
                # in this service (every auto-pilot cycle, for every symbol
                # that clears risk_evaluate). Since the entire point of the
                # shared budget is to catch real-trade-service +
                # position-stocks-service combined approaching Dhan's real
                # account-wide order cap (manual_engine.py's own comment: "the
                # automatic entry path is not gated by this" — true, but that
                # left the highest-volume path uncovered, undermining most of
                # what the shared guard exists for), leaving this path out
                # meant the two services' combined order volume was never
                # actually being tracked/gated for the case that matters most.
                # Checked here, right before the real Dhan call — same
                # fail-open behavior and same failure-handling shape as
                # manual_engine.py's identical check (a RuntimeError here
                # is caught by the except block just below and turned into a
                # clean REJECTED/WAIT outcome, same as any other Dhan
                # placement failure).
                if not shared_order_budget.check_and_reserve(db):
                    raise RuntimeError(
                        "Shared Dhan account-wide order budget exhausted for today "
                        "(shared with position-stocks-service) — try again tomorrow "
                        "or raise SHARED_DAILY_ORDER_BUDGET."
                    )
                # AUDIT FIX (session60): cross-service symbol lock — this
                # service and position-stocks-service share one Dhan
                # account, which holds a single consolidated position per
                # symbol with no concept of which service's shares are
                # whose. Confirmed cause of the AEGISVOPAK broker
                # order-type mismatch. Claimed here, right before the real
                # Dhan call; released below if this placement is REJECTED,
                # and by expire_stale_orders() if it's later EXPIRED
                # unfilled, and by exit_engine once the resulting position
                # is fully flat. See execution/shared_symbol_lock.py.
                if not shared_symbol_lock.try_claim(db, cand.symbol, mode="REAL"):
                    raise RuntimeError(
                        f"{cand.symbol} is already held by position-stocks-service on the "
                        "shared Dhan account — buying it here too would create a "
                        "duplicate broker position."
                    )
                _broker_call_started = True
                broker_result = dhan_client.place_order(
                    db, is_armed=gate_armed,
                    tag=_order_tag,
                    security_id=security_id,
                    exchange_segment=dhan_client.NSE_EQ_SEGMENT,
                    transaction_type="BUY",
                    quantity=decision.proposed_qty,
                    order_type=config.ENTRY_ORDER_TYPE,
                    price=entry_price,
                    # 2026-09-15 fix (session38): made explicit instead of
                    # relying on place_order's CNC default — matches
                    # order.product_type set above, so the two never drift
                    # apart if place_order's default ever changes.
                    product_type=e.get("entry_product", "CNC"),
                )
                dhan_order_id = str(
                    broker_result.get("orderId") or broker_result.get("order_id") or ""
                )
                if not dhan_order_id:
                    raise RuntimeError(f"Dhan returned no order id: {broker_result}")
                record_real_order_sent(db, order, dhan_order_id)
                approve_first.mark_entered(db, mode, cand.symbol, {"qty": decision.proposed_qty, "price": entry_price})   # group468
                await notify_async(
                    f"📤 *BUY sent (auto)*{' 🟡 REGIME OVERRIDE' if is_regime_override else ''} — {cand.symbol}\n"
                    f"{decision.proposed_qty} @ ₹{entry_price:.2f} "
                    f"| stop ₹{stop_price:.2f} | target ₹{target_price:.2f}\n"
                    f"R:R {rr:.2f} | conviction {cand.conviction_score} | composite {e['composite_score']:.1f}"
                    f"\n| market score {market_score} (gate={threshold},{threshold_src})\n"
                    + (f"{e['size_note']} | ₹{decision.proposed_qty * entry_price:,.0f} position\n" if e.get("size_note") else "")
                    + f"Awaiting broker fill confirmation."
                )
            except Exception as ex:
                logger.error("REAL order placement failed for %s: %s", cand.symbol, ex)
                # A1b (2026-10-22): the BUY may be LIVE at Dhan even though this call raised (read timeout, dropped connection, an SDK
                # envelope built from a network error). Before calling it REJECTED - which frees the symbol and lets the next cycle buy it
                # AGAIN - look the order up by the tag we sent. Found = book it as sent. Order book unreadable = UNKNOWN: keep the symbol
                # locked for today and ask the operator to check Dhan. Clean broker rejections are not found there and fall through as before.
                _recovered_row, _checked_ok = (None, True)
                if _broker_call_started and not dhan_client.is_clear_broker_rejection(str(ex)):
                    _recovered_row, _checked_ok = dhan_client.find_order_by_tag(db, _order_tag)
                if _recovered_row is not None:
                    _rid = str(_recovered_row.get("orderId") or _recovered_row.get("order_id") or "")
                    logger.critical("entry_engine: BUY %s raised (%s) but Dhan HAS the order %s (tag %s) - booking it as sent, not rejected",
                                    cand.symbol, ex, _rid, _order_tag)
                    record_real_order_sent(db, order, _rid)
                    approve_first.mark_entered(db, mode, cand.symbol, {"qty": decision.proposed_qty, "price": entry_price})
                    await notify_async(f"⚠️ *BUY recovered* - {cand.symbol}\nThe call errored ({str(ex)[:120]}) but Dhan holds the order {_rid}; booked as sent, no second order placed.")
                else:
                    _uncertain = _broker_call_started and not _checked_ok
                    if _uncertain:
                        _mark_uncertain_buy(mode, cand.symbol)
                        await notify_async(f"🚨 *BUY status UNKNOWN* - {cand.symbol}\nThe order call errored and Dhan's order book could not be read. "
                                           "Check Dhan for this symbol. No new BUY for it today.")

                if _recovered_row is None:
                    # group335: a failure about THIS symbol frees its slot for the next shortlisted pick; an account-wide one (shared order
                    # budget used up) does not - every other pick would hit the same wall.
                    _slot_failed = "order budget exhausted" not in str(ex).lower()
                    # E357: commit the REJECTED status and its event row FIRST. release() below rolls the session back when it fails, which
                    # used to discard the uncommitted status (the order stayed PLACED, no event, no trace of the refusal).
                    _commit_rejection(db, order, f"Dhan placement failed: {ex}")
                    # AUDIT FIX (session60): release the symbol claim taken
                    # above on ANY placement failure (including our own
                    # "already held by the other service" RuntimeError above,
                    # which is a harmless no-op release since try_claim never
                    # actually gave us that row) — otherwise a rejected order
                    # permanently locks this symbol out for this service.
                    if not (_uncertain or _blocked_uncertain or _blocked_dup):
                        shared_symbol_lock.release(db, cand.symbol)
                    decision.action = "WAIT"
                    # E358: an UNKNOWN BUY (the call errored and Dhan's order book could not be read) may be live at Dhan, so its cash is NOT
                    # handed back to the rest of this cycle: another candidate could otherwise spend money that is already committed. The
                    # next cycle reads Dhan's live balance, which then reflects the truth either way.
                    _cash_back = 0.0 if _uncertain else decision.proposed_qty * entry_price
                    if dhan_client.is_invalid_ip_error(str(ex)):
                        decision.reasoning = (
                            "Risk-approved but blocked: Dhan rejected — outbound IP not whitelisted. "
                            "Auto-paused REAL. See GET /dhan/network-check."
                        )
                        entered       -= 1
                        waited        += 1
                        reserved_cash -= _cash_back
                        entry_details.append({
                            "symbol": cand.symbol, "action": decision.action,
                            "reasoning": decision.reasoning, "risk_verdict": decision.risk_verdict,
                        })
                        db.commit()
                        # E197: this early return used to skip the end-of-cycle bookkeeping. The picks still waiting (the
                        # reserve and any selected pick not yet reached) had already been consumed, so they vanished with no
                        # decision row, and the Board's shortlist panel kept their outcome blank. Record them as WAIT (the
                        # engine re-evaluates fresh once REAL is re-armed) and close the shortlist, same as a normal cycle end.
                        try:
                            _shortlist.mark(mode, cand.symbol, f"PLACEMENT_FAILED:{str(decision.reasoning or '')[:90]}")
                            _mark_skipped_wait(list(reserve) + list(_queue[_qi:]), note="REAL was auto-paused this cycle (Dhan IP not whitelisted), so no further BUY was tried.")
                            _shortlist.finalize(mode)
                            _write_behind.divert_pending_waits(db)
                            db.commit()
                        except Exception:  # noqa: BLE001 - bookkeeping must never block the auto-disarm below
                            logger.exception("entry_engine: %s invalid-IP bookkeeping failed", mode)
                        from auth.dhan_credentials import disarm_on_invalid_ip
                        just_disarmed = disarm_on_invalid_ip(db, mode, str(ex))
                        if just_disarmed:
                            await notify_async(
                                "🚨 *REAL trading auto-paused* — Dhan rejecting orders (IP not whitelisted). "
                                "Check GET /dhan/network-check for the IP to whitelist."
                            )
                        return {
                            "evaluated": len(candidates), "entered": entered,
                            "waited": waited, "rejected": rejected,
                            "auto_disarmed": "invalid_ip", "entry_details": entry_details,
                        }
                    elif dhan_client.is_circuit_limit_error(str(ex)):
                        # 2026-09-15 fix (session41b): BUY rejected because the
                        # stock is at or beyond its upper circuit price band.
                        # Retrying at the same price will always fail.  Skip this
                        # candidate for the rest of today — it has no intraday
                        # exit room even if the BUY did somehow fill.
                        decision.reasoning = (
                            f"Risk-approved but Dhan rejected — stock at circuit limit "
                            f"(price outside NSE band). Skipping for today: {ex}"
                        )
                        entered       -= 1
                        waited        += 1
                        reserved_cash -= _cash_back
                        _mark_circuit_rejected(mode, cand.symbol)   # E217: the "skipping for today" above is now real
                        db.commit()
                        logger.warning(
                            "real-trade entry: %s BUY rejected — circuit limit. "
                            "Skipping this candidate (no intraday upside/exit room). Error: %s",
                            cand.symbol, ex,
                        )
                        await notify_async(
                            f"⚠️ *BUY skipped (circuit limit)* — {cand.symbol}\n"
                            f"Stock is at/beyond its NSE price band — no intraday exit room.\n"
                            f"{str(ex)[:200]}"
                        )
                    else:
                        decision.reasoning = f"Risk-approved but Dhan placement failed: {ex}"
                        entered       -= 1
                        waited        += 1
                        reserved_cash -= _cash_back  # release reserved capital
                        db.commit()
                        await notify_async(
                            f"⚠️ *Auto BUY rejected by Dhan* — {cand.symbol}\n{str(ex)[:300]}"
                        )

        db.add(decision)
        entry_details.append({
            "symbol": cand.symbol, "action": decision.action,
            "reasoning": decision.reasoning, "risk_verdict": decision.risk_verdict,
        })
        # group337: what became of this pick, for the Board tab's shortlist panel
        _shortlist.mark(mode, cand.symbol, "ENTERED" if decision.action == "ENTER" else f"PLACEMENT_FAILED:{str(decision.reasoning or '')[:90]}")
        # group335: this pick's placement failed -> give its slot to the next shortlisted pick (best first) while slots remain this cycle.
        if _slot_failed and reserve and entered < config.ENTRY_MAX_NEW_PER_CYCLE:
            _nxt = reserve.pop(0)
            _queue.append(_nxt)
            logger.info("entry_engine: %s placement failed for %s - promoting next shortlisted pick %s (composite %.1f)",
                        mode, cand.symbol, _nxt["cand"].symbol, _nxt["composite_score"])

    # group335: shortlist picks that were never needed are marked WAIT exactly as before (same reasoning text).
    _mark_skipped_wait(reserve)
    _shortlist.finalize(mode)                                  # group337: reserve picks never needed -> NOT_NEEDED

    _write_behind.divert_pending_waits(db)                     # A3: WAIT rows go behind the cycle; the commit below carries orders / ENTER rows only
    db.commit()
    log_action_behind(db, actor="system", action="ENTRY_CYCLE", mode=mode,
               detail=(
                   f"evaluated={len(candidates)} entered={entered} waited={waited} "
                   f"rejected={rejected} market_score={market_score} "
                   f"regime_gate={threshold}({threshold_src})"
               ))
    return {
        "evaluated": len(candidates), "entered": entered,
        "waited": waited, "rejected": rejected,
        "entry_details": entry_details,
        "regime": {"score": market_score, "gate": threshold, "source": threshold_src},
    }


# ── DEMO pending fill simulation ──────────────────────────────────────────────

async def check_pending_fills(db: Session, mode: str) -> int:
    if mode != "DEMO":
        return 0
    from portfolio.portfolio import try_fill_entry
    pending = db.query(models.TradeOrder).filter_by(mode=mode, status="PLACED", side="BUY").all()
    # E199b: an order whose ENTRY_VALIDITY_MINUTES window has closed must not fill any more. try_fill_entry's contract says the caller
    # checks expiry, but this loop never did, and cycle_runner / the main.py self-heal call this BEFORE expire_stale_orders, so a
    # stale DEMO limit (cycle outage, restart, slow cycle) still filled the moment price dipped into the zone - a late chase that the
    # no-chase rule exists to prevent, and one REAL can never do (its order is cancelled at Dhan). Leave it for expire_stale_orders.
    _now = datetime.now(timezone.utc)
    _live = []
    for o in pending:
        vu = o.valid_until
        if vu is not None:
            if vu.tzinfo is None:
                vu = vu.replace(tzinfo=timezone.utc)
            if vu < _now:
                continue
        _live.append(o)
    pending = _live
    if not pending:
        return 0
    symbols = list({o.symbol for o in pending})
    try:
        ticks = await get_quotes(symbols)
    except Exception:  # noqa: BLE001 - a quote-feed hiccup must not abort the cycle before exits run; orders stay PLACED
        logger.exception("check_pending_fills: quote fetch failed - no simulated fills this pass")
        return 0
    filled  = 0
    for order in pending:
        _oid, _sym = order.id, order.symbol          # read before any rollback expires the instance
        # E203: one bad order (missing decision AND limit price, a failed account / position write inside try_fill_entry) used to raise
        # out of this loop: no other pending order was filled, expire_stale_orders and the exit stage after it never ran in that
        # cycle, and the half-written FILLED state stayed on the session. Roll back that one order and carry on.
        try:
            tick = ticks.get(order.symbol)
            if tick is None:
                continue
            # E204: the entry gate (group290 / group388) refuses to build an order on an old or unknown-age price, but this simulated
            # fill took any tick as is. A DEMO limit therefore "filled" on a stale feed reading (feed stalled, market-data cache served
            # an old value) that the live market never offered, flattering DEMO results. Same gate and same switches
            # (ENTRY_MAX_QUOTE_AGE_S, 0 = off; ENTRY_QUOTE_AGE_UNKNOWN). The order stays PLACED and is re-checked next pass, or expires.
            _why = _entry_quote_age_reason(tick)
            if _why:
                logger.info("check_pending_fills: %s not filled this pass - %s", _sym, _why)
                continue
            dec    = db.query(models.TradeDecision).filter_by(id=order.decision_id).first()
            stop_p = dec.proposed_stop   if dec else order.limit_price * (1 - FLAT_STOP_PCT   / 100.0)
            tgt_p  = dec.proposed_target if dec else order.limit_price * (1 + FLAT_TARGET_PCT / 100.0)
            if try_fill_entry(db, order, tick, stop_p, tgt_p):
                filled += 1
        except Exception:  # noqa: BLE001
            logger.exception("check_pending_fills: order %s (%s) failed - skipped this pass", _oid, _sym)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                logger.debug("check_pending_fills: rollback after the failure above also failed", exc_info=True)
    return filled


# E205: one "cancel failed" alert per order per window (EXPIRE_CANCEL_FAIL_ALERT_S, default 900 s, 0 = alert every pass as before).
_cancel_fail_alerted: dict = {}


def _cancel_fail_alert_due(dhan_order_id, *, now=None) -> bool:
    """True when a cancel-failed alert for this Dhan order should be sent now, and records it. Never raises (a bug here must not
    swallow the cancel-failed handling): on any error the alert is sent."""
    try:
        import time as _t
        window = _wl_env_float("EXPIRE_CANCEL_FAIL_ALERT_S", 900.0)
        if window <= 0:
            return True
        t = _t.monotonic() if now is None else now
        key = str(dhan_order_id)
        last = _cancel_fail_alerted.get(key)
        if last is not None and 0 <= t - last < window:
            return False
        if len(_cancel_fail_alerted) > 500:
            for k in [k for k, v in _cancel_fail_alerted.items() if t - v >= window]:
                _cancel_fail_alerted.pop(k, None)
        _cancel_fail_alerted[key] = t
        return True
    except Exception:  # noqa: BLE001
        return True


# E200: Dhan order statuses after which nothing more can fill. Anything else seen right after a cancel means the cancel is still propagating.
_CANCEL_TERMINAL_STATUSES = frozenset({"REJECTED", "CANCELLED", "CANCELED", "EXPIRED", "TRADED"})


async def expire_stale_orders(db: Session, mode: str) -> int:
    """Expire PLACED entry orders whose ENTRY_VALIDITY_MINUTES window has
    closed unfilled (config.ENTRY_NO_CHASE — no chase, re-evaluate next
    cycle).

    BUG FIX (2026-09-01): for REAL this used to just flip the LOCAL status
    to EXPIRED and stop there. ENTRY_VALIDITY_MINUTES (15m) is a
    Stockky-side "cancel-and-reassess" window — it has nothing to do with
    the order's actual validity at Dhan (dhan_client.place_order defaults
    to validity="DAY"), so the real limit order was left resting live at
    the exchange for the rest of the trading day. The moment this function
    marked it EXPIRED, reconcile_real_orders() — which only ever looks at
    orders still status=="PLACED" — would stop checking it forever. If
    that resting order filled later in the day, real shares would be
    bought with real money and Stockky would never find out: no position
    opened, no cash debited, no notification, invisible everywhere in the
    app. Same policy as the manual /orders/{mode}/{id}/cancel route and
    dhan_client's own docstring (cancelling is never gated by armed state):
    tell Dhan first, only mark EXPIRED locally once Dhan confirms there's
    nothing left resting. If the cancel call itself fails — which can
    legitimately mean "it already filled" or "it was already
    cancelled/rejected" — don't guess either way; leave the order PLACED
    so reconcile_real_orders() resolves it against Dhan's own order book
    next cycle instead of this function silently declaring it dead.
    """
    now   = datetime.now(timezone.utc)
    stale = (
        db.query(models.TradeOrder)
        .filter(
            models.TradeOrder.mode        == mode,
            # "PARTIAL" (Dhan PART_TRADED, reconcile.py) included alongside
            # "PLACED": a partially-filled entry order still has a resting
            # remainder at Dhan past ENTRY_VALIDITY_MINUTES just like a
            # fully-unfilled one does, and needs the same cancel-the-rest
            # treatment — the shares that DID fill are already booked into
            # a position independently of this order-status transition.
            models.TradeOrder.status.in_(("PLACED", "PARTIAL")),
            models.TradeOrder.valid_until.isnot(None),
            models.TradeOrder.valid_until  < now,
        )
        .all()
    )
    expired = 0
    async def _expire_one(order) -> bool:
        """E203: one order's whole expire step, so a failure in it cannot abort the other orders or the cycle. True = expired."""
        # E202: a REAL order with no dhan_order_id is not proof that nothing was sent. The row is committed before the Dhan call
        # (evaluate_mode claims the symbol first), so a crash / lost reply / failed commit between the call and record_real_order_sent
        # leaves exactly this shape while the BUY may be live at Dhan. The correlation tag (stk<order.id>) is derivable, so ask Dhan
        # before declaring the order dead and freeing the symbol - the same lookup evaluate_mode runs after a placement error.
        if mode == "REAL" and not order.dhan_order_id:
            try:
                _row, _book_ok = dhan_client.find_order_by_tag(db, f"stk{order.id}")
            except Exception:  # noqa: BLE001 - find_order_by_tag never raises; belt and braces
                _row, _book_ok = None, False
            _rid = str((_row or {}).get("orderId") or (_row or {}).get("order_id") or "") if _row is not None else ""
            if _row is not None and _rid:
                logger.critical(
                    "expire_stale_orders: %s order %s had no Dhan id but Dhan HAS it (%s) - adopting it, then cancelling as usual",
                    order.symbol, order.id, _rid,
                )
                record_real_order_sent(db, order, _rid)
                await notify_async(
                    f"⚠️ *Unrecorded BUY found at Dhan* - {order.symbol}\n"
                    f"Order {_rid} was live but never recorded here. Adopted it; cancelling it now (entry window closed)."
                )
            elif _row is not None or not _book_ok:
                logger.warning(
                    "expire_stale_orders: %s order %s has no Dhan id and Dhan could not confirm it is absent - leaving it open",
                    order.symbol, order.id,
                )
                return False

        if mode == "REAL" and order.dhan_order_id:
            try:
                dhan_client.cancel_order(db, is_armed=True, dhan_order_id=order.dhan_order_id)
            except Exception as e:
                logger.warning(
                    "expire_stale_orders: Dhan cancel failed for %s (order %s) — "
                    "leaving PLACED so reconcile can resolve it against Dhan: %s",
                    order.symbol, order.dhan_order_id, e,
                )
                # E205: the order stays PLACED and stays stale, so this branch runs again every cycle (and every self-heal read) until
                # reconcile or the operator settles it - one Telegram per pass for the same order. Alert once per window; the
                # warning above still logs every pass.
                if _cancel_fail_alert_due(order.dhan_order_id):
                    await notify_async(
                        f"⚠️ *Entry window closed but Dhan cancel failed* — {order.symbol}\n"
                        f"{str(e)[:300]}\n"
                        "Order left PLACED — reconcile will check next cycle in case it already filled."
                    )
                return False

            # BUG FIX (item 10): shares that fill between the last reconcile pass and
            # this cancel call are never seen by reconcile_real_orders — it only queries
            # PLACED/PARTIAL orders, and cycle_runner runs expire_stale_orders BEFORE
            # reconcile, so by the time reconcile runs the order is already EXPIRED and
            # invisible to it. The fix: after a successful cancel, read Dhan's current
            # book state for this order and book any fills that snuck in before the cancel
            # landed. This is the same "reconcile once after cancel" path the function's
            # own docstring describes as the missing piece.
            # E199: if this read or the booking fails, or Dhan shows fills but no price yet,
            # the order must NOT be marked EXPIRED below. reconcile_real_orders() only queries
            # PLACED/PARTIAL orders, so an EXPIRED label here hides a possible real fill from it
            # for good (and the symbol lock would be released under real shares). Leave the order
            # open instead and let reconcile resolve it against Dhan's book.
            fill_check_unresolved = None
            _quiet_unresolved = False
            # Commit this pass's pending changes first: record_real_fill() commits on success and
            # the rollback below on failure must only discard THIS order's half-done booking.
            db.commit()
            try:
                from execution.reconcile import _book_fill_delta  # lazy import avoids circular
                broker_rows = dhan_client.get_order_list(db) or []
                broker_row = next(
                    (r for r in broker_rows
                     if str(r.get("orderId") or r.get("order_id", "")) == str(order.dhan_order_id)),
                    None,
                )
                if broker_row is not None:
                    from execution.reconcile import _get  # same helper reconcile uses internally
                    filled_at_broker = int(_get(broker_row, "filledQty", "filled_qty", default=0) or 0)
                    fill_price_raw   = _get(broker_row, "averageTradedPrice", "average_traded_price", default=0.0)
                    fill_price       = float(fill_price_raw or 0.0)
                    already_booked   = int(order.filled_qty_so_far or 0)
                    delta            = filled_at_broker - already_booked
                    # E200: Dhan accepting the cancel request does not mean the order is dead yet - the exchange can still
                    # fill it for a moment. Any non-terminal status in the book right after the cancel means "not resolved".
                    broker_status = str(_get(broker_row, "orderStatus", "order_status", default="") or "").upper()
                    still_live = bool(broker_status) and broker_status not in _CANCEL_TERMINAL_STATUSES
                    if delta > 0 and fill_price > 0:
                        logger.info(
                            "expire_stale_orders: %d shares of %s filled before cancel landed "                            "(total filled %d, previously booked %d) — booking now at ₹%.2f",
                            delta, order.symbol, filled_at_broker, already_booked, fill_price,
                        )
                        # session110: pass the cumulative qty so a late fill that follows an
                        # earlier partial is booked at the increment's own price, not at the
                        # order's cumulative average (see reconcile._increment_price).
                        # is_partial=still_live keeps the order PARTIAL (visible to reconcile) while the broker still
                        # shows it live; record_real_fill would otherwise mark it FILLED and hide the rest of the fill.
                        await _book_fill_delta(db, order, fill_price, delta, is_partial=still_live,
                                               cumulative_qty=filled_at_broker)
                        await notify_async(
                            f"🟡 *Late fill on expired entry* — {order.symbol}\n"
                            f"{delta} shares @ ₹{fill_price:.2f} filled before stale-order cancel landed.\n"
                            "Position opened. Watching for exit signals."
                        )
                    elif delta > 0:
                        fill_check_unresolved = (
                            f"Dhan shows {filled_at_broker} filled but no average price yet"
                        )
                    if still_live and fill_check_unresolved is None:
                        # Expected and transient (cancel still propagating): log only, no alert; the next cycle / reconcile resolves it.
                        fill_check_unresolved = f"Dhan still shows the order as {broker_status} right after the cancel"
                        _quiet_unresolved = True
                else:
                    # E201: our order is not in the book that was just read (or the read returned an empty list, which get_order_list
                    # also returns for a success envelope with no data). That is "cannot tell", not "nothing filled" - the same rule
                    # reconcile_real_orders applies ("not visible yet - check again next cycle, never assume").
                    fill_check_unresolved = "order not visible in Dhan's order book right after the cancel"
                    _quiet_unresolved = True
            except Exception as _bfe:
                # Discard a half-done booking (filled_qty_so_far is bumped before the position
                # write) so reconcile still sees the full delta.
                try:
                    db.rollback()
                except Exception:
                    logger.debug("entry: ignored error (fail-open)", exc_info=True)
                fill_check_unresolved = str(_bfe)[:200]
            if fill_check_unresolved and _quiet_unresolved:
                logger.warning("expire_stale_orders: %s order left open for reconcile (no alert, transient): %s", order.symbol, fill_check_unresolved)
                return False
            if fill_check_unresolved:
                logger.warning(
                    "expire_stale_orders: post-cancel fill-check for %s unresolved — leaving the "
                    "order open for reconcile (not marking EXPIRED, lock kept): %s",
                    order.symbol, fill_check_unresolved,
                )
                await notify_async(
                    f"⚠️ *Entry window closed, fill check unresolved* — {order.symbol}\n"
                    f"{fill_check_unresolved}\n"
                    "Order left open — reconcile will book any shares that filled."
                )
                return False

        # A PARTIAL order still gets the SAME terminal "EXPIRED" order
        # status here — the order itself is done (no more shares coming,
        # remainder cancelled at Dhan above), and how many shares DID fill
        # already lives independently in order.filled_qty_so_far and the
        # TradePosition reconcile opened for them, not in this label.
        # E198: shares held are what decide this, not the status label. record_real_fill(is_partial=False) - used when the late fill is
        # seen with a terminal broker status - had set FILLED, which the old `status == "PARTIAL"` test read as "nothing filled": the
        # order was then overwritten with EXPIRED and the symbol lock released under real shares. Same for any order with
        # filled_qty_so_far > 0 whose status is still PLACED.
        _filled_so_far = int(order.filled_qty_so_far or 0)
        if order.status == "FILLED" and _filled_so_far >= int(order.qty or 0) > 0:
            # Completely filled (late, before the cancel landed): it is a FILLED order with a live position, not an expired one.
            # Keep the status and the lock (exit_engine releases it on close); nothing to retire.
            db.commit()
            return False
        was_partial = order.status == "PARTIAL" or _filled_so_far > 0
        order.status     = "EXPIRED"
        order.updated_at = now
        # AUDIT FIX (session60): only release the symbol claim if NOTHING
        # filled — a partial fill means real shares are already sitting in
        # a live TradePosition for this symbol, which still needs the lock
        # held until exit_engine closes it out. Releasing here in that case
        # would let position-stocks-service buy the same symbol while this
        # service still genuinely holds shares of it.
        # E511 (CI: test_e481_expire_commits_before_lock_release): the EXPIRED status and its event are written and COMMITTED before the lock is
        # released. release() rolls the session back when it fails, which used to throw away the status and the event with it (the order
        # looked live again, the cancelled Dhan order was retried next cycle, and the audit row was lost). A release that fails afterwards
        # no longer undoes the expiry: the order stays EXPIRED with its event and the failure is logged (the lock sweeper frees a stale lock).
        fill_note = f" {order.filled_qty_so_far}/{order.qty} had already filled." if was_partial else ""
        db.add(models.TradeOrderEvent(
            order_id=order.id, event_type="EXPIRED",
            detail=("Entry window closed partially filled — no chase for the rest." if was_partial
                    else "Entry window closed unfilled — no chase.") + fill_note + (
                " Dhan order cancelled." if mode == "REAL" and order.dhan_order_id else ""
            ),
        ))
        if mode == "REAL" and not was_partial:
            db.commit()   # nothing is pending in the session when the lock is released
            try:
                shared_symbol_lock.release(db, order.symbol)
            except Exception as _rel_err:  # noqa: BLE001 - the order is already EXPIRED and committed; do not undo or skip it
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    logger.debug("expire_stale_orders: rollback after a failed lock release also failed", exc_info=True)
                logger.error("expire_stale_orders: %s order %s is EXPIRED but its symbol lock was not released (%s) - the lock sweeper will free it",
                             order.symbol, order.id, _rel_err)
        return True

    for order in stale:
        _oid, _sym = order.id, order.symbol          # read before any rollback expires the instance
        try:
            if await _expire_one(order):
                expired += 1
                db.commit()      # E203: keep each finished order, so a later order's rollback cannot discard it
        except Exception:  # noqa: BLE001 - one bad order must not stop the rest (or abort the cycle before exits run)
            logger.exception("expire_stale_orders: %s order %s failed - skipped, will retry next cycle", _sym, _oid)
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                logger.debug("expire_stale_orders: rollback after the failure above also failed", exc_info=True)
    if expired:
        db.commit()
        log_action_behind(db, actor="system", action="ORDERS_EXPIRED", mode=mode,
                   detail=f"count={expired}")
    return expired


# ── Short-Term Trading Upgrade (2026-09-02) ─────────────────────────────────
# Stage 2 trigger pass: read active WatchlistEntry rows, check price hasn't
# run past entry_band_pct from catalyst_price, and — if still within band —
# insert a tagged TradeCandidate with watchlist_entry_id set so it flows into
# the EXISTING evaluate_mode pipeline (which already has ATR/resistance/volume/
# risk checks). This keeps one entry pipeline instead of two.

# ── group155 (A3/A4/A5 of the 2026-10-05 open-market log) ────────────────────
# The trigger pass below only ever rejected an UPWARD overrun of entry_band_pct, so a symbol that
# had FALLEN any amount since its catalyst was queued (KMSUGAR -20%, GLOTTIS -9.7%, BAJAJHCARE
# -9.7% in the log) sailed through as "within band", and Tier 3 (the raw momentum-movers list,
# which includes decliners) had no direction check at all because its baseline is the first live
# price (move 0.00% by design). Two cheap guards, both fail-open when the data is missing and both
# only decide whether a row is QUEUED (it stays active and is re-checked next cycle; the normal
# quality/MTF/risk gates downstream are untouched):
#   * adverse-move guard: pct_move below -WATCHLIST_MAX_DROP_PCT (default 3%) is not queued.
#   * Tier-3 direction guard: a volume_shock row is not queued while its day change versus the
#     previous close is below WATCHLIST_TIER3_MIN_DAY_CHANGE_PCT (default +1.0%).
# WATCHLIST_ADVERSE_GUARD=0 turns both off (old behaviour).
_ADVERSE_LOG_INTERVAL_S = 1800
_adverse_last_log: dict[tuple[str, str, str], float] = {}


def _wl_env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return v if v == v else default


def _wl_adverse_guard_on() -> bool:
    return ((os.getenv("WATCHLIST_ADVERSE_GUARD") or "").strip() or "1") not in ("0", "false", "False")


def _tick_day_change_pct(tick) -> Optional[float]:
    """Today's change in percent versus the previous close, or None when the tick has no usable previous close."""
    try:
        pc = getattr(tick, "prev_close", None)
        pc = float(pc) if pc is not None else 0.0
        px = float(tick.price)
    except (TypeError, ValueError):
        return None
    if pc <= 0 or px <= 0:
        return None
    return (px / pc - 1.0) * 100.0


# ── group157 (item 3 of the 2026-10-05 issue list): penny stocks and ETFs are not queued ─────────
# MASPTOP50, MAFANG (ETFs) and HARDWYN, JHS, UCOBANK (low-priced) were being queued, each one then
# cost a history fetch in evaluate_mode only to be rejected downstream (price floor / not a stock).
# Hold them back at the trigger pass instead. Same semantics as the other guards: the row stays
# active, nothing downstream changes, and WATCHLIST_ADVERSE_GUARD=0 turns this off with them.
#   * penny: live price below CANDIDATE_MIN_STOCK_PRICE (the same floor the candidate engine uses).
#   * ETF: symbol is in the built-in list / matches the name patterns / is in WATCHLIST_ETF_SYMBOLS.
# The ETF test is by NAME only (there is no instrument-type field on a watchlist row), so it is a
# heuristic: extend the list with WATCHLIST_ETF_SYMBOLS=SYM1,SYM2 when one slips through.
def _wl_is_etf_symbol(symbol: str) -> bool:
    """group379: the name test lives in watchlist_engine/symbol_filter.is_etf_symbol, shared with the candidate engine."""
    return _symbol_filter.is_etf_symbol(symbol)


def _watchlist_instrument_reason(symbol: str, price) -> Optional[str]:
    """Reason to hold back an ETF or a sub-floor-priced stock, else None. Never raises."""
    try:
        if _wl_is_etf_symbol(symbol):
            return "looks like an ETF (name match), not queued"
        floor = _wl_env_float("CANDIDATE_MIN_STOCK_PRICE", 20.0)
        px = float(price)
        if floor > 0 and 0 < px < floor:
            return f"price ₹{px:.2f} is below the ₹{floor:.0f} penny-stock floor"
    except Exception as exc:
        logger.warning("watchlist instrument guard failed for %s (queueing as before): %s: %s",
                       symbol, type(exc).__name__, exc)
    return None


# ── group158 (item 9): a row that has fallen far below its catalyst is retired, not re-checked for weeks ─
# group155 stopped such rows being queued, but they stayed "active" until expires_at (3x half-life,
# up to 36 days for "results"), so the log showed rows 4-45% below their catalyst polled every cycle for
# nothing. A fall deeper than WATCHLIST_EXPIRE_DROP_PCT (default 15%) means the catalyst thesis is
# gone: mark the row "expired" (missed_reason starts with ADVERSE_EXPIRE_PREFIX). Smaller falls are
# unchanged (not queued, stay active, can recover). watchlist.refresh_watchlist does not re-insert the
# same symbol+catalyst for WATCHLIST_DROP_COOLDOWN_HOURS (default 24) after this, otherwise the next
# source poll would re-add it with a fresh baseline at the lower price and the drop check would reset.
# Off with WATCHLIST_ADVERSE_GUARD=0 (with the other guards) or WATCHLIST_EXPIRE_DROP_PCT=0.
ADVERSE_EXPIRE_PREFIX = "adverse: "


def _watchlist_deep_drop_reason(pct_move: float) -> Optional[str]:
    """Reason text when pct_move is a fall deep enough to retire the row, else None. Never raises."""
    try:
        if not _wl_adverse_guard_on():
            return None
        limit = abs(_wl_env_float("WATCHLIST_EXPIRE_DROP_PCT", 0.15))
        if limit > 0 and pct_move < -limit:
            return f"fell {pct_move:.1%} below catalyst (retire limit -{limit:.1%})"
    except Exception as exc:
        logger.warning("watchlist deep-drop check failed (row kept as before): %s: %s", type(exc).__name__, exc)
    return None


def _wl_tier1_day_check_on() -> bool:
    return ((os.getenv("WATCHLIST_TIER1_MIN_DAY_CHANGE_PCT") or "").strip() or "0").lower() not in ("off", "none", "no", "false")


def _wl_require_prev_close_on() -> bool:
    return ((os.getenv("WATCHLIST_REQUIRE_PREV_CLOSE") or "").strip() or "1") not in ("0", "false", "False")


def _entry_quote_age_reason(tick, *, now=None) -> Optional[str]:
    """group290 (plan Phase A: entries refuse an old price): reason string when the tick an entry would be priced on is
    older than ENTRY_MAX_QUOTE_AGE_S (default 10 s, 0 = off), else None.

    tick.as_of is the price's real time (market_feed.feed honours market-data's age_s). A tick whose age could not be
    read (age_known False, or no datetime as_of) follows ENTRY_QUOTE_AGE_UNKNOWN: "refuse" (default since group388: an
    entry is never built on a price whose age nobody can state; the candidate is re-read once and held, like an old
    price) or "allow" (the behaviour before group388, the rollback switch). A tick stamped in the future counts as age 0. Never raises (None = no objection)."""
    try:
        limit = _wl_env_float("ENTRY_MAX_QUOTE_AGE_S", 10.0)
        if limit <= 0:
            return None
        src = getattr(tick, "source", None) or "?"
        as_of = getattr(tick, "as_of", None)
        if not (bool(getattr(tick, "age_known", True)) and isinstance(as_of, datetime)):
            if ((os.getenv("ENTRY_QUOTE_AGE_UNKNOWN") or "").strip().lower() or "refuse") != "allow":
                return f"price age unknown (source {src}, ENTRY_QUOTE_AGE_UNKNOWN=refuse)"
            return None
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        age = ((now or datetime.now(timezone.utc)) - as_of).total_seconds()
        if age > limit:
            return f"price from {src} is {age:.0f}s old (limit {limit:.0f}s)"
    except Exception:  # noqa: BLE001
        return None
    return None


def _hold_candidate_for_fresh_price(cand, *, now=None) -> bool:
    """group290: True while a candidate whose price is too old may stay queued instead of being consumed as a WAIT: for
    ENTRY_QUOTE_AGE_HOLD_MIN minutes after it was received (default 10, 0 = never hold). After that it is consumed, so a
    symbol that never gets a fresh price cannot sit in the queue all day. Never raises."""
    try:
        hold_min = _wl_env_float("ENTRY_QUOTE_AGE_HOLD_MIN", 10.0)
        got = getattr(cand, "received_at", None)
        if hold_min <= 0 or not isinstance(got, datetime):
            return False
        if got.tzinfo is None:
            got = got.replace(tzinfo=timezone.utc)
        return 0 <= ((now or datetime.now(timezone.utc)) - got).total_seconds() <= hold_min * 60.0
    except Exception:  # noqa: BLE001
        return False


async def _refetch_fresh_tick(symbol: str):
    """group290: one priority-lane re-read of a single symbol for the entry age check. None on any failure (the caller
    keeps judging the tick it already has)."""
    try:
        got = await get_quotes([symbol], priority=True)
        return (got or {}).get(symbol)
    except Exception as e:  # noqa: BLE001
        logger.debug("entry: fresh re-read of %s failed: %s: %s", symbol, type(e).__name__, e)
        return None


def _watchlist_tick_age_reason(tick) -> Optional[str]:
    """group278 (plan Phase A: every price carries source + as_of, and entries refuse an old one): reason string when
    the tick is older than WATCHLIST_MAX_TICK_AGE_S (default 30 s, 0 = off), else None. A tick without a usable
    as_of never blocks. A last-good copy served while the feed is down keeps its ORIGINAL as_of, so it is caught
    here. Never raises."""
    try:
        limit = _wl_env_float("WATCHLIST_MAX_TICK_AGE_S", 30.0)
        as_of = getattr(tick, "as_of", None)
        if limit <= 0 or as_of is None:
            return None
        from datetime import datetime, timezone
        if not isinstance(as_of, datetime):
            return None
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - as_of).total_seconds()
        if age > limit:
            src = getattr(tick, "source", None) or "?"
            return f"price from {src} is {age:.0f}s old (limit {limit:.0f}s) - re-checked next cycle"
    except Exception:
        return None
    return None


def _wl_env_on(name: str, default: str = "1") -> bool:
    return ((os.getenv(name) or "").strip().lower() or default) not in ("0", "false", "no", "off")


def _watchlist_stale_price_reason(tick, *, baseline: bool) -> Optional[str]:
    """group360 (14 Oct log item 10: GERMAN queued at `move=0.00%`): reason string when the price the trigger pass is about
    to act on is not a live price, else None. Runs BEFORE the row's baseline (catalyst_price) is stored, because the
    age check inside _watchlist_adverse_reason came after it: an old last-good copy (the stale-allowed quote mode serves ticks up to
    FEED_LEFTOVER_STALE_S old) or a tick of unknown age could become the row's baseline, the same price then made
    `pct_move` exactly 0.00%, and a Tier-3 row was queued in the same cycle on a price nobody had seen move.

    Checks (WATCHLIST_STALE_PRICE_GATE=0 turns all of them off):
      * baseline=True and the tick is older than WATCHLIST_MAX_TICK_AGE_S (for an existing baseline the same limit is
        still applied afterwards by _watchlist_adverse_reason, unchanged);
      * baseline=True and the tick's age is unknown (age_known False: `as_of` is only when WE received it) or the tick is a
        `stale_last_good(...)` copy: the row waits for a tick of known, fresh age (WATCHLIST_BASELINE_AGE_UNKNOWN=allow
        accepts unknown-age baselines again);
      * the feed reports volume 0 for the day and the price is the previous close (or the previous close is unknown): the
        stock has not traded today, so the price is yesterday's (WATCHLIST_NO_TRADE_HOLD=0 turns this one off).
    A tick with no information (volume None, no age) never blocks except for the baseline rule. Never raises."""
    try:
        if not _wl_env_on("WATCHLIST_STALE_PRICE_GATE"):
            return None
        src = str(getattr(tick, "source", None) or "?")
        if baseline:
            if src.startswith("stale_last_good"):
                return f"baseline price is a stale last-good copy ({src}) - waits for a live price"
            if (not bool(getattr(tick, "age_known", True))
                    and ((os.getenv("WATCHLIST_BASELINE_AGE_UNKNOWN") or "").strip().lower() or "refuse") != "allow"):
                return f"baseline price age unknown (source {src}) - waits for a price with a known age"
            _old = _watchlist_tick_age_reason(tick)
            if _old:
                return _old
        if _wl_env_on("WATCHLIST_NO_TRADE_HOLD"):
            vol = getattr(tick, "volume", None)
            if vol is not None and float(vol) <= 0:
                chg = _tick_day_change_pct(tick)
                if chg is None or abs(chg) < 0.005:
                    return "no trades today (volume 0): the price is the previous close"
    except Exception:  # noqa: BLE001 - a guard bug must never stop the trigger pass
        return None
    return None


def _own_spread_ceiling(symbol, constant: float) -> float:
    """E285 round 114: the spread ceiling (%) for this stock: its own (entry_engine/own_spread, from the spread Position Stocks records, within +-50 % of `constant`) once it has
    5 usable recorded days, else `constant`. A 0 constant (gate off) stays off. Never raises, never waits."""
    try:
        if constant <= 0:
            return constant
        from entry_engine import own_spread
        note = own_spread.ceiling_pct(symbol, constant)
        return float(note["value"]) if note and note.get("source") != "constant" and note.get("value") else constant
    except Exception as e:  # noqa: BLE001
        logger.debug("depth check %s: own spread ceiling unavailable (constant): %s", symbol, e)
        return constant


def _watchlist_depth_reason(tick) -> Optional[str]:
    """group277: reason string when the tick's depth says the stock is too expensive to trade, else None. Never raises."""
    try:
        max_spread = _wl_env_float("WATCHLIST_MAX_SPREAD_PCT", 0.5)
        spread = getattr(tick, "spread_pct", None)
        if max_spread > 0 and spread is not None:
            max_spread = _own_spread_ceiling(getattr(tick, "symbol", None), max_spread)     # E285 round 114: the stock's own, within +-50 % of the fixed one
        if max_spread > 0 and spread is not None and float(spread) > max_spread:
            return f"bid-ask spread {float(spread):.2f}% is above the limit {max_spread:.2f}%"
        min_book = _wl_env_float("WATCHLIST_MIN_BOOK_VALUE", 0.0)
        book = getattr(tick, "book_value_5", None)
        if min_book > 0 and book is not None and float(book) < min_book:
            return f"best-5 book holds Rs{float(book):,.0f} (need >= Rs{min_book:,.0f})"
    except Exception:
        return None
    return None


def _watchlist_adverse_reason(row, pct_move: float, tick, baseline_just_set: bool = False) -> Optional[str]:
    """Return a short reason when this row must NOT be queued this cycle, else None. Never raises.

    group230 (log review item 5): a Tier 2/3 row whose tick carries no previous close was queued blind - its
    "move" was 0.00% because the baseline had just been set from that same tick, and the day change that the
    Tier-3 check needs was None, which let it through. Tier 3 with an unknown day change, and a Tier 2 row whose
    baseline was set from this very tick (`baseline_just_set`) with an unknown day change, now stay active and
    are re-checked next cycle, when the previous close is usually known. WATCHLIST_REQUIRE_PREV_CLOSE=0 restores
    the old behaviour."""
    try:
        if not _wl_adverse_guard_on():
            return None
        if (_wl_require_prev_close_on() and getattr(row, "source_tier", None) in (2, 3)
                and (getattr(row, "source_tier", None) == 3 or baseline_just_set)
                and _tick_day_change_pct(tick) is None):
            return "no previous close on the tick (day change unknown) - re-checked next cycle"
        _inst = _watchlist_instrument_reason(getattr(row, "symbol", ""), getattr(tick, "price", 0))
        if _inst:
            return _inst
        # group231 (log review item 5): Tier 1 (a real catalyst) queued ABCAPITAL 2.33% below its catalyst price
        # while 47 rows were skipped for the 3% drop. Tier 1 now uses a tighter drop limit
        # (WATCHLIST_TIER1_MAX_DROP_PCT, default 1.5%, 0 = fall back to WATCHLIST_MAX_DROP_PCT) and must not be down
        # on the day (WATCHLIST_TIER1_MIN_DAY_CHANGE_PCT, default 0.0; "off" = no day check). An UNKNOWN day change
        # still passes for Tier 1 (the catalyst price is the baseline there). Tier 2/3 keep the old 3% limit.
        max_drop = abs(_wl_env_float("WATCHLIST_MAX_DROP_PCT", 0.03))
        if getattr(row, "source_tier", None) == 1:
            _t1_drop = abs(_wl_env_float("WATCHLIST_TIER1_MAX_DROP_PCT", 0.015))
            if _t1_drop > 0:
                max_drop = _t1_drop
        if max_drop > 0 and pct_move < -max_drop:
            return f"price is {pct_move:.1%} below catalyst (limit -{max_drop:.1%})"
        # group276 (2026-10-09 TARIL bought 292.05 against catalyst 280.80 = +4.0%, now 282.75; BLUESTONE
        # +4.2% above its catalyst, flat): the trigger only guarded falls. A row already up more than
        # WATCHLIST_MAX_CHASE_PCT (default 2%) above its catalyst price is not queued (the row stays active and
        # is queued when the price comes back inside the limit). 0 / "off" = no chase limit (old behaviour).
        _chase = _wl_env_float("WATCHLIST_MAX_CHASE_PCT", 0.02)
        if _chase > 0 and pct_move > _chase:
            return f"price is {pct_move:.1%} above catalyst (chase limit +{_chase:.1%}) - waits for a pullback"
        # group277 (2026-10-09 plan, Phase C3/D): Dhan's 5-level depth now rides on the tick (spread_pct,
        # book_value_5). A wide spread or a thin book means the round trip loses more to slippage than a 1.2-1.4%
        # target pays. Unknown depth (no Dhan quote, or a source without depth) never blocks.
        # WATCHLIST_MAX_SPREAD_PCT (default 0.5, 0 = off), WATCHLIST_MIN_BOOK_VALUE (Rs, default 0 = off).
        _depth = _watchlist_depth_reason(tick)
        if _depth:
            return _depth
        _age = _watchlist_tick_age_reason(tick)
        if _age:
            return _age
        if getattr(row, "source_tier", None) == 1 and _wl_tier1_day_check_on():
            _t1_min = _wl_env_float("WATCHLIST_TIER1_MIN_DAY_CHANGE_PCT", 0.0)
            _t1_chg = _tick_day_change_pct(tick)
            if _t1_chg is not None and _t1_chg < _t1_min:
                return f"tier 1 stock is {_t1_chg:+.2f}% on the day (need >= {_t1_min:+.2f}%)"
        if getattr(row, "source_tier", None) == 3:
            min_chg = _wl_env_float("WATCHLIST_TIER3_MIN_DAY_CHANGE_PCT", 1.0)
            day_chg = _tick_day_change_pct(tick)
            if day_chg is not None and day_chg < min_chg:
                return f"volume-shock stock is {day_chg:+.2f}% on the day (need >= {min_chg:+.2f}%)"
    except Exception as exc:  # a guard bug must never stop the trigger pass
        logger.warning("watchlist adverse guard failed for %s (queueing as before): %s: %s",
                       getattr(row, "symbol", "?"), type(exc).__name__, exc)
    return None


def _log_adverse_once(mode: str, row, reason: str) -> None:
    import time as _t
    key = (mode, row.symbol, "adverse")
    now_m = _t.monotonic()
    if now_m - _adverse_last_log.get(key, -1e12) >= _ADVERSE_LOG_INTERVAL_S:
        _adverse_last_log[key] = now_m
        logger.info("watchlist trigger[%s/%s]: SKIPPED (not queued, stays active) — catalyst=%s tier=%s %s",
                    mode, row.symbol, row.catalyst_type, row.source_tier, reason)


# ── group169 (item 5, rest): penny / ETF rows are retired instead of re-polled, and the per-row INFO lines ─
# are folded into one summary line per cycle ─────────────────────────────────────────────────────────────
# group157 kept penny/ETF rows "active", so every cycle priced them again and logged one SKIPPED line per row;
# the 30-minute throttle is in memory and per row, so after a boot (and again every 30 minutes) ALL of them
# logged in the same cycle (about 450 INFO lines). Now: an ETF name or a live price below the penny floor
# retires the row (status "expired", missed_reason starts with INSTRUMENT_EXPIRE_PREFIX). refresh_watchlist
# does not re-add that symbol+catalyst for WATCHLIST_DROP_COOLDOWN_HOURS (default 24) and never inserts
# ETF names at all. WATCHLIST_INSTRUMENT_RETIRE=0 restores group157 (held back, stays active).
# The per-row lines (SKIPPED / EXPIRED) are now ONE INFO line per cycle with the first few names; the
# per-row line is DEBUG. Row state, tally keys and queueing are unchanged.
INSTRUMENT_EXPIRE_PREFIX = "instrument: "
_SUMMARY_MAX_NAMES = 8


def _wl_instrument_retire_on() -> bool:
    return _wl_adverse_guard_on() and (
        (os.getenv("WATCHLIST_INSTRUMENT_RETIRE") or "").strip() or "1") not in ("0", "false", "False")


def _wl_skip_held_on() -> bool:
    """group296: ENTRY_WATCHLIST_SKIP_HELD (default on; 0/false/no/off = old behaviour of queueing held symbols)."""
    return ((os.getenv("ENTRY_WATCHLIST_SKIP_HELD") or "").strip().lower() or "1") not in ("0", "false", "no", "off")


def _held_symbols_for_trigger(db, mode: str) -> set:
    """group296: symbols the watchlist trigger must not queue again: held (incl. exit in flight, same set as the risk
    engine's no-pyramiding check) while pyramiding is off for the mode. Empty when pyramiding is allowed, the switch is
    off, or anything fails (the risk engine still rejects a second buy, so failing open only costs the old churn)."""
    try:
        if not _wl_skip_held_on():
            return set()
        risk = db.query(models.TradeRiskConfig).filter_by(mode=mode).first()
        if risk is not None and risk.allow_pyramiding:
            return set()
        return {p.symbol for p in held_exposure_positions(db, mode)}
    except Exception as e:  # noqa: BLE001
        logger.warning("watchlist trigger[%s]: held-symbol lookup failed (%s) - not skipping held symbols this pass", mode, e)
        return set()


def _adverse_should_log(mode: str, row) -> bool:
    """Same 30-minute per-row throttle as _log_adverse_once, without logging."""
    import time as _t
    key = (mode, row.symbol, "adverse")
    now_m = _t.monotonic()
    if now_m - _adverse_last_log.get(key, -1e12) >= _ADVERSE_LOG_INTERVAL_S:
        _adverse_last_log[key] = now_m
        return True
    return False


def _log_watchlist_summary(mode: str, verb: str, note: str, items: list) -> None:
    """One INFO line for a whole batch of rows: the first few 'SYMBOL [tier N] reason' items plus a count.
    The full per-row lines go to DEBUG. Never raises."""
    if not items:
        return
    try:
        for it in items:
            logger.debug("watchlist trigger[%s/%s]: %s — %s", mode, it[0], verb, it[1])
        shown = "; ".join(f"{sym} ({reason})" for sym, reason in items[:_SUMMARY_MAX_NAMES])
        more = len(items) - _SUMMARY_MAX_NAMES
        logger.info("watchlist trigger[%s]: %s %d row(s) %s — %s%s", mode, verb, len(items), note, shown,
                    f"; +{more} more (DEBUG logs list them all)" if more > 0 else "")
    except Exception:  # logging must never stop the trigger pass
        logger.debug("entry: ignored error (fail-open)", exc_info=True)


# ── group344 (item 6 of the 13 Oct review): park rows that are price-blocked ───────────────────────────────────────
# About 566 active rows were skipped every cycle for "x% below catalyst" and each one kept its symbol in the bulk quote list
# (~680 symbols per cycle). A row skipped for a price reason (below / above its catalyst by more than the limit) is now parked for
# WATCHLIST_PARK_S seconds (default 300, 0 = off): it stays "active" in the database but is not priced or re-checked until the park
# ends, so it can still recover, just not every cycle. Rows skipped for any other reason (no previous close yet, depth) are never parked.
_wl_parked: dict = {}      # row id -> monotonic time the park ends


def _wl_park_s() -> float:
    return _wl_env_float("WATCHLIST_PARK_S", 300.0)


def _wl_requeue_s() -> float:
    """group345 (13 Oct log: the same ~20 watchlist symbols - CNL, TRENT, NAUKRI, BEL ... - were queued again every cycle after the entry
    engine consumed and rejected them): a row that was just queued is not queued again for this long. 0 = off."""
    return _wl_env_float("WATCHLIST_REQUEUE_COOLDOWN_S", 300.0)


def _wl_is_parkable(reason: Optional[str]) -> bool:
    r = str(reason or "")
    return "below catalyst" in r or "above catalyst" in r


def _wl_park(row_id, now_mono: float, secs: Optional[float] = None) -> None:
    secs = _wl_park_s() if secs is None else secs
    if secs > 0 and row_id is not None:
        if len(_wl_parked) > 5000:
            _wl_parked.clear()
        _wl_parked[row_id] = now_mono + secs


def _wl_is_parked(row_id, now_mono: float) -> bool:
    until = _wl_parked.get(row_id)
    if until is None:
        return False
    if now_mono >= until:
        _wl_parked.pop(row_id, None)
        return False
    return True


_LATE_CUTOFF_LOGGED: dict = {}     # round 620: (who, mode) -> IST date of the last "late cut-off" line (one INFO line per mode per day)


def _wl_late_cutoff_hold(mode: str, now: Optional[datetime] = None, who: str = "watchlist trigger", note: str = "rows stay active and are not queued today") -> Optional[str]:
    """Round 620 (E645): the watchlist trigger used to keep QUEUEING rows after ENTRY_LAST_TIME_IST (14:00 IST). Your 18 Nov log (14:03 IST)
    shows 28 `watchlist trigger[REAL/...]: QUEUED` lines and the entry engine sizing each one (`intraday width cap`), every one then
    refused by gate 4d `late_day` (calendar_gate.late_entry_block_reason). No order went out, but each cycle paid for quotes, candidate
    and decision rows and printed QUEUED lines that read like trades about to happen. The trigger now follows the same cut-off: once it
    has passed, no row is priced or queued (rows stay active; nothing is expired or missed). Blank ENTRY_LAST_TIME_IST = no cut-off,
    same as the gate. Round 621 (E646): the calendar cut-offs (CALENDAR_EXPIRY / PRE_HOLIDAY / FRIDAY_ENTRY_CUTOFF_IST, gate 4d `calendar`) hold the trigger the same way. Returns the reason text or None. Never raises (an error means 'not late', the gate still decides)."""
    try:
        why = calendar_gate.late_entry_block_reason(now) or calendar_gate.entry_block_reason(now)     # round 621: + expiry / pre-holiday / Friday cut-offs
        if not why:
            return None
        from tz_utils import ist_now as _ist_now
        day = _ist_now(now).date()
        if _LATE_CUTOFF_LOGGED.get((who, mode)) != day:
            _LATE_CUTOFF_LOGGED[(who, mode)] = day
            logger.info("%s[%s]: HELD — %s; %s", who, mode, why, note)
        return why
    except Exception:  # noqa: BLE001
        return None


async def evaluate_watchlist_entries(db: Session, mode: str) -> dict:
    """
    Trigger pass over active WatchlistEntry rows.

    For each entry:
      - Skip if already tracked in TradeCandidate (unconsumed, same mode+symbol).
      - Fetch current price.
      - If catalyst_price == 0.0: set it from the current tick.
          Tier 3 rows: skip to next cycle (price just established, band-check
          next time — by design). Tier 1/2 rows: fall through immediately
          (price was missing at api-gateway ingest, not a deliberate sentinel).
      - If price has moved more than entry_band_pct above catalyst_price → mark
        "missed" and skip (the stock already ran, don't chase).
      - Otherwise insert a TradeCandidate tagged with this watchlist_entry_id
        (decision_label="BUY NOW", source_tab="watchlist") so evaluate_mode
        picks it up in the same or next cycle.

    Returns a tally dict for logs / dashboard.
    """
    if _wl_late_cutoff_hold(mode):       # round 620: past ENTRY_LAST_TIME_IST nothing can be bought, so nothing is queued
        return {"watchlist_checked": 0, "band_ok": 0, "missed": 0, "queued": 0, "adverse": 0, "late_cutoff": 1}

    active = (
        db.query(models.WatchlistEntry)
        .filter_by(mode=mode, status="active")
        .all()
    )
    if not active:
        return {"watchlist_checked": 0, "band_ok": 0, "missed": 0, "queued": 0, "adverse": 0}

    # group164 (item 5): index names (NIFTY, BANKNIFTY, SENSEX ...) are retired (their "catalyst price" is an
    # index level), and each remaining symbol is decided by ONE row per cycle (see watchlist_engine/symbol_filter).
    extra_tally: dict = {}
    if _symbol_filter.index_filter_on():
        _idx_rows = [r for r in active if _symbol_filter.is_index_symbol(r.symbol)]
        if _idx_rows:
            _now_idx = datetime.now(timezone.utc)
            for r in _idx_rows:
                r.status = "expired"
                r.missed_reason = "index: index name, not a tradable stock"
                r.updated_at = _now_idx
            db.commit()
            active = [r for r in active if r not in _idx_rows]
            extra_tally["index_expired"] = len(_idx_rows)
    # group169: ETF names are retired before any price lookup (their name alone decides it).
    if active and _wl_instrument_retire_on():
        _etf_rows = [r for r in active if _wl_is_etf_symbol(r.symbol)]
        if _etf_rows:
            _now_etf = datetime.now(timezone.utc)
            for r in _etf_rows:
                r.status = "expired"
                r.missed_reason = f"{INSTRUMENT_EXPIRE_PREFIX}looks like an ETF (name match), not a stock"[:255]
                r.updated_at = _now_etf
            db.commit()
            _etf_ids = {id(r) for r in _etf_rows}
            active = [r for r in active if id(r) not in _etf_ids]
            extra_tally["instrument_expired"] = len(_etf_rows)
            _log_watchlist_summary(mode, "EXPIRED", "(ETF names, retired)", [(r.symbol, "ETF name") for r in _etf_rows])
    if active and _symbol_filter.one_row_per_symbol_on():
        active, _dups = _symbol_filter.split_primary_rows(active)
        if _dups:
            extra_tally["duplicates"] = len(_dups)
    if not active:
        return {"watchlist_checked": 0, "band_ok": 0, "missed": 0, "queued": 0, "adverse": 0, **extra_tally}

    # group344: rows parked for a price reason are neither priced nor re-checked until their park ends.
    import time as _tm_park
    _now_park = _tm_park.monotonic()
    _parked_n = 0
    if _wl_park_s() > 0 or _wl_requeue_s() > 0:
        _live = [r for r in active if not _wl_is_parked(r.id, _now_park)]
        _parked_n = len(active) - len(_live)
        active = _live
        if _parked_n:
            extra_tally["parked"] = _parked_n
        if not active:
            return {"watchlist_checked": 0, "band_ok": 0, "missed": 0, "queued": 0, "adverse": 0, **extra_tally}

    symbols = list({row.symbol for row in active})
    # group249: this trigger only QUEUES a candidate (the entry engine re-prices before any order), so a symbol bulk could
    # not price may reuse its last tick for up to FEED_LEFTOVER_STALE_S instead of costing a per-symbol lookup.
    ticks = await get_quotes(symbols, allow_stale=True)

    already_queued_symbols = {
        c.symbol
        for c in db.query(models.TradeCandidate)
        .filter_by(mode=mode, consumed=False)
        .filter(models.TradeCandidate.watchlist_entry_id.isnot(None))
        .all()
    }

    band_ok = missed = queued = adverse = 0
    now = datetime.now(timezone.utc)
    _held_syms = _held_symbols_for_trigger(db, mode)     # group296
    _held: list = []      # group169: rows held back this cycle (logged as one summary line)
    _retired: list = []   # group169: rows retired this cycle (logged as one summary line)

    for row in active:
        tick = ticks.get(row.symbol)
        if tick is None:
            continue  # no price — skip this cycle, try again next

        price = tick.price

        # BUG FIX (this session): a live tick with price <= 0 (bad/stale feed
        # data — the same condition _entry_drift_ok elsewhere in this file
        # already guards against) used to fall straight through into the
        # catalyst_price==0.0 branch below, which would set catalyst_price to
        # this same non-positive price and then divide by it two lines later
        # (`pct_move = (price - row.catalyst_price) / row.catalyst_price`),
        # raising ZeroDivisionError for price==0.0. That's uncaught inside
        # this per-row loop, so it aborted evaluation of every OTHER active
        # watchlist row for the rest of this cycle too, not just this one bad
        # symbol — cycle_runner's outer try/except only stops it from
        # crashing the whole trading cycle, it doesn't stop the collateral
        # skip of unrelated rows. Skip just this row this cycle, same as the
        # `tick is None` case above, and try again next cycle.
        if price <= 0:
            continue

        # group169: a price under the penny floor retires the row (group157 only held it back, so it was
        # re-priced and logged every cycle). Fails open: any error keeps the old hold-back path.
        if _wl_instrument_retire_on():
            _pen = _watchlist_instrument_reason(row.symbol, price)
            if _pen:
                row.status = "expired"
                row.missed_reason = f"{INSTRUMENT_EXPIRE_PREFIX}{_pen}"[:255]
                row.updated_at = now
                db.commit()
                adverse += 1
                extra_tally["instrument_expired"] = extra_tally.get("instrument_expired", 0) + 1
                _retired.append((row.symbol, _pen))
                continue

        # catalyst_price == 0.0 means the price was not known at insert time.
        # Two distinct cases:
        #   Tier 3 (volume_shock): sources.py intentionally sets catalyst_price=None
        #     (stored as 0.0) — the catalyst IS the volume event, so the right
        #     baseline is the first price we actually see. Skip this cycle so
        #     the NEXT cycle's band-check is anchored to a real observation, not
        #     the same tick that just triggered discovery. This was the original
        #     design and is correct.
        #   Tier 1 / Tier 2: catalyst_price SHOULD have come from the api-gateway
        #     ("price" / "close" / "cmp" fields in sources.py). If it arrived as
        #     0.0 it means those fields were missing/null in the upstream payload
        #     (e.g. GROWW, MCX, HONASA, GLAXO, BEML, NCC in the 2026-09-04 audit).
        #     In this case we still set the price now, but there is no reason to
        #     skip — the entry is fully known, we just lacked the price at ingest.
        #     Fall through to the band-check immediately so these rows don't sit
        #     NEVER TOUCHED until the next cycle (which may not come until the
        #     next market session for intraday-created entries).
        # group360: not a live price (old / unknown-age baseline, or a stock with no trade today): hold the row this cycle
        # BEFORE its baseline is stored from that price.
        _stale = _watchlist_stale_price_reason(tick, baseline=(row.catalyst_price == 0.0))
        if _stale:
            extra_tally["stale_price"] = extra_tally.get("stale_price", 0) + 1
            if _adverse_should_log(mode, row):
                _held.append((row.symbol, f"catalyst={row.catalyst_type} tier={row.source_tier} {_stale}"))
            continue

        _baseline_just_set = False
        if row.catalyst_price == 0.0:
            _baseline_just_set = True
            row.catalyst_price = price
            row.catalyst_price_source = "live"  # AUDIT FIX (this session): this branch always sets it from a real tick fetched this cycle — see models.py's docstring
            row.updated_at = now
            db.commit()
            if row.source_tier == 3:
                # Tier 3 (volume_shock): catalyst_price was intentionally None at
                # insert — we just set the baseline. Originally this did `continue`
                # to wait for the NEXT cycle before band-checking. But AUTO_PILOT_
                # INTERVAL_SECONDS=180 means "next cycle" is up to 3 minutes away,
                # which is an eternity for a fast-moving volume-shock stock. Instead,
                # fall through immediately using the price we just set as the baseline
                # — pct_move will be 0.0 (price == catalyst_price), so the band check
                # trivially passes and we queue a candidate in this same cycle.
                # This halves the latency from discovery to candidate for Tier-3 rows.
                pass  # fall through to band-check below

        pct_move = (price - row.catalyst_price) / row.catalyst_price

        if pct_move > row.entry_band_pct:
            # Price has run past the entry band — the catalyst edge is gone.
            row.status = "missed"
            row.missed_reason = (
                f"price moved {pct_move:.1%} from catalyst ₹{row.catalyst_price:.2f} "
                f"(band was {row.entry_band_pct:.1%})"
            )
            row.updated_at = now
            db.commit()
            missed += 1
            logger.info(
                "watchlist trigger[%s/%s]: MISSED — %s",
                mode, row.symbol, row.missed_reason,
            )
            continue

        # group158: a deep fall retires the row (see ADVERSE_EXPIRE_PREFIX above).
        _deep = _watchlist_deep_drop_reason(pct_move)
        if _deep:
            row.status = "expired"
            row.missed_reason = (f"{ADVERSE_EXPIRE_PREFIX}{_deep} (catalyst ₹{row.catalyst_price:.2f}, "
                                 f"now ₹{price:.2f})")[:255]
            row.updated_at = now
            db.commit()
            adverse += 1
            _retired.append((row.symbol, row.missed_reason))
            continue

        # group155: do not queue a stock that has fallen away from its catalyst, or a Tier-3
        # volume-shock stock that is not up on the day. The row stays active (re-checked next cycle).
        _adv = _watchlist_adverse_reason(row, pct_move, tick, _baseline_just_set)
        if _adv:
            adverse += 1
            if _wl_is_parkable(_adv):
                _wl_park(row.id, _now_park)       # group344
            if _adverse_should_log(mode, row):
                _held.append((row.symbol, f"catalyst={row.catalyst_type} tier={row.source_tier} {_adv}"))
            continue

        band_ok += 1

        # Already has an unconsumed watchlist-sourced candidate waiting — skip.
        if row.symbol in already_queued_symbols:
            continue

        # group296: already held (pyramiding off): queueing it only makes the entry engine reject it as no_pyramiding
        # every cycle. The row stays active; it can queue once the position is closed.
        if row.symbol in _held_syms:
            extra_tally["held_skipped"] = extra_tally.get("held_skipped", 0) + 1
            if _adverse_should_log(mode, row):
                _held.append((row.symbol, f"catalyst={row.catalyst_type} tier={row.source_tier} already held"))
            continue

        # Within band and not yet queued — insert a tagged TradeCandidate.
        # Stamp updated_at so monitoring queries can distinguish "evaluated
        # and queued" from genuinely never-touched rows.
        row.updated_at = now
        cand = models.TradeCandidate(
            mode=mode,
            symbol=row.symbol,
            source_tab="watchlist",
            decision_label="BUY NOW",
            conviction_score=row.conviction_score,
            signal_price=price,
            raw_payload=None,
            consumed=False,
            watchlist_entry_id=row.id,
        )
        db.add(cand)
        already_queued_symbols.add(row.symbol)
        queued += 1
        _wl_park(row.id, _now_park, secs=_wl_requeue_s())      # group345
        logger.info(
            "watchlist trigger[%s/%s]: QUEUED — catalyst=%s tier=%d "
            "catalyst_px=₹%.2f current_px=₹%.2f move=%.2f%%",
            mode, row.symbol, row.catalyst_type, row.source_tier,
            row.catalyst_price, price, pct_move * 100,
        )

    _log_watchlist_summary(mode, "EXPIRED", "(retired)", _retired)
    _log_watchlist_summary(mode, "SKIPPED", "(not queued, stay active)", _held)

    if queued:
        db.commit()

    return {
        "watchlist_checked": len(active),
        "band_ok": band_ok,
        "missed": missed,
        "queued": queued,
        "adverse": adverse,
        **extra_tally,
    }
