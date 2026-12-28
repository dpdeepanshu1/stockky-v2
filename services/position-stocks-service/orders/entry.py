"""
orders/entry.py — position entry logic.

Wires together: candidate → adaptive levels → capital sizing →
Dhan Super Order (or plain order fallback) → DB record.

Safety checks (in order):
  1. is_armed guard
  2. Max concurrent positions check
  3. Cross-service symbol lock
  4. Range/high-low hard gate — reject entries sitting at today's high
     (config.MAX_ENTRY_RANGE_POSITION) — see _range_gate_reject()
  4b. Price guard (2026-10-05) — reject a stale last tick, a live price more than
      config.ENTRY_MAX_SLIPPAGE_PCT above the signal price, or a stock already up
      more than config.MAX_DAY_GAIN_PCT on the day — see _price_guard_reject()
  5. Same-symbol re-entry guard — reject buying back a just-closed symbol
     within the cooldown unless price has genuinely pulled back
     (config.SYMBOL_REENTRY_COOLDOWN_MINUTES) — see _reentry_guard_reject()
  6. Capital reserve (also enforces daily loss kill switch)
  7. Dhan security_id resolution
  8. Quantity computation (position_value / current_ltp, min 1)
  9. FIRST_LIVE_ORDER_MIN_QTY_OVERRIDE → force qty=1 on first-ever order
     (group 218: otherwise the cost gate, orders/cost_gate.py, runs on the final quantity)
  10. Super Order placement (or plain MARKET fallback)
  11. DB record write
  12. Candidate log write
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

import config
import notifier
from control.kit import current_profile as _ms_current_profile
from capital import heat_gate, ledger, shared_order_budget, shared_symbol_lock
from execution import dhan_client
from models import ScalpCandidateLog, ScalpGateState, ScalpPosition
from orders import position_save, entry_stage_timer, candidate_log_writer, gate_policy, long_target, conviction, approve_first, entry_timing, gain_room, pullback_rearm, sizing, board_gate, calendar_gate, catalyst_gate, circuit_gate, cost_gate, depth_gate, entry_cap, flow_gate, gate_or, entry_pause, learned_stop, liquidity_gate, midday_size, opening_protect, penny_gate, order_flow, live_anchor, orb_shadow, manual_buy_window, rr_floor, setup_engine, setup_inputs, setup_live, gap_rank, gap_event, setup_stamp, slot_ladder, soft_gates, stopout_guard, structure_gate, structure_observation, tm_gate, trade_odds, vwap_gate
from orders.adaptive import AdaptiveLevels, compute as compute_levels, widen_to_atr_floor
from screening import intraday_eligibility, opening_gate, preopen, vix_gate
from screening.engine import Candidate
from screening.quality_gate import QualitySignal
from screening import trade_gates
from tz_utils import as_aware, ist_today_str

logger = logging.getLogger("position-stocks-entry")


def _range_gate_reject(symbol: str, current_ltp: float) -> Optional[str]:
    """Hard price/high-low-awareness gate (this session).

    screening/engine.py's range_mult and orders/adaptive.py's near-high
    adjustment both already know about today's intraday range, but they
    only ever SOFTEN a candidate (lower score, tighter target) — nothing
    actually stopped a buy from going through when the stock is sitting
    right at its high for the day, which is the exact "buy on the high
    point" pattern flagged this session. Reject outright when LTP is
    within the top (1 - MAX_ENTRY_RANGE_POSITION) of today's observed
    tick range, but only once there's enough real tick depth
    (MIN_TICKS_FOR_RANGE_GATE) to trust that range — thin/early-session
    data fails OPEN (never rejects), matching every other gate here.
    Returns a skip reason string, or None if the entry is allowed.
    """
    try:
        pos = _range_gate_pos(symbol, current_ltp)
        if pos is None:
            return None
        range_pos, day_low, day_high = pos
        if range_pos >= config.MAX_ENTRY_RANGE_POSITION:
            return (
                f"NEAR_DAY_HIGH:range_pos={range_pos:.2f} "
                f">= floor={config.MAX_ENTRY_RANGE_POSITION:.2f} "
                f"(day_low={day_low:.2f} day_high={day_high:.2f})"
            )
        return None
    except Exception as e:
        logger.debug("entry: range gate check failed for %s: %s", symbol, e)
        return None


def _range_gate_pos(symbol: str, current_ltp: float):
    """(range position 0..1, day low, day high) the near-day-high gate judges by, or None when there is no usable range (thin / early data fails OPEN). Shared by
    _range_gate_reject() and _range_gate_penalty()."""
    from feed import ws_client
    # 2026-10-05: prefer the exchange's own day high/low (mode-3 feed). The tick buffer only spans ~65 minutes, so the range computed from it is the
    # last hour's range, not the day's. Falls back to the buffer (needing MIN_TICKS_FOR_RANGE_GATE ticks) when the exchange range is unknown.
    _rng_fn = getattr(ws_client, "get_day_range", None)
    _rng = _rng_fn(symbol) if _rng_fn else None
    if _rng:
        day_low, day_high = _rng
    else:
        buf = ws_client.get_tick_buffer(symbol)
        prices = [p for _t, p in buf if p > 0]
        if len(prices) < config.MIN_TICKS_FOR_RANGE_GATE:
            return None
        day_low, day_high = min(prices), max(prices)
    span = day_high - day_low
    if span <= 1e-6:
        return None
    return max(0.0, min(1.0, (current_ltp - day_low) / span)), day_low, day_high


def _range_gate_penalty(symbol: str, current_ltp: float) -> Optional[dict]:
    """E273 round 9: the near-day-high gate as a soft factor. {"penalty": float, "why": reason} when the price sits at or above MAX_ENTRY_RANGE_POSITION of today's
    range, else None. penalty = 1.0 at the floor rising to SOFT_GATE_MAX_PENALTY at the day high (linear in the range position). Fails open. Never raises."""
    try:
        floor = float(config.MAX_ENTRY_RANGE_POSITION)
        pos = _range_gate_pos(symbol, current_ltp)
        if pos is None or pos[0] < floor:
            return None
        range_pos, day_low, day_high = pos
        return {"penalty": soft_gates.range_penalty(range_pos, floor),
                "why": f"NEAR_DAY_HIGH:range_pos={range_pos:.2f} >= floor={floor:.2f} (day_low={day_low:.2f} day_high={day_high:.2f})"}
    except Exception as e:  # noqa: BLE001
        logger.debug("entry: range gate penalty failed for %s (no opinion): %s", symbol, e)
        return None


def _stale_tick_message(age_s: float, max_age_s: float) -> str:
    return f"STALE_TICK:last tick {age_s:.0f}s old > {max_age_s:.0f}s — current price unknown"


def _stale_tick_reject(symbol: str) -> Optional[str]:
    """group279: the stale-tick half of _price_guard_reject(), on its own, for the manual BUY path.

    The manual BUY route takes its price from ws_client.get_last_ltp(), which has no age, so a feed that went quiet
    minutes ago still looked like a live price. Same limit as the automatic path (ENTRY_MAX_TICK_AGE_S, 0 = off).
    Fails OPEN on a missing tick buffer or any error, like every other gate in this module (the route already
    refuses when there is no price at all)."""
    try:
        max_age = float(config.ENTRY_MAX_TICK_AGE_S)
        if max_age <= 0:
            return None
        from feed import ws_client
        buf = ws_client.get_tick_buffer(symbol)
        if not buf:
            return None
        last_ts, last_px = buf[-1]
        if not last_px or last_px <= 0:
            return None
        age = time.time() - float(last_ts)
        if age > max_age:
            return _stale_tick_message(age, max_age)
        return None
    except Exception as e:  # noqa: BLE001
        logger.debug("entry: stale tick check failed for %s: %s", symbol, e)
        return None


def _price_guard_reject(symbol: str, signal_ltp: float, soft: Optional[dict] = None) -> Optional[str]:
    """Pre-order price guards (2026-10-05, scalp review). Returns a skip reason
    or None.

    1. Stale tick: the last tick for the symbol is older than
       ENTRY_MAX_TICK_AGE_S, so the current price is unknown.
    2. Slippage: the entry is a MARKET order sent seconds after the scan tick.
       UNITEDPOLY signalled at 44.58 and filled at 48.14 (+8%). Re-read the live
       tick now and reject if it is more than ENTRY_MAX_SLIPPAGE_PCT above the
       signal price.
    3. Day gain: reject a stock already up more than MAX_DAY_GAIN_PCT vs the
       exchange's previous close.

    Every check fails OPEN (returns None) on missing data or an error, like the
    other gates here. A setting of 0 disables that check.

    E273 round 33: when `soft` (a dict) is passed and SOFT_GATES_MODE is penalty, a slippage between ENTRY_MAX_SLIPPAGE_PCT and DRIFT_HARD_MULT x it is not a refusal:
    soft["entry_slippage"] = (penalty, reason text) and the entry goes on at a smaller size. E273 round 34: the same for DAY_GAIN_TOO_HIGH (soft["day_gain"]) between
    MAX_DAY_GAIN_PCT and DAY_GAIN_HARD_MULT x it. Stale / missing tick stay hard."""
    try:
        from feed import ws_client
        buf = ws_client.get_tick_buffer(symbol)
        live = None
        if buf:
            last_ts, last_px = buf[-1]
            if last_px and last_px > 0:
                live = float(last_px)
                max_age = config.ENTRY_MAX_TICK_AGE_S
                age = time.time() - float(last_ts)
                if max_age > 0 and age > max_age:
                    return _stale_tick_message(age, max_age)
        if live is None and getattr(config, "ENTRY_REQUIRE_LIVE_TICK", True):
            # group389: no usable tick at all -> there is no live price to check staleness or slippage against, and the
            # entry is a MARKET order. Skip it until the feed has a tick for the symbol.
            return "NO_LIVE_TICK:no live tick for the symbol - current price unknown"
        if live is not None and signal_ltp > 0 and config.ENTRY_MAX_SLIPPAGE_PCT > 0:
            slip = (live - signal_ltp) / signal_ltp * 100.0
            if slip > config.ENTRY_MAX_SLIPPAGE_PCT:
                _dp = soft_gates.drift_penalty(slip, config.ENTRY_MAX_SLIPPAGE_PCT) if isinstance(soft, dict) else None
                if _dp:
                    soft["entry_slippage"] = (_dp, f"ENTRY_SLIPPAGE:live ₹{live:.2f} is {slip:.2f}% above signal ₹{signal_ltp:.2f} (max {config.ENTRY_MAX_SLIPPAGE_PCT:.2f}%)")
                else:
                    return (
                        f"ENTRY_SLIPPAGE:live ₹{live:.2f} is {slip:.2f}% above signal "
                        f"₹{signal_ltp:.2f} (max {config.ENTRY_MAX_SLIPPAGE_PCT:.2f}%)"
                    )
        if config.MAX_DAY_GAIN_PCT > 0:
            _ds_fn = getattr(ws_client, "get_day_stats", None)
            _ds = _ds_fn(symbol) if _ds_fn else None
            prev_close = _ds[3] if _ds else None
            ref = live if live is not None else signal_ltp
            if prev_close and prev_close > 0 and ref > 0:
                gain = (ref - prev_close) / prev_close * 100.0
                if gain > config.MAX_DAY_GAIN_PCT:
                    _gp = soft_gates.day_gain_penalty(gain, config.MAX_DAY_GAIN_PCT) if isinstance(soft, dict) else None
                    _gtxt = (f"DAY_GAIN_TOO_HIGH:up {gain:.2f}% vs prev close ₹{prev_close:.2f} "
                             f"(max {config.MAX_DAY_GAIN_PCT:.2f}%)")
                    if _gp:
                        soft["day_gain"] = (_gp, _gtxt)           # E273 round 34: sized down, not refused
                    else:
                        return _gtxt
        return None
    except Exception as e:
        logger.debug("entry: price guard check failed for %s: %s", symbol, e)
        return None


def _rejected_entry_reject(db: Session, symbol: str) -> Optional[str]:
    """Skip a symbol whose entry order Dhan has just rejected/cancelled (group192, HEGAM).

    A Super Order is accepted by Dhan's API and rejected a moment later by RMS, so attempt_entry() returned
    "success" and the dead entry only surfaced in orders/reconcile.py, which marks the row ERROR with an
    "Entry leg ..." message and frees the symbol again. The re-entry guard below ignores such rows (no exit
    price), so the symbol was re-bought on every cycle: 13 identical rejected orders in four minutes.

    Blocks the symbol for ENTRY_REJECT_COOLDOWN_MINUTES after the latest dead entry, and for the rest of
    the IST day once it has ENTRY_REJECT_MAX_PER_SYMBOL_DAY of them. Fails open on any DB error.
    """
    cooldown = config.ENTRY_REJECT_COOLDOWN_MINUTES
    max_day = config.ENTRY_REJECT_MAX_PER_SYMBOL_DAY
    if cooldown <= 0 and max_day <= 0:
        return None
    try:
        rows = (
            db.query(ScalpPosition)
            .filter(ScalpPosition.symbol == symbol)
            .filter(ScalpPosition.status == "ERROR")
            .filter(ScalpPosition.error_message.like("Entry leg%"))
            .filter(ScalpPosition.closed_at.isnot(None))
            .order_by(ScalpPosition.closed_at.desc())
            .all()
        )
        now = datetime.now(timezone.utc)
        today = ist_today_str(now)
        today_rows = [r for r in rows if (c := as_aware(r.closed_at)) is not None and ist_today_str(c) == today
                      # group209: a margin rejection is the account's problem, handled by the global pause in
                      # orders/entry_pause.py — it must not lock this symbol out for 30 min / the day.
                      and not dhan_client.is_insufficient_funds_error(r.error_message or "")]
        if not today_rows:
            return None
        if max_day > 0 and len(today_rows) >= max_day:
            return (
                f"ENTRY_REJECTED_TODAY:{len(today_rows)} entry order(s) for {symbol} were rejected/cancelled by "
                f"Dhan today (limit {max_day}) — skipped for the rest of the day"
            )
        last = as_aware(today_rows[0].closed_at)
        elapsed = (now - last).total_seconds() / 60.0
        if cooldown > 0 and elapsed < cooldown:
            return (
                f"ENTRY_REJECT_COOLDOWN:entry for {symbol} was rejected/cancelled {elapsed:.1f}m ago "
                f"({(today_rows[0].error_message or '')[:120]}) — waiting {cooldown}m"
            )
        return None
    except Exception as e:
        logger.warning("entry: rejected-entry check failed for %s (fail-open): %s", symbol, e)
        return None


def _reentry_guard_reject(db: Session, symbol: str, current_ltp: float, reclaim: bool = False) -> Optional[str]:
    """Same-symbol re-entry guard (this session).

    Finds the most recently CLOSED position for this symbol. If it closed
    within SYMBOL_REENTRY_COOLDOWN_MINUTES, only allows a fresh entry when
    current_ltp has pulled back at least SYMBOL_REENTRY_MIN_PULLBACK_PCT
    below that exit price — i.e. this is a genuine new dip, not the same
    move being chased a second time at/above the price we just sold at
    (the NAHARINDUS pattern: sell at ₹139.79, buy back 7 minutes later at
    ₹139.50, then stop out). No prior closed trade, or cooldown already
    elapsed, or a real pullback present → allowed (returns None).
    """
    # E251: one reclaim re-entry (orders/stopout_guard.py::reclaim_decision) already passed its own tests - the loss block and the cooldown below
    # exist to stop re-buying a fading move, which the reclaim test (price back above the old entry, not chasing) has just checked.
    if reclaim:
        return None

    # 2026-10-02: a symbol that already closed at a LOSS today is blocked for
    # the rest of the day — the 30-minute cooldown below let the system buy
    # back into the same fading move (GANDHAR, SUPREMEINF re-entered 2-3x).
    if config.SYMBOL_BLOCK_AFTER_LOSS_TODAY:
        lost = trade_gates.symbol_lost_today(db, symbol)
        if lost is not None:
            return (
                f"REENTRY_BLOCKED_AFTER_LOSS:{symbol} already closed at a loss today "
                f"({lost.status}, ₹{(lost.realized_pnl or 0.0):.2f}) — no re-entry until tomorrow"
            )

    last = (
        db.query(ScalpPosition)
        .filter(ScalpPosition.symbol == symbol)
        .filter(ScalpPosition.status.notin_(("OPEN", "EXIT_LEGS_REJECTED")))
        .filter(ScalpPosition.closed_at.isnot(None))
        .order_by(ScalpPosition.closed_at.desc())
        .first()
    )
    if last is None or last.exit_price is None:
        return None

    closed_at = as_aware(last.closed_at)
    if closed_at is None:
        return None

    elapsed_minutes = (datetime.now(timezone.utc) - closed_at).total_seconds() / 60.0
    if elapsed_minutes >= config.SYMBOL_REENTRY_COOLDOWN_MINUTES:
        return None

    pullback_floor = last.exit_price * (1 - config.SYMBOL_REENTRY_MIN_PULLBACK_PCT / 100.0)
    if current_ltp <= pullback_floor:
        # Real dip below where we last exited — a legitimately new setup.
        return None

    return (
        f"REENTRY_COOLDOWN:closed {elapsed_minutes:.1f}m ago @ ₹{last.exit_price:.2f} "
        f"({last.status}), now ₹{current_ltp:.2f} hasn't pulled back "
        f"{config.SYMBOL_REENTRY_MIN_PULLBACK_PCT:.1f}% "
        f"(needs <= ₹{pullback_floor:.2f}, cooldown {config.SYMBOL_REENTRY_COOLDOWN_MINUTES}m)"
    )


def _get_gate_state(db: Session) -> ScalpGateState:
    row = db.query(ScalpGateState).filter_by(mode="REAL").first()
    if row is None:
        row = ScalpGateState(mode="REAL")
        db.add(row)
        db.commit()
        db.refresh(row)
    # BUG FIX (session13, found via live testing): lazy reset of
    # gate.daily_loss_kill_switch_tripped — see main.py's
    # _maybe_lazy_reset_gate_kill_switch() for the full story. This is the
    # copy that actually matters here: it's what the early-exit check just
    # below reads.
    if row.daily_loss_kill_switch_tripped and row.daily_loss_kill_switch_tripped_date != ist_today_str():
        row.daily_loss_kill_switch_tripped = False
        row.daily_loss_kill_switch_tripped_date = None
        db.commit()
        logger.info("gate: lazy daily reset applied to gate.daily_loss_kill_switch_tripped")
    return row


def _count_open_positions(db: Session) -> int:
    # BUG FIX (audit follow-up to session41b/42): only counted status="OPEN",
    # so an EXIT_LEGS_REJECTED position (still holding real capital and real
    # exposure — its exit legs were rejected, not its entry) was invisible to
    # the MAX_CONCURRENT_SCALP_POSITIONS gate below. That let the service
    # open MORE concurrent positions than the configured cap whenever a
    # stuck position existed, since it didn't count against the limit.
    return (
        db.query(ScalpPosition)
        .filter(ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED")))
        .count()
    )


# E177: how long a symbol rests, and stays claimed, after a BUY whose status could not be verified at Dhan (minutes; covers the session).
_UNKNOWN_BUY_COOLDOWN_MIN = 480


def _recover_ambiguous_buy(db: Session, exc: Exception, security_id: str, quantity: int, symbol: str, unknown: Optional[list] = None):
    """group313: a BUY placement that errored on our side (timeout / dropped connection / gateway 5xx) may still have been
    accepted by Dhan. Look for it before calling the entry failed: releasing the capital and the symbol claim while a live
    position exists at the broker leaves it with no tracked stop. Returns (super_order_id, plain_order_id) when a matching
    young BUY is found, else None (caller keeps its normal failure handling). Never raises.
    `unknown` (E177, optional): when given, a True is appended if the Dhan lookup itself FAILED, i.e. whether the BUY is live is
    unknown. That is different from "looked, nothing there" (nothing appended). The return value is unchanged either way."""
    try:
        if not dhan_client.is_ambiguous_placement_error(exc):
            return None
        known = set()
        for a, b in db.query(ScalpPosition.dhan_super_order_id, ScalpPosition.dhan_entry_order_id).filter(
                ScalpPosition.dhan_security_id == str(security_id)).all():
            known.update(x for x in (a, b) if x)
        row = dhan_client.find_recent_buy_order(db, security_id, quantity, super_order=bool(config.USE_SUPER_ORDER), exclude_ids=known)
    except Exception as lookup_e:  # noqa: BLE001
        logger.warning("position-stocks entry: %s BUY errored (%s) and the Dhan lookup failed too (%s) - treating as failed",
                       symbol, exc, lookup_e)
        if unknown is not None:
            unknown.append(True)
        return None
    if not row:
        logger.warning("position-stocks entry: %s BUY errored (%s); no matching young BUY at Dhan - treating as failed", symbol, exc)
        return None
    oid = str(row.get("orderId") or row.get("order_id") or row.get("id") or "")
    logger.error("position-stocks entry: %s BUY errored (%s) BUT Dhan has order %s (qty %s, status %s) - RECOVERED, tracking it "
                 "instead of releasing capital", symbol, exc, oid, quantity, row.get("orderStatus"))
    return (oid, None) if config.USE_SUPER_ORDER else (None, oid)


# group335: remember the reason of the most recent SKIPPED row written on this thread, so the cycle's shortlist loop can tell a skip that
# is specific to ONE symbol (VWAP, liquidity, depth, circuit, re-entry...) from one that ends every attempt this cycle (not armed, kill
# switch, order budget, max positions, margin pause). Thread-local: attempt_entry runs in asyncio.to_thread, one call per thread at a time.
import threading as _threading

_skip_state = _threading.local()

# Reason prefixes that only concern the symbol just tried (all raised before an order is sent). Anything else ends the cycle as before.
_SYMBOL_SPECIFIC_SKIP_PREFIXES = (
    "PENNY_STOCK", "RANGE_GATE", "OPENING_GATE", "PRICE_GUARD", "ENTRY_REJECTED_TODAY", "REENTRY_", "ALREADY_OPEN_HERE",
    "SYMBOL_HELD_BY_OTHER_SERVICE", "DEPTH_", "CIRCUIT_", "PREOPEN_GAP", "VWAP_", "LIQUIDITY_", "BOARD_CHASE", "COST_GATE",
    "SECURITY_NOT_FOUND", "ENTRY_ORDER_FAILED_COOLDOWN", "CATALYST_NONE", "STRUCTURE_", "TIME_MACHINE",
    # E249: per-symbol sizing / level rejects. They ended the cycle, so one high-priced rank-1 name (MIN_QTY) blocked every cheaper passer behind it each ~15 s.
    "MIN_QTY", "RR_FLOOR", "STOP_ATR_FLOOR", "MIN_PRICE", "PENNY_TICK", "MIN_NOTIONAL",   # round 590: cheap-stock friction / dust position, this symbol only
    # E251: spike-chase / gain-room refusals concern only the symbol just tried; the next shortlisted pick is still tried this cycle.
    "SPIKE_CHASE", "GAIN_ROOM",
    # E273 round 9: the total of the soft penalties reached the skip limit for this symbol only.
    "SOFT_PENALTIES_TOO_HIGH",
    # E273 round 11: event-aware gap rule (orders/gap_event.py): a gap against / not confirmed for the news concerns this symbol only.
    "GAP_AGAINST_EVENT", "GAP_UP_NOT_CONFIRMED",
)


def reset_last_skip() -> None:
    _skip_state.reason = None


def last_skip_reason() -> Optional[str]:
    return getattr(_skip_state, "reason", None)


def is_symbol_specific_skip(reason: Optional[str]) -> bool:
    """True when the skip reason only concerns that one symbol, so the next shortlisted pick is still worth trying."""
    if not reason:
        return False
    return str(reason).startswith(_SYMBOL_SPECIFIC_SKIP_PREFIXES)


def _log_candidate(
    db: Session,
    candidate: Candidate,
    decision: str,
    reason: str,
    composite_score: Optional[float] = None,
    quality: Optional[QualitySignal] = None,
) -> None:
    """Round 602: the same call as before; for a SKIPPED row it also closes two timer stages ("skip_gate_logic" = the gate work that ended in this skip, "skip_log_write" =
    the audit-row write + commit), so a slow skip says whether the gate or the database was slow (orders/entry_stage_timer.py). Log only."""
    _is_skip = decision == "SKIPPED"
    if _is_skip:
        entry_stage_timer.mark("skip_gate_logic")
    try:
        return _log_candidate_impl(db, candidate, decision, reason, composite_score=composite_score, quality=quality)
    finally:
        if _is_skip:
            entry_stage_timer.mark("skip_log_write")


def _log_candidate_impl(
    db: Session,
    candidate: Candidate,
    decision: str,
    reason: str,
    composite_score: Optional[float] = None,
    quality: Optional[QualitySignal] = None,
) -> None:
    if decision == "SKIPPED":
        _skip_state.reason = str(reason)
    try:                                                   # E272: record this candidate's bars even when it is outside the turnover top list
        from feed import bar_recorder as _br
        _br.note_symbols([candidate.symbol])
    except Exception:  # noqa: BLE001
        logger.debug("entry: ignored error (fail-open)", exc_info=True)
    if decision == "SKIPPED" and candidate_log_writer.enabled():
        # Batch 1 (2026-11-02): the SKIPPED audit row is de-duplicated and written by a background batch writer on its own
        # session. The commit below stays, so anything else this session had pending is committed exactly as before.
        if candidate_log_writer.submit(dict(
            symbol=candidate.symbol, window_source=candidate.window_label, pct_change=candidate.pct_change,
            composite_score=composite_score or candidate.composite_score, decision=decision, reason=reason,
            fundamental_score=quality.fundamental_score if quality else None,
            technical_score=quality.technical_score if quality else None,
            market_cap_cr=quality.market_cap_cr if quality else None,
            has_positive_catalyst=quality.has_positive_catalyst if quality else None,
        )):
            try:
                db.commit()
            except Exception:
                db.rollback()
                raise
            return
    log = ScalpCandidateLog(
        symbol=candidate.symbol,
        window_source=candidate.window_label,
        pct_change=candidate.pct_change,
        composite_score=composite_score or candidate.composite_score,
        decision=decision,
        reason=reason,
        fundamental_score=quality.fundamental_score if quality else None,
        technical_score=quality.technical_score if quality else None,
        market_cap_cr=quality.market_cap_cr if quality else None,
        has_positive_catalyst=quality.has_positive_catalyst if quality else None,
    )
    try:
        db.add(log)
        db.commit()
    except Exception:
        db.rollback()
        raise


def _log_policy_soft(candidate: Candidate, reason: str, quality: Optional[QualitySignal] = None) -> None:
    """E285 batch 5: a policy gate fired but the entry goes on at reduced size (SOFT). Writes a SOFT row (same reason text a refusal would have had) through the batch
    writer, so gate_scorecard / the nightly policy job keep measuring the gate. Best-effort: no commit on the entry session, no row when the writer is off. Never raises."""
    try:
        if not gate_policy.log_soft_rows() or not candidate_log_writer.enabled():
            return
        candidate_log_writer.submit(dict(
            symbol=candidate.symbol, window_source=candidate.window_label, pct_change=candidate.pct_change, composite_score=candidate.composite_score,
            decision="SOFT", reason=str(reason)[:1000],
            fundamental_score=quality.fundamental_score if quality else None, technical_score=quality.technical_score if quality else None,
            market_cap_cr=quality.market_cap_cr if quality else None, has_positive_catalyst=quality.has_positive_catalyst if quality else None))
    except Exception:  # noqa: BLE001
        logger.debug("entry: SOFT row not written", exc_info=True)


def log_quality_reject(db: Session, candidate: Candidate, quality: QualitySignal, reason: str) -> None:
    """Record a candidate skipped by the quality gate BEFORE attempt_entry
    was even called (main.py's trading loop checks quality for the top-N
    candidates first) — keeps the audit trail (ScalpCandidateLog) complete
    for candidates that never reached the capital/Dhan checks inside
    attempt_entry."""
    _log_candidate(db, candidate, "SKIPPED", f"QUALITY_GATE:{reason}", quality=quality)


def _stop_basis(levels) -> Optional[str]:
    """group395: the stop's source tag (AdaptiveLevels.basis) for the position row; None when the levels carry no string tag. Never raises."""
    b = getattr(levels, "basis", None)
    return b[:16] if isinstance(b, str) and b else None   # E251: scalp_positions.stop_basis is VARCHAR(16)


def _arm_pullback(candidate: Candidate, reason: str) -> None:
    """2026-10-19: remember a candidate skipped for being at / extended above its high, so orders/pullback_rearm.py can look at it
    again on a pullback. Never raises, never blocks."""
    try:
        if not pullback_rearm.is_arming_reason(reason):
            return
        day_high = None
        try:
            from feed import ws_client
            _r = ws_client.get_day_range(candidate.symbol)
            day_high = _r[1] if _r else None
        except Exception as e:  # noqa: BLE001 - day high is optional for arming
            logger.debug("pullback-rearm: day range for %s unavailable: %s", candidate.symbol, e)
        pullback_rearm.arm(candidate.symbol, reason, candidate.current_ltp, candidate.pct_change,
                           candidate.window_minutes, day_high=day_high)
    except Exception as e:  # noqa: BLE001 - arming must never block an entry decision
        logger.warning("pullback-rearm: could not arm %s (ignored): %s", getattr(candidate, "symbol", "?"), e)


# ── E334: release what an entry holds when it crashes BEFORE the order is sent ──────────────────────────────────────────────────────────────
# attempt_entry / attempt_manual_entry take the symbol claim, then reserve capital, and only then place the order. Every planned rejection releases
# both explicitly, but an UNEXPECTED error in between (live_anchor, a gate, a DB call...) skipped those releases: the claim and the reserved capital
# stayed held for the session. Each entry now records what it holds (via the _hold_* wrappers below, used for every claim / reserve / release in the two
# functions) and the outer wrapper gives back whatever is still held when an exception escapes before the order call. Once the order call is reached
# (_hold_sent) nothing is released here: the order may exist at the broker.
class _Hold:
    __slots__ = ("symbol", "claimed", "value", "sent")

    def __init__(self) -> None:
        self.symbol, self.claimed, self.value, self.sent = None, False, 0.0, False


_hold_tl = _threading.local()


def _hold_begin() -> None:
    _hold_tl.cur = _Hold()


def _hold_end() -> None:
    _hold_tl.cur = None


def _hold_cur() -> Optional[_Hold]:
    return getattr(_hold_tl, "cur", None)


# round 742: pending background releases, symbol -> Event (set when the release finished, ok or not). Guarded by _pending_lock.
_pending_lock = _threading.Lock()
_pending_release: dict = {}


def _release_in_background(symbol: str) -> None:
    """Runs in a daemon thread: release this service's claim on `symbol` with a session of its own, then signal. Never raises."""
    ev = None
    try:
        from db import get_session_factory
        s = get_session_factory()()
        try:
            shared_symbol_lock.release(s, symbol)
        finally:
            try:
                s.close()
            except Exception as e:  # noqa: BLE001
                logger.debug("entry: closing the background release session failed (ignored): %s", e)
    except Exception as e:  # noqa: BLE001
        logger.error("entry: background symbol-lock release for %s failed (%s) - the stale sweep will clear it", symbol, e)
    finally:
        with _pending_lock:
            ev = _pending_release.pop(symbol, None)
        if ev is not None:
            ev.set()


def _async_unlock(symbol: str) -> bool:
    """Start a background release for `symbol`; False when one is already pending or the thread could not start (caller then releases synchronously)."""
    sym = str(symbol).strip().upper()
    with _pending_lock:
        if sym in _pending_release:
            return False
        ev = _threading.Event()
        _pending_release[sym] = ev
    try:
        _threading.Thread(target=_release_in_background, args=(sym,), name=f"lock-release-{sym}", daemon=True).start()
        return True
    except Exception as e:  # noqa: BLE001
        with _pending_lock:
            _pending_release.pop(sym, None)
        logger.warning("entry: could not start the background release for %s (%s) - releasing synchronously", sym, e)
        return False


def _wait_pending_release(symbol: str) -> None:
    """Before a new claim of `symbol`: wait (bounded) for its pending background release so the late delete cannot remove the new claim."""
    sym = str(symbol).strip().upper()
    with _pending_lock:
        ev = _pending_release.get(sym)
    if ev is None:
        return
    if not ev.wait(max(0.0, float(getattr(config, "SYMBOL_LOCK_ASYNC_WAIT_S", 16.0)))):
        logger.warning("entry: background release for %s still pending after the wait - claiming anyway", sym)


def _hold_claim(db, symbol):
    _wait_pending_release(symbol)
    ok = shared_symbol_lock.try_claim(db, symbol)
    h = _hold_cur()
    if ok and h is not None:
        h.symbol, h.claimed = symbol, True
    return ok


def _hold_unlock(db, symbol, sync: bool = False):
    if sync or not getattr(config, "SYMBOL_LOCK_ASYNC_RELEASE", False) or not _async_unlock(symbol):
        shared_symbol_lock.release(db, symbol)
    h = _hold_cur()
    if h is not None and h.symbol == symbol:
        h.claimed = False


def _hold_reserve(db, **kw):
    v = ledger.reserve_capital(db, **kw)
    h = _hold_cur()
    if v is not None and h is not None:
        h.value = (h.value or 0.0) + float(v)
    return v


def _hold_reserve_more(db, amount):
    ok = ledger.reserve_additional(db, amount)
    h = _hold_cur()
    if ok and h is not None:
        h.value = (h.value or 0.0) + float(amount)
    return ok


def _hold_release(db, position_value, realized_pnl=0.0):
    ledger.release_capital(db, position_value=position_value, realized_pnl=realized_pnl)
    h = _hold_cur()
    if h is not None:
        h.value = max(0.0, (h.value or 0.0) - float(position_value))
        if h.value < 0.005:
            h.value = 0.0


def _hold_sent() -> None:
    h = _hold_cur()
    if h is not None:
        h.sent = True


def _hold_cleanup(db, exc: BaseException) -> None:
    """An exception escaped the entry. Before the order call: give back the capital and the claim still held. After it: leave everything (the order may be live). Never raises."""
    h = _hold_cur()
    if h is None:
        return
    if h.sent:
        logger.error("entry: %s raised %s after the order step - capital and claim left as they are (the order may be live)", h.symbol, type(exc).__name__)
        return
    if not h.claimed and not h.value:
        return
    logger.error("entry: unexpected %s for %s before any order was sent - releasing held capital %.2f and the symbol claim (%s)", type(exc).__name__, h.symbol,
                 h.value or 0.0, exc)
    try:
        db.rollback()
    except Exception as e:  # noqa: BLE001
        logger.warning("entry: rollback before release failed (%s)", e)
    if h.value:
        try:
            _hold_release(db, h.value, 0.0)
        except Exception as e:  # noqa: BLE001
            logger.critical("entry: capital release for %s FAILED after a crash (%s) - %.2f stays reserved", h.symbol, e, h.value)
    if h.claimed:
        try:
            _hold_unlock(db, h.symbol, sync=True)
        except Exception as e:  # noqa: BLE001
            logger.critical("entry: symbol claim release for %s FAILED after a crash (%s) - the symbol stays locked", h.symbol, e)


def attempt_entry(
    db: Session,
    candidate: Candidate,
    quality: Optional[QualitySignal] = None,
    rearm: Optional[dict] = None,
) -> Optional[ScalpPosition]:
    """round 225: times the stages of one entry (log only, see orders/entry_stage_timer.py); the logic is _attempt_entry_impl."""
    entry_stage_timer.begin(getattr(candidate, "symbol", "?"))
    _outcome = "ok"
    _res = None
    _hold_begin()
    try:
        _res = _attempt_entry_impl(db, candidate, quality=quality, rearm=rearm)
        return _res
    except BaseException as _e:  # noqa: BLE001 - re-raised unchanged
        _outcome = type(_e).__name__
        if isinstance(_e, Exception):
            _hold_cleanup(db, _e)   # E334
        raise
    finally:
        _hold_end()
        try:   # round 614: a live OR rescue whose entry ended in a clean skip BEFORE any order attempt is given back to the day's budget; entered / error / order attempted = stays spent
            from orders import or_live as _or_live_s
            _sym = getattr(candidate, "symbol", None)
            if _outcome == "ok" and _res is None:
                if _or_live_s.give_back(_sym):
                    logger.info("OR_LIVE[%s] rescue given back (the entry was skipped before any order); %d of %d used today", _sym, _or_live_s.used_today(), int(getattr(config, "OR_LIVE_MAX_PER_DAY", 4)))
            else:
                _or_live_s.keep(_sym)
        except Exception:  # noqa: BLE001 - a budget note never changes an entry
            logger.debug("entry: or_live settle failed (rescue stays spent)", exc_info=True)
        if _outcome == "ok" and _res is None:       # round 602: a skip names its reason in the slow-entry line (it used to read "ok")
            try:
                _outcome = "skip " + str(last_skip_reason() or "no reason recorded")
            except Exception:  # noqa: BLE001
                _outcome = "skip"
        entry_stage_timer.end(_outcome)


def _attempt_entry_impl(
    db: Session,
    candidate: Candidate,
    quality: Optional[QualitySignal] = None,
    rearm: Optional[dict] = None,
) -> Optional[ScalpPosition]:
    """Try to enter a position for the given candidate.
    Returns the ScalpPosition if entered, None otherwise (also logs why).
    `quality` (added session 6) is the best-effort fundamental/technical/
    news signal from screening/quality_gate.py, already checked by the
    caller — passed through here purely so it's recorded on the
    ScalpCandidateLog row alongside the entry/skip decision, for a full
    audit trail of what was known about a symbol at decision time."""

    gate = _get_gate_state(db)
    entry_stage_timer.mark("gate_state")

    if not gate.is_armed:
        _log_candidate(db, candidate, "SKIPPED", "SERVICE_NOT_ARMED", quality=quality)
        return None

    if gate.daily_loss_kill_switch_tripped:
        _log_candidate(db, candidate, "SKIPPED", "DAILY_LOSS_KILL_SWITCH", quality=quality)
        return None

    # Order budget guard
    today = ist_today_str()
    if gate.orders_placed_today_date == today and gate.orders_placed_today >= config.DAILY_ORDER_BUDGET:
        _log_candidate(db, candidate, "SKIPPED", f"ORDER_BUDGET_EXHAUSTED:{gate.orders_placed_today}", quality=quality)
        return None

    # group209 (item 15): a recent margin rejection pauses every new entry; a recent placement failure
    # rests that one symbol. Checked before the symbol lock so nothing is claimed and released needlessly.
    _pause = entry_pause.all_paused() or entry_pause.symbol_blocked(candidate.symbol)
    if _pause:
        _log_candidate(db, candidate, "SKIPPED", _pause, quality=quality)
        return None

    # group392: after OPENING_PAUSE_STOPOUTS stop-outs since the bell, no new automatic entry until the opening window ends.
    _open_pause = opening_protect.pause_reason(db)
    entry_stage_timer.mark("opening_protect")
    if _open_pause:
        _log_candidate(db, candidate, "SKIPPED", _open_pause, quality=quality)
        return None

    # group479: whole-day stop-out guard - STOPOUT_DAY_PAUSE_N losing stop-outs today pause every new automatic entry until the next session, and a
    # symbol stopped out today is not re-bought today (orders/stopout_guard.py; counted from scalp_positions, fails open, STOPOUT_GUARD_ENABLED=false = off).
    # E251: ONE reclaim re-entry - a symbol whose only trade today was a losing stop-out, back above its old entry and not chasing, is allowed once more.
    # The day pause above still applies, and every other gate below still applies to the re-entry.
    _reclaim = stopout_guard.reclaim_allowed(db, candidate.symbol, candidate.current_ltp)
    if _reclaim:
        logger.info("entry: %s reclaim re-entry allowed - %s", candidate.symbol, _reclaim.get("why"))
    _so_reject = stopout_guard.entry_reason(db, candidate.symbol, allow_symbol=bool(_reclaim))
    entry_stage_timer.mark("stopout_guard")
    if _so_reject:
        _log_candidate(db, candidate, "SKIPPED", _so_reject, quality=quality)
        return None

    # E39: real daily cap on new automatic entries (orders/entry_cap.py; counted from scalp_positions, fails open, 0 = off).
    _cap_reject = entry_cap.entry_reason(db)
    entry_stage_timer.mark("entry_cap")
    if _cap_reject:
        _log_candidate(db, candidate, "SKIPPED", _cap_reject, quality=quality)
        return None

    # E285 round 137: the ordinary-day cut-off (SCALP_ENTRY_CUTOFF_IST, 14:00) is a clock check that refuses every candidate, so it runs here, before any gate that reads data.
    # It used to sit after the Time Machine gate (a replay of the stock's recent sessions), so from 14:00 every cycle paid that replay only to be refused anyway (77 refusals in 25
    # minutes on 2 Nov, one stock 43 times). Same refusal, same outcome; the check further down stays (it also covers the re-armed path). Fails open like the original.
    _cut_early = calendar_gate.scalp_cutoff_reason()
    if _cut_early:
        _log_candidate(db, candidate, "SKIPPED", _cut_early, quality=quality)
        return None

    # Max concurrent positions
    open_count = _count_open_positions(db)
    entry_stage_timer.mark("open_count_query")
    if open_count >= config.MAX_CONCURRENT_SCALP_POSITIONS:
        _log_candidate(db, candidate, "SKIPPED", f"MAX_POSITIONS:{open_count}", quality=quality)
        return None

    # group298: this service has no averaging-in, and try_claim() below lets a symbol this service already holds through
    # ("already ours"). The scan excludes open symbols, but only from a snapshot taken at the start of the cycle: a manual
    # BUY (it runs outside the cycle lock) or anything else that opened the symbol since then slipped past it. The manual
    # path has had this check since 2026-09-18; the automatic path now has it too, checked live.
    _held_here = (
        db.query(ScalpPosition)
        .filter(ScalpPosition.symbol == candidate.symbol)
        .filter(ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED")))
        .first()
    )
    entry_stage_timer.mark("held_here_query")
    if _held_here is not None:
        _log_candidate(db, candidate, "SKIPPED", f"ALREADY_OPEN_HERE:id={_held_here.id},status={_held_here.status}",
                       quality=quality)
        return None

    # AUDIT FIX (session60): cross-service symbol lock — this service and
    # real-trade-service share one Dhan account, which holds a single
    # consolidated position per symbol with no concept of which service's
    # shares are whose. Checked here, before any capital is reserved,
    # because it's a cheap DB read and a duplicate-symbol buy should be
    # skipped as early as possible, not discovered after capital's already
    # committed. See capital/shared_symbol_lock.py for full context
    # (confirmed cause of the AEGISVOPAK broker order-type mismatch).
    _claimed_ok = _hold_claim(db, candidate.symbol)
    entry_stage_timer.mark("symbol_claim")
    if not _claimed_ok:
        _log_candidate(db, candidate, "SKIPPED", "SYMBOL_HELD_BY_OTHER_SERVICE", quality=quality)
        return None

    # 2026-09-18 fix (session67): minimum stock price gate — reject penny
    # stocks before any capital is reserved or network calls are made.
    # Root cause of 5 FILATFASH ERROR rows: ₹0.19/share clears pct-change
    # and volume thresholds easily (1 paise = 5% move), but Dhan rejects
    # the order and the quality gate only runs afterward. Check price first.
    if candidate.current_ltp < config.MIN_STOCK_PRICE:
        _log_candidate(
            db, candidate, "SKIPPED",
            f"PENNY_STOCK:ltp=₹{candidate.current_ltp:.2f} < floor=₹{config.MIN_STOCK_PRICE:.2f}",
            quality=quality,
        )
        _hold_unlock(db, candidate.symbol)
        return None

    # AUDIT FIX (this session): hard high/low-awareness gate — reject a
    # candidate sitting right at today's high outright, before any capital
    # is committed. See _range_gate_reject()'s docstring.
    # 2026-10-19: a pullback re-arm entry (orders/pullback_rearm.py) was already refused once for being at its high and has since
    # pulled back and bounced - the NEAR_DAY_HIGH / EXTENDED_ABOVE_OR gates that armed it are waived, every other gate still applies.
    # E273 round 9: near the day high, spike chase, gain room and VWAP distance are SIZE PENALTIES now (orders/soft_gates.py): collected in `_penalties` (stamped on the
    # trade, shrinking the size through setup_engine); their TOTAL at setup_engine.PENALTY_SKIP is the only refusal. SOFT_GATES_MODE=veto = the old one-gate-one-refusal walk.
    _penalties: dict = {}
    _soft_why: dict = {}
    _soft = soft_gates.penalty_mode()
    range_reject = None
    if not rearm:
        if _soft:
            try:
                _rp = _range_gate_penalty(candidate.symbol, candidate.current_ltp)
                if _rp:
                    _penalties["near_day_high"], _soft_why["near_day_high"] = _rp["penalty"], f"RANGE_GATE:{_rp['why']}"
            except Exception:  # noqa: BLE001
                logger.debug("entry: near-day-high penalty failed (entry unaffected)", exc_info=True)
        else:
            range_reject = _range_gate_reject(candidate.symbol, candidate.current_ltp)
    if range_reject:
        _arm_pullback(candidate, f"RANGE_GATE:{range_reject}")
        _hold_unlock(db, candidate.symbol)
        # Deliberately its own "RANGE_GATE:" prefix, not "QUALITY_GATE:" —
        # the dashboard's Quality Gate panel's floor text describes the
        # fundamental/technical/market-cap floor specifically
        # (config.MIN_FUNDAMENTAL_SCORE etc.); mixing this in under that
        # label would misattribute the reject reason to the wrong gate.
        _log_candidate(db, candidate, "SKIPPED", f"RANGE_GATE:{range_reject}", quality=quality)
        return None

    # E251: spike-chase guard (orders/entry_timing.py). The entry is a MARKET order, so a buy at the top of a day spike / mid-thrust fills at the top
    # and the ordinary give-back (ARVIND 28 Oct: stopped inside a minute, then ran to the target) is bigger than the stop. Refused here, armed for the
    # pullback re-arm (buy after a real pullback and bounce). A re-arm entry has already waited for that pullback. Fails open.
    spike_reject = None
    if not rearm:
        if _soft:
            try:
                _sp = entry_timing.spike_penalty(candidate.symbol, candidate.current_ltp)
                if _sp:
                    _penalties["spike_chase"], _soft_why["spike_chase"] = _sp["penalty"], _sp["why"]
            except Exception:  # noqa: BLE001
                logger.debug("entry: spike-chase penalty failed (entry unaffected)", exc_info=True)
        else:
            spike_reject = entry_timing.spike_reason(candidate.symbol, candidate.current_ltp)
    if spike_reject:
        _arm_pullback(candidate, spike_reject)
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", spike_reject, quality=quality)
        return None

    # group 268: opening-quality gate (09:15 until OPENING_GATE_SETTLE_IST). Fails CLOSED while active.
    opening_reject = opening_gate.reject_reason(candidate.symbol, candidate.current_ltp)
    if opening_reject and rearm and pullback_rearm.is_waived_opening_reason(opening_reject):
        opening_reject = None
    # E273 round 11: event-aware gap rule. A positive typed event explains a gap-up (refusal waived, S1 must confirm below; a very large gap keeps a half-size penalty)
    # and contradicts a gap-down (skipped). No event = unchanged.
    _gap_waived: list = []
    _pos_event = gap_event.positive_event(quality)
    if opening_reject and _pos_event:
        _gk = gap_event.gap_kind(opening_reject)
        if _gk == "down":
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", gap_event.against_reason(opening_reject, quality), quality=quality)
            return None
        if _gk == "up":
            _gap_waived.append(opening_reject)
            # E273 round 12: the gap test returned first, so the other opening-gate tests never ran. Run them again without the gap (hard refusals only; the soft parts are penalties below).
            opening_reject = opening_gate.reject_reason(candidate.symbol, candidate.current_ltp, ignore_gap=True)
            if opening_reject and rearm and pullback_rearm.is_waived_opening_reason(opening_reject):
                opening_reject = None
    if opening_reject:
        if not rearm:
            _arm_pullback(candidate, opening_reject)
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", opening_reject, quality=quality)
        return None
    # (group370: the group 269 opening-gate shadow branch was removed; the gate above is always live.)

    # E273 round 3: soft penalties (z-units in the stock's own noise). BELOW_OPEN no longer refuses: it shrinks the size; far enough under the open (total at or
    # above setup_engine.PENALTY_SKIP) still ends in a skip. Collected here, applied with the setup size below, stamped on the trade.
    _refuse = None   # E335: refuse AFTER the try - a failing log write inside it must not be swallowed with the claim already released
    try:
        _bo = opening_gate.below_open_penalty(candidate.symbol, candidate.current_ltp)
        if _bo:
            _penalties["below_open"] = _bo["penalty"]
            if _bo["penalty"] < setup_engine.PENALTY_SKIP:
                _log_policy_soft(candidate, f"OPENING_GATE:BELOW_OPEN:{_bo['pct']:.2f}% under the open (size penalty {_bo['penalty']:.1f}, SOFT)", quality)
            if _bo["penalty"] >= setup_engine.PENALTY_SKIP:
                _refuse = f"OPENING_GATE:BELOW_OPEN_TOO_FAR:{_bo['pct']:.2f}% under the open (penalty {_bo['penalty']:.1f} >= {setup_engine.PENALTY_SKIP:g})"
    except Exception:  # noqa: BLE001
        logger.debug("entry: below-open penalty failed (entry unaffected)", exc_info=True)
    if _refuse:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _refuse, quality=quality)
        return None

    # E273 round 12: the rest of the opening gate (day-high position, opening-range position, previous-day close, Nifty) are SIZE PENALTIES too (OPENING_PARTS_MODE, default
    # penalty). A re-arm entry has waived NEAR_DAY_HIGH / EXTENDED_ABOVE_OR already, so those two give it no penalty. The day-high part joins the round 9 near-day-high penalty
    # as ONE factor (the larger of the two), not two. Missing data still refuses inside reject_reason.
    _refuse = None
    try:
        for _k, _v in opening_gate.parts_penalties(candidate.symbol, candidate.current_ltp).items():
            if rearm and _k in ("near_day_high", "extended_or"):
                continue
            if _k == "gap_down" and _pos_event:          # E285 batch 5: a SOFT gap-down gate still obeys the event rule - a positive event contradicts a gap-down: skipped, as when the gate refused
                _refuse = gap_event.against_reason(_v["why"], quality)
                break
            _penalties[_k] = max(float(_penalties.get(_k) or 0.0), float(_v["penalty"])) if _k == "near_day_high" else float(_v["penalty"])
            _soft_why[_k] = _v["why"]
            if _k in ("gap_down", "near_day_high"):      # the two parts the adaptive policy measures: a SOFT row keeps their scorecard alive
                _log_policy_soft(candidate, f"{_v['why']} (size penalty {float(_v['penalty']):.1f}, SOFT)", quality)
        if not _soft and not _refuse:                                           # SOFT_GATES_MODE=veto skips the total check further down: do it here
            _pt_reject = soft_gates.total_skip_reason(_penalties, soft_gates.skip_limit())
            if _pt_reject:
                _refuse = _pt_reject
    except Exception:  # noqa: BLE001
        logger.debug("entry: opening-gate parts penalties failed (entry unaffected)", exc_info=True)
    if _refuse:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _refuse, quality=quality)
        return None

    # 2026-10-05: stale-tick / slippage / day-gain guard — see _price_guard_reject().
    _drift_soft_msg = None     # round 650: the "sized down" line for the price-guard soft reasons, logged once the last total check has passed
    _drift_soft: dict = {}     # E273 round 33 / 34: an up-chase past ENTRY_MAX_SLIPPAGE_PCT or a day gain past MAX_DAY_GAIN_PCT (each up to its HARD_MULT x the limit) is a size penalty, not a refusal
    price_reject = _price_guard_reject(candidate.symbol, candidate.current_ltp, soft=_drift_soft if _soft else None)
    if price_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", f"PRICE_GUARD:{price_reject}", quality=quality)
        return None
    if _drift_soft:
        for _dk, (_dv, _dwhy) in _drift_soft.items():      # entry_slippage (round 33), day_gain (round 34)
            _penalties[_dk], _soft_why[_dk] = _dv, _dwhy
        _dr_reject = soft_gates.total_skip_reason(_penalties, soft_gates.skip_limit())
        if _dr_reject:
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _dr_reject, quality=quality)
            return None
        # Round 650 (E676): said later, once the total of every penalty has passed its last check (below); the gain-room / VWAP / pre-open-gap
        # penalties are added after this point, and the 19 Nov log showed "sized down instead of refused" and, 1 s later, the refusal for the same pick.
        _drift_soft_msg = ("position-stocks entry: %s price-guard soft reasons sized down instead of refused (%s)", candidate.symbol,
                           "; ".join(f"{k}: {_soft_why[k]}" for k in _drift_soft))
    entry_stage_timer.mark("price_guard")           # round 616: finer stage marks (log only) - the 18 Nov slow skips were one lump "skip_gate_logic"

    # AUDIT FIX (this session): same-symbol re-entry guard — reject buying
    # back into a symbol we just closed at/above the price we exited at,
    # within the cooldown window. See _reentry_guard_reject()'s docstring.
    reentry_reject = _rejected_entry_reject(db, candidate.symbol) or _reentry_guard_reject(
        db, candidate.symbol, candidate.current_ltp, reclaim=bool(_reclaim)
    )
    if reentry_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", reentry_reject, quality=quality)
        return None
    entry_stage_timer.mark("reentry_guard")

    # Compute adaptive levels — pass symbol so range-aware adjustment can
    # read today's intraday high/low from the live tick buffer (session41b).
    levels: AdaptiveLevels = compute_levels(
        candidate.pct_change, candidate.current_ltp, symbol=candidate.symbol
    )

    # 2026-10-19: re-arm entry - stop just under the pullback low (never wider than the adaptive stop, never inside the noise floor).
    if rearm:
        try:
            import dataclasses as _dc
            from execution.dhan_client import round_to_tick as _rtt
            _sp = pullback_rearm.structure_stop_pct(candidate.current_ltp, float(rearm.get("trough") or 0.0), levels.stop_pct)
            if 0 < _sp < levels.stop_pct:
                levels = _dc.replace(levels, stop_pct=_sp, stop_price=_rtt(candidate.current_ltp * (1 - _sp / 100.0)),
                                     basis="pullback_rearm")
        except Exception as _e:  # noqa: BLE001 - keep the adaptive stop
            logger.debug("entry: re-arm stop override failed for %s: %s", candidate.symbol, _e)

    # group 270: inside the opening-gate window a stop tighter than a share of the daily ATR is noise-sized - skip.
    if not rearm:       # E285 round 126: widen a too-tight stop to the stock's own ATR floor (target 2:1 with it) instead of refusing, when it fits SCALP_TARGET_CAP_MAX_PCT
        levels = widen_to_atr_floor(levels, candidate.current_ltp, candidate.symbol)
    _stop_reject = opening_gate.stop_reject(candidate.symbol, levels.stop_pct)
    if _stop_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _stop_reject, quality=quality)
        return None

    # 2026-10-22: reward:risk 1:2 on the FINAL levels (after the target cap and stop floors). ENTRY_MIN_REWARD_RISK, 0 = off.
    _rr_reject = rr_floor.reject_reason(levels)
    if _rr_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _rr_reject, quality=quality)
        return None

    # E251: gain-room gate (orders/gain_room.py): the final stop / target must be realistically reachable today (replayed odds on the stock's own bars and
    # the share of its normal day range left above the price). Fails open.
    _gr_reject = None
    if _soft:
        try:
            _gp = gain_room.penalty(candidate.symbol, candidate.current_ltp, levels.stop_pct, levels.target_pct)
            if _gp:
                _penalties["gain_room"], _soft_why["gain_room"] = _gp["penalty"], _gp["why"]
        except Exception:  # noqa: BLE001
            logger.debug("entry: gain-room penalty failed (entry unaffected)", exc_info=True)
    else:
        _gr_reject = gain_room.reject_reason(candidate.symbol, candidate.current_ltp, levels.stop_pct, levels.target_pct)
    if _gr_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _gr_reject, quality=quality)
        return None

    # E273 round 9: VWAP distance as a soft factor (same cached /quote row, same 09:45 start), then the one refusal left for the four soft gates: the TOTAL of every
    # penalty so far (below the open included) reaching setup_engine.PENALTY_SKIP. A refused chase is still armed for the pullback re-arm, as before.
    if _soft:
        try:
            _vp = vwap_gate.penalty(candidate.symbol, candidate.current_ltp)
            if _vp:
                _penalties["vwap"], _soft_why["vwap"] = _vp["penalty"], _vp["why"]
        except Exception:  # noqa: BLE001
            logger.debug("entry: vwap penalty failed (entry unaffected)", exc_info=True)
        _refuse = None
        try:        # E273 round 10: the pre-open gap block (gap up or down past its own ATR limit / the fixed %) is a penalty too, same window
            _pg = preopen.gap_penalty(candidate.symbol)
            if _pg and _pos_event and gap_event.gap_kind(_pg["why"]) == "down":
                _refuse = gap_event.against_reason(_pg["why"], quality)
                _pg = None
            if _pg and _pos_event and gap_event.gap_kind(_pg["why"]) == "up":
                _gap_waived.append(_pg["why"])                  # explained by the news: no gap penalty, S1 must confirm below
                _pg = None
            if _pg:
                _penalties["preopen_gap"], _soft_why["preopen_gap"] = _pg["penalty"], _pg["why"]
        except Exception:  # noqa: BLE001
            logger.debug("entry: pre-open gap penalty failed (entry unaffected)", exc_info=True)
        if _refuse:
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _refuse, quality=quality)
            return None
        _tot_reject = soft_gates.total_skip_reason(_penalties, soft_gates.skip_limit())
        if _tot_reject:
            if not rearm:
                for _k in ("spike_chase", "near_day_high", "extended_or"):
                    if _k in _soft_why:
                        _arm_pullback(candidate, _soft_why[_k])
                        break
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _tot_reject, quality=quality)
            return None
    if _drift_soft_msg:
        logger.info(*_drift_soft_msg)

    # group280 (plan C3): Dhan 5-level depth - skip a wide spread / thin book before any capital is reserved.
    _depth_reject = depth_gate.reject_reason(candidate.symbol)
    if _depth_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _depth_reject, quality=quality)
        return None
    entry_stage_timer.mark("depth_gate")           # round 616: /depth is asked with wait_s=1.0, so a full second here is the wait, not a fault

    # group427: order-flow numbers for the record (spread, best-5 imbalance, 20-level book). Record only; never raises, never blocks.
    _flow_snap = order_flow.snapshot_json(candidate.symbol, candidate.current_ltp, None)
    # group479 / E273 round 8: opening-range-breakout record (orders/orb_shadow.py): the range, the closed-bar trigger and its volume. LIVE input: setup_engine reads
    # it below as the S1 / S2 trigger. attach() itself never raises and never blocks.
    try:
        _flow_snap = orb_shadow.attach(_flow_snap, candidate.symbol, depth_gate._fresh_quote(candidate.symbol), candidate.current_ltp)
    except Exception:  # noqa: BLE001
        logger.debug("entry: orb_shadow.attach failed (no ORB record, so no S1 / S2 range; entry otherwise unaffected)", exc_info=True)
    # E103: odds of this trade's own stop / target on today's bars (orders/trade_odds.py). Record only; never raises, never blocks.
    try:
        _flow_snap = trade_odds.attach(_flow_snap, candidate.symbol, "LONG", levels.stop_pct, levels.target_pct)
    except Exception:  # noqa: BLE001
        logger.debug("entry: trade_odds.attach failed (record only, entry unaffected)", exc_info=True)
    entry_stage_timer.mark("flow_orb_odds")

    # E272: the rule that took this entry, stamped into flow_json["setup"] (orders/setup_stamp.py). Until setup_engine exists (E273) every entry is the
    # legacy shortlist path. Record only; never raises, never blocks.
    # E273 round 11: an explained gap-up that is very large keeps a half-size penalty; it must be in `_penalties` before the setup engine reads them.
    if _gap_waived:
        try:
            _lp = gap_event.large_gap_penalty(preopen.gap_of(candidate.symbol))
            if _lp:
                _penalties[gap_event.LARGE_KEY] = _lp
        except Exception:  # noqa: BLE001
            logger.debug("entry: large-gap penalty failed (entry unaffected)", exc_info=True)

    # E273 round 2: setup_engine classifies the entry first (SETUP_ENGINE_ENABLED / SETUP_S1_ENABLED). A match (S1_CATALYST_UP) is the stamped reason and sets
    # `_setup_mult`, which shrinks the size below; no match = the legacy stamp and full size (the NO_SETUP refusal waits until S2 / S3 / S4 can fire).
    _setup_mult = None
    _setup_res = None
    # E285 batch 4: the news / earnings check could not be completed and no negative event is known (every negative check already ran in the quality gate) = half size, not a refusal.
    if quality is not None and getattr(quality, "event_unverified", False) and gate_policy.event_half_size():      # E285 batch 5: the policy (or, with no row, the switch) decides
        _eu = float(getattr(config, "QUALITY_GATE_EVENT_UNCHECKED_PENALTY", 1.0) or 0.0)
        if _eu > 0:
            _penalties["event_unchecked"] = _eu
            _log_policy_soft(candidate, "QUALITY_GATE:EVENT_CHECK_UNAVAILABLE: the news / earnings service did not answer, nothing negative known (half size, SOFT)", quality)
    # Round 697: a technical score under MIN_TECHNICAL_SCORE trades at the policy's SOFT size (GATE_POLICY_SOFT_PENALTY, 1.0 = half) once the nightly scorecard moved the gate to SOFT; HARD (the
    # default) already refused it in quality_gate.passes(). The SOFT row uses the refusal's own wording so gate_scorecard keeps measuring "QUALITY_GATE:technical_score".
    try:
        if quality is not None and quality.tech_below_floor() and gate_policy.tech_half_size():
            _tp = gate_policy.soft_penalty()
            if _tp > 0:
                _penalties["tech_low"] = _tp
                _log_policy_soft(candidate, f"QUALITY_GATE:technical_score {float(quality.technical_score):.0f} < floor {float(config.MIN_TECHNICAL_SCORE):.0f} (size penalty {_tp:.1f}, SOFT)", quality)
    except Exception:  # noqa: BLE001
        logger.debug("entry: technical-score SOFT penalty skipped", exc_info=True)
    _pen_early = dict(_penalties)          # E273 round 32: penalties known when the setup engine sizes; later ones (rvol, structure) rescale it below
    try:
        from tz_utils import ist_now as _ist_now
        _now_ist = _ist_now()
        _s1_on, _s2_on, _s3_on = (bool(getattr(config, "SETUP_S1_ENABLED", True)), bool(getattr(config, "SETUP_S2_ENABLED", True)),
                                  bool(getattr(config, "SETUP_S3_ENABLED", True)))
        _allowed = setup_live.allowed_set(s1=_s1_on, s2=_s2_on, s3=_s3_on)
        if getattr(config, "SETUP_ENGINE_ENABLED", True) and _allowed:
            from screening import preopen as _preopen
            entry_stage_timer.mark("pre_setup")
            _quote = depth_gate._fresh_quote(candidate.symbol)
            _gap = _preopen.gap_of(candidate.symbol)
            entry_stage_timer.mark("setup_quote")
            _tape = flow_gate.fetch_verdict(candidate.symbol, "LONG")
            entry_stage_timer.mark("setup_tape")
            # E273 round 5: S2 / S3 facts, S1's sector third and priced_in. Each source is read on its own; a missing fact is never true.
            _inputs = setup_inputs.gather_long(
                symbol=candidate.symbol, price=candidate.current_ltp, now_ts=_now_ist.timestamp(), flow_json_orb=setup_live._load(_flow_snap).get("orb"),
                quote=_quote, gap_pct=_gap, tape=_tape, want_s2=_s2_on, want_s3=_s3_on, top_n=int(getattr(config, "BOARD_LIQUID_TOP_N", 100)))
            # E273 round 35: the slot size ladder (orders/slot_ladder.py): cells with proven results are sized at full size (`promoted`, read by the engine), losing cells are cut below.
            entry_stage_timer.mark("setup_inputs")
            _ladder = slot_ladder.get(db)
            if isinstance(_inputs, dict) and _ladder.get("promoted"):
                _inputs["promoted"] = _ladder["promoted"]
            _gp = gap_rank.pctile(candidate.symbol, _gap)             # E285 round 103: the gap's rank among the stock's own gaps (above the 95th percentile halves the size)
            if _gp is not None:
                _inputs = dict(_inputs) if isinstance(_inputs, dict) else {}
                _inputs["gap_pctile"] = _gp
            _setup_res = setup_live.classify_long(
                symbol=candidate.symbol, price=candidate.current_ltp, now=_now_ist,
                event_polarity=getattr(quality, "event_polarity", None) if quality else None, flow_json=_flow_snap,
                quote=_quote, gap_pct=_gap, tape=_tape, penalties=_penalties, allowed=_allowed, inputs=_inputs, penalty_skip=soft_gates.skip_limit())
            entry_stage_timer.mark("setup_classify")
            if _setup_res and _setup_res.get("id") and _setup_res.get("size_mult") is not None:
                _df = slot_ladder.demote_factor(_setup_res["id"], setup_stamp.time_slot(_now_ist), _ladder)
                if _df < 1.0:
                    _setup_res["size_mult"] = round(max(setup_engine.SIZE_FLOOR, float(_setup_res["size_mult"]) * _df), 4)
                    logger.info("position-stocks entry: %s slot ladder cut the size (%s|%s averages below zero): x%.2f", candidate.symbol, _setup_res["id"], setup_stamp.time_slot(_now_ist), _df)
        if getattr(config, "SETUP_STAMP_ENABLED", True):
            if _setup_res and _setup_res.get("id"):
                _flow_snap = setup_stamp.attach(_flow_snap, setup_stamp.build(
                    setup_id=_setup_res["id"], trigger=_setup_res.get("trigger", ""), confirmations=_setup_res.get("confirmations"),
                    penalties=(_setup_res.get("stamp") or {}).get("penalties"), size_mult=_setup_res.get("size_mult"), now=_now_ist, side="LONG",
                    event=quality))
            else:
                _flow_snap = setup_stamp.attach(_flow_snap, setup_stamp.build(trigger="shortlist", now=_now_ist, side="LONG", penalties=_penalties,
                                                                              size_mult=setup_live.penalty_size(_penalties), event=quality))
        if _setup_res and _setup_res.get("id"):
            _setup_mult = _setup_res.get("size_mult")
            logger.info("position-stocks entry: %s matches %s (%s) size x%s", candidate.symbol, _setup_res["id"], ",".join(_setup_res.get("confirmations") or []), _setup_mult)
        elif _penalties:
            _setup_mult = setup_live.penalty_size(_penalties)           # no setup matched: the penalties alone shrink the size
    except Exception:  # noqa: BLE001
        logger.debug("entry: setup engine / stamp failed (entry unaffected)", exc_info=True)

    # E273 round 11: a gap-up waived for its news is only allowed through S1 (the closed-bar trigger). Any other outcome - another setup, none, or an engine error - refuses
    # with the original gap reason, i.e. exactly what happened before the rule.
    _gu_reject = gap_event.unconfirmed_reason(_gap_waived, (_setup_res or {}).get("id"))
    if _gu_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _gu_reject, quality=quality)
        return None

    # E273 round 5: "no setup, no trade" for longs (NO_SETUP_MODE live; ships off). Only when S1, S2 and S3 can all fire, never for a pullback re-arm or reclaim
    # entry (they carry their own trigger), and an engine error is not a verdict (setup_live.no_setup_refusal). Refused before any capital moves.
    _ns_reject = setup_live.no_setup_refusal(
        _setup_res, mode=getattr(config, "NO_SETUP_MODE", "off"), exempt=bool(rearm) or bool(_reclaim),
        all_enabled=bool(getattr(config, "SETUP_ENGINE_ENABLED", True) and getattr(config, "SETUP_S1_ENABLED", True)
                         and getattr(config, "SETUP_S2_ENABLED", True) and getattr(config, "SETUP_S3_ENABLED", True)))
    if _ns_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _ns_reject, quality=quality)
        return None

    # round 589 / 591: no long before 09:20, then (to 15:30) only a matched setup; was: before 09:30 a long with no setup is refused (16 Nov: both 09:20 no-setup longs hit the stop within minutes). Fails open; OPENING_NO_SETUP_REFUSE=false = off.
    try:
        from tz_utils import ist_now as _ist_now_ons
        _ons_now = _ist_now_ons()
    except Exception:  # noqa: BLE001
        _ons_now = None
    _ons_reject = setup_live.window_no_setup_refusal(
        _setup_res, now=_ons_now, exempt=bool(rearm) or bool(_reclaim), enabled=bool(getattr(config, "OPENING_NO_SETUP_REFUSE", True)),
        until=str(getattr(config, "OPENING_NO_SETUP_UNTIL_IST", "09:45")), since=str(getattr(config, "OPENING_NO_SETUP_SINCE_IST", "09:20")))
    if _ons_reject and not (isinstance(_setup_res, dict) and _setup_res.get("why") in ("error", "walk_error")):
        # round 612: LIVE "OR" rescue (orders/or_live.py): no setup matched, but above VWAP + 2 of (typed positive event, sector top third, order-flow tape up). Fails closed;
        # only from OR_LIVE_SINCE_IST, a few per day; every later hard gate (capital, price guard, depth, circuit, caps) still runs.
        try:
            from orders import or_live as _or_live
            _vw_q = (_quote or {}).get("avg_price") if isinstance(_quote, dict) else None
            _vw_q = float(_vw_q) if _vw_q is not None else None
            _above = (bool(float(candidate.current_ltp) >= _vw_q) if _vw_q and _vw_q > 0 else None)
            _hit_b = _or_live.rule_b(_ons_reject, getattr(quality, "event_polarity", None) if quality else None, _above,
                                     (_inputs or {}).get("sector_third") if isinstance(_inputs, dict) else None, setup_live.tape_sign(_tape))
            if _or_live.allow(_hit_b, _ons_now, key=candidate.symbol):
                _flow_snap = _or_live.stamp(_flow_snap, _hit_b)
                logger.info("OR_LIVE[%s] rule B let the entry through (%s); rescue %d of %d today (budget: %s)", candidate.symbol,
                            "; ".join(f"{k}={v}" for k, v in _hit_b.items() if k != "refused"), _or_live.used_today(), int(getattr(config, "OR_LIVE_MAX_PER_DAY", 4)), _or_live.budget_source())
                _ons_reject = None
        except Exception:  # noqa: BLE001 - fails closed: the refusal stands
            logger.debug("entry: or_live rescue failed (refusal stands)", exc_info=True)
    if _ons_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _ons_reject, quality=quality)
        return None

    # E282 round 76: a stop learned from the setup's own winners (orders/learned_stop.py). Only ever TIGHTER than the stop above, never below the stock's noise floor, the plan's
    # stop until the cell has 30 closed trades. The SIZE below is still worked out from the plan's stop (`_budget_stop_pct`), so a tighter stop lowers the risk and never grows
    # the position. The note is stamped in flow_json["learned_stop"] (record only). Fails open (the levels stay as they were).
    _budget_stop_pct = levels.stop_pct
    try:
        import dataclasses as _dc2
        _ls_levels = _dc2.replace(levels)
        _ls_note = learned_stop.adjust(_ls_levels, candidate.current_ltp, symbol=candidate.symbol, setup=_setup_res, now=_now_ist, db=db, side="LONG")
        if _ls_note:
            levels = _ls_levels
            _flow_snap = learned_stop.stamp(_flow_snap, _ls_note)
            logger.info("position-stocks entry: %s learned stop %s", candidate.symbol, _ls_note)
    except Exception:  # noqa: BLE001
        logger.debug("entry: learned stop failed (entry unaffected)", exc_info=True)

    # E283: a target learned from the setup's own winners (orders/long_target.py). Only ever NEARER than the plan's target, only when the 1:2 floor still holds against the stop
    # above, the plan's target until the cell has 30 closed trades. Stop, size and budget are untouched. Stamped in flow_json["long_target"] (record only). Fails open.
    try:
        import dataclasses as _dc3
        _lt_levels = _dc3.replace(levels)
        _lt_note = long_target.adjust(_lt_levels, candidate.current_ltp, setup=_setup_res, now=_now_ist, db=db)
        if _lt_note:
            if "target_pct" in _lt_note:
                levels = _lt_levels
                logger.info("position-stocks entry: %s learned target %s", candidate.symbol, _lt_note)
            _flow_snap = long_target.stamp(_flow_snap, _lt_note)
    except Exception:  # noqa: BLE001
        logger.debug("entry: learned target failed (entry unaffected)", exc_info=True)

    # E115: Time Machine gate (orders/tm_gate.py). Replays THIS trade's own stop % / target % at this time of day on the stock's recent 5-minute sessions and on
    # made-up sessions; AGAINST (both negative after charges and slippage) refuses the entry. It can only say NO; no data / slow data = no opinion and the
    # entry goes on. TM_GATE_MODE live | log | off. The verdict is stamped into flow_json["tm"] whatever it was. Never raises.
    _tm_reason, _flow_snap = tm_gate.entry_check(candidate.symbol, "LONG", levels.stop_pct, levels.target_pct, candidate.current_ltp, _flow_snap)
    _or_ref: dict = {}      # round 709 (E731): refusals of the OR group (time_machine, order_flow, structure), judged together after the last of them
    if _tm_reason and gate_or.defers("time_machine"):
        _or_ref["time_machine"], _tm_reason = _tm_reason, None
    if _tm_reason:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _tm_reason, quality=quality)
        return None

    # group329: exchange circuit band - skip a stock at / next to its upper circuit (cannot fill, no room for the target) or close to
    # its lower circuit (a stop or the EOD sell may not execute). Reads the same cached /quote row as the depth gate; fails open.
    _circuit_reject = circuit_gate.reject_reason(candidate.symbol, candidate.current_ltp)
    if _circuit_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _circuit_reject, quality=quality)
        return None

    # group330: pre-open gap (09:08 snapshot) - do not chase a big gap-up / catch a big gap-down until the gate window ends. Fails open.
    _gap_reject = None if _soft else preopen.gap_reason(candidate.symbol)   # E273 round 10: a penalty (collected before the total check above) unless SOFT_GATES_MODE=veto
    if _gap_reject and _pos_event:                                           # E273 round 11: veto mode follows the same event-aware rule
        if gap_event.gap_kind(_gap_reject) == "down":
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", gap_event.against_reason(_gap_reject, quality), quality=quality)
            return None
        if gap_event.gap_kind(_gap_reject) == "up" and not gap_event.large_gap_penalty(preopen.gap_of(candidate.symbol)):
            # veto mode runs after the setup engine: S1 has to have matched already, and a very large gap (half-size case) stays refused (no penalty can be added here)
            if not gap_event.unconfirmed_reason([_gap_reject], (_setup_res or {}).get("id")):
                _gap_waived.append(_gap_reject)
                _gap_reject = None
    if _gap_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _gap_reject, quality=quality)
        return None

    # group333: VWAP confirmation - no long below the day's VWAP (or, when ENTRY_VWAP_MAX_EXTENSION_PCT is set, a chase far above it). Same cached /quote
    # row as the depth / circuit gates; fails open.
    _vwap_reject = None if _soft else vwap_gate.reject_reason(candidate.symbol, candidate.current_ltp)   # E273 round 9: a penalty above unless SOFT_GATES_MODE=veto
    if _vwap_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _vwap_reject, quality=quality)
        return None

    # E268: intraday order-flow tape (orders/flow_gate.py): refuses only on a RELIABLE tape with FLOW_GATE_MIN_AGAINST adverse checks of the six-point
    # order-flow checklist; no tape / unreliable / slow = no opinion. FLOW_GATE_MODE live | log | off. Verdict stamped into flow_json["tape"]. Never raises.
    _flow_reject, _flow_snap = flow_gate.entry_check(candidate.symbol, "LONG", _flow_snap)
    if _flow_reject and gate_or.defers("order_flow"):
        _or_ref["order_flow"], _flow_reject = _flow_reject, None
    if _flow_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _flow_reject, quality=quality)
        return None

    # group333: volume / turnover floor - normal daily turnover, today's turnover so far, relative volume (orders/liquidity_gate.py). Cached data only; fails open.
    _liq_reject = liquidity_gate.reject_reason(candidate.symbol, candidate.current_ltp)
    if _liq_reject and str(_liq_reject).startswith("LIQUIDITY_RVOL") and soft_gates.penalty_mode():       # E273 round 31: low relative volume is a size penalty down to LIQUIDITY_RVOL_HARD_FRAC x its floor
        try:
            _rv = liquidity_gate.rvol_ratio(candidate.symbol, candidate.current_ltp)
            _rvp = soft_gates.rvol_penalty(_rv, getattr(config, "ENTRY_MIN_RVOL", 0.35), getattr(config, "LIQUIDITY_RVOL_HARD_FRAC", 0.5))
            if _rvp:
                _penalties["rvol"], _soft_why["rvol"] = _rvp, _liq_reject
                _liq_reject = None
        except Exception:  # noqa: BLE001
            logger.debug("entry: rvol penalty failed (the refusal stands)", exc_info=True)
    if _liq_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _liq_reject, quality=quality)
        return None

    # group336: expiry / pre-holiday / (optionally) Friday session - no NEW entry after the cut-off (orders/calendar_gate.py). Fails open.
    _cal_reject = calendar_gate.entry_block_reason()
    if _cal_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _cal_reject, quality=quality)
        return None

    entry_stage_timer.mark("early_gates")
    # group340: cheap-stock floor (ENTRY_MIN_PRICE, 0 = off) and ordinary-day cut-off (SCALP_ENTRY_CUTOFF_IST, blank = off).
    _min_px = float(getattr(config, "ENTRY_MIN_PRICE", 0.0) or 0.0)
    if _min_px > 0 and 0 < candidate.current_ltp < _min_px:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", f"MIN_PRICE:ltp={candidate.current_ltp:.2f}<{_min_px:.2f}", quality=quality)
        return None
    _cut_reject = calendar_gate.scalp_cutoff_reason()
    if _cut_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _cut_reject, quality=quality)
        return None

    # group336: a large move with no news / catalyst behind it. "block" mode refuses it here; the default "size" mode shrinks it at sizing below.
    _cat_block, _cat_mult = catalyst_gate.decide(candidate.pct_change, getattr(quality, "has_positive_catalyst", None) if quality else None,
                                                  bool(getattr(quality, "bulk_deal_flag", False)) if quality else False)
    if _cat_block:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _cat_block, quality=quality)
        return None

    # group309/370: Market Board chase guard (always live). Refuses an entry that is > BOARD_CHASE_ATR ATRs past
    # its zone; any error fails open. Placed after every existing gate and before capital is reserved.
    _board_reject = board_gate.check(candidate.symbol, candidate.current_ltp)
    if _board_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _board_reject, quality=quality)
        return None
    entry_stage_timer.mark("floor_catalyst_board")

    # group354: daily market-structure gate (orders/structure_gate.py). Live by default; refuses only a clear daily-structure no-go,
    # no / stale data is "no opinion"; fails open. The snapshot is stored on the position.
    _struct_cap: dict = {}
    _struct_pen: dict = {}     # E273 round 32: chase / stretch / room are size penalties (soft_gates.structure_penalties); a bearish or deep-overshoot verdict still refuses
    _struct_reject, _struct_snap = structure_gate.check(candidate.symbol, candidate.current_ltp, capture=_struct_cap,
                                                        penalties=_struct_pen if soft_gates.penalty_mode() else None)
    if _struct_cap:   # group372 (WS-6): one observation row per symbol / IST day (passed + rejected); added to this session, never raises, never changes the entry
        structure_observation.record(db, candidate.symbol, candidate.current_ltp, _struct_cap.get("verdict") or {}, _struct_cap.get("summary"),
                                     _struct_cap.get("gate_mode") or "", bool(_struct_cap.get("enforced")))
    if _struct_reject and gate_or.defers("structure"):
        _or_ref["structure"], _struct_reject = _struct_reject, None
    if _struct_reject:
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", _struct_reject, quality=quality)
        return None
    if _or_ref:      # round 709 (E731): blocked only when too few of the three passed; an out-voted refusal is a size penalty ("or_gate" points)
        _or_blocked, _or_hit, _or_pts, _or_reason = gate_or.evaluate(_or_ref)
        if _or_blocked:
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _or_reason, quality=quality)
            return None
        if _or_pts > 0:
            _penalties["or_gate"] = _or_pts
            _soft_why["or_gate"] = "OR_GATE_GROUP: " + " | ".join(f"{g}: {str(_or_ref[g])[:100]}" for g in _or_hit)
            logger.info("position-stocks entry: %s ENTRY_GATE_OR passed although %s refused (+%.2f penalty points)", candidate.symbol, "+".join(_or_hit), _or_pts)
    entry_stage_timer.mark("structure_gate")
    if _struct_pen:
        _penalties.update(_struct_pen)
        for _k, _pv in _struct_pen.items():
            _soft_why[_k] = f"STRUCTURE:{_k.replace('structure_', '')} penalty {_pv:.2f}"
    # E273 round 32: penalties added after the setup engine ran (round 31 rvol, round 32 structure) were not in its size. Skip on a high total, else rescale the size and the stamp.
    _late_pen = {k: v for k, v in _penalties.items() if k not in _pen_early}
    if _late_pen:
        _late_reject = soft_gates.total_skip_reason(_penalties, soft_gates.skip_limit())
        if _late_reject:
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _late_reject, quality=quality)
            return None
        _new_mult = soft_gates.late_size(_setup_mult, _pen_early, _late_pen, setup_engine.SIZE_FLOOR)
        if _new_mult is not None and _new_mult != _setup_mult:
            _setup_mult = _new_mult
            _flow_snap = setup_stamp.restamp(_flow_snap, _penalties, _setup_mult)
    if _struct_pen:       # round 650: said after the late total check, so it is only logged for an entry that was not refused by it
        logger.info("position-stocks entry: %s structure verdict sized down instead of refused (%s)", candidate.symbol, ", ".join(f"{k} {v:.2f}" for k, v in _struct_pen.items()))

    entry_stage_timer.mark("late_penalties")
    # group469: approve-first mode. OFF unless APPROVE_FIRST_N > 0. While a round is open (the gate settings changed) each automatic entry
    # waits for your approval (POST /approvals/{symbol}/approve). Checked after EVERY other gate (so only an entry that would really go out asks you) and before capital is
    # reserved; the symbol claim is released, so a held symbol costs nothing. The skip row is written once per symbol (the first time it is held); later cycles only set the in-memory reason.
    # Fails open: any error inside the helper lets the entry proceed exactly as before.
    if approve_first.active():
        _ap = approve_first.gate(candidate.symbol, {"price": candidate.current_ltp, "pct_change": round(float(candidate.pct_change), 2),
                                                    "window": candidate.window_label})
        if not _ap["allowed"]:
            _hold_unlock(db, candidate.symbol)
            if _ap.get("new_pending"):
                _log_candidate(db, candidate, "SKIPPED", "APPROVAL_PENDING", quality=quality)
                notifier.notify_fire_and_forget(
                    f"🕵️ <b>Approval needed</b> — {candidate.symbol}\n"
                    f"₹{candidate.current_ltp:.2f} | {candidate.pct_change:+.2f}% over {candidate.window_label}\n"
                    f"Settings changed recently; approve with POST /approvals/{candidate.symbol}/approve "
                    f"({_ap['remaining']} approval(s) left). Not approved within {approve_first.ttl_s() / 60:.0f} min = not bought."
                )
            else:
                _skip_state.reason = "APPROVAL_PENDING"
            return None

    entry_stage_timer.mark("approve_first")
    # E266: conviction score of this entry -> size multiple (None = feature off / too little known = the old fixed size). Never raises.
    _cv = conviction.long_decision(candidate, quality, levels)
    _cv_note = conviction.note(candidate.symbol, "LONG", _cv)
    if _cv:
        logger.info("position-stocks entry: %s %s (%s) parts=%s", candidate.symbol, _cv_note, conviction.known_note(_cv), _cv.get("detail"))

    entry_stage_timer.mark("conviction")
    # Reserve capital (also checks kill switch again in the ledger)
    try:
        from orders import risk_stage as _rs                               # E276 round 56: a proven setup risks more per trade (1.0 = unchanged)
        _risk_mult = _rs.risk_mult_for(db, (_setup_res or {}).get("id"), "LONG")
    except Exception:  # noqa: BLE001
        _risk_mult = 1.0
    entry_stage_timer.mark("risk_mult")
    position_value = _hold_reserve(db, adaptive_stop_pct=_budget_stop_pct, conviction_mult=(_cv or {}).get("mult"), risk_mult=_risk_mult)      # E282: sized from the plan's stop, not a learned tighter one
    entry_stage_timer.mark("reserve_capital")
    if position_value is None:
        _log_candidate(db, candidate, "SKIPPED", "INSUFFICIENT_CAPITAL", quality=quality)
        # FIX (session70): raise instead of returning None so _run_cycle()
        # can fall through to the next quality-passing candidate — the pool
        # may afford a cheaper stock even when it can't afford this one.
        # Release the symbol lock first — same as every other early-return
        # skip path above; leaving it held would block the next cycle from
        # even considering this symbol as a candidate.
        _hold_unlock(db, candidate.symbol)
        raise InsufficientCapitalSkip(
            f"{candidate.symbol}: INSUFFICIENT_CAPITAL — pool cannot size a position"
        )

    # Resolve Dhan security_id
    try:
        security_id = dhan_client.get_security_id(db, candidate.symbol)
    except dhan_client.SecurityNotResolvedError as e:
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", f"SECURITY_NOT_FOUND:{e}", quality=quality)
        return None
    except Exception:
        # Any other lookup failure (Dhan not connected, scrip-master download error, ...) must not
        # leave the ledger reservation and the cross-service symbol lock held forever.
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, candidate.symbol)
        raise

    entry_stage_timer.mark("security_id")
    # Quantity
    # group340: sensible whole-share rounding; skip (not force 1 share) when one share costs far more than the budget.
    quantity = sizing.compute_quantity(position_value, candidate.current_ltp)
    if quantity is None:
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED",
                       f"ONE_SHARE_EXCEEDS_BUDGET:price={candidate.current_ltp:.2f},budget={position_value:.2f}", quality=quality)
        raise InsufficientCapitalSkip(
            f"{candidate.symbol}: ONE_SHARE_EXCEEDS_BUDGET price=₹{candidate.current_ltp:.2f} budget=₹{position_value:.2f}"
        )
    # group283 (plan C3 size-down): do not let the order eat its own touch (off unless ENTRY_BOOK_MAX_SHARE_PCT > 0).
    # group286: then the same against Dhan's 20-level ask book within ENTRY_DEPTH20_SLIP_PCT of the touch (off unless
    # ENTRY_DEPTH20_SLIP_PCT > 0). The second cap sees the quantity left after the first. Both fail open.
    for _cap_fn, _cap_why in (
        (lambda: depth_gate.max_qty_from_book(candidate.symbol, candidate.current_ltp), "best-5 book cap"),
        (lambda: depth_gate.max_qty_from_depth20(candidate.symbol, quantity), "20-level book cap"),
    ):
        _cap_qty = _cap_fn()
        if _cap_qty is not None and quantity > _cap_qty:
            _new_value = _cap_qty * candidate.current_ltp
            logger.info("position-stocks entry: %s sized down %d -> %d shares (%s)",
                        candidate.symbol, quantity, _cap_qty, _cap_why)
            if _new_value < position_value:
                # hand the unused part of the reservation back so the pool does not sit on idle capital
                _hold_release(db, position_value=position_value - _new_value, realized_pnl=0.0)
                position_value = _new_value
            quantity = _cap_qty

    # group330: elevated / spiking India VIX -> smaller position (config.VIX_CAUTION_SIZE_MULT). Cache-only read, 1.0 when VIX is unknown.
    _vix_mult = vix_gate.size_mult()
    if _vix_mult < 1.0 and quantity > 1:
        _vq = max(1, int(quantity * _vix_mult + 0.5))   # group341: nearest share, not floor (x0.9 on 3 shares floored to 2 = a 33% cut)
        if _vq < quantity:
            logger.info("position-stocks entry: %s sized down %d -> %d shares (India VIX x%.2f)",
                        candidate.symbol, quantity, _vq, _vix_mult)
            _vnew = _vq * candidate.current_ltp
            if _vnew < position_value:
                _hold_release(db, position_value=position_value - _vnew, realized_pnl=0.0)
                position_value = _vnew
            quantity = _vq

    # group336: expiry / pre-holiday / Friday session and a no-news big move each shrink the position (separate risks, so they multiply).
    _cal_m = calendar_gate.size_mult()
    _cal_mult = _cal_m * _cat_mult
    if _cal_mult < 1.0 and quantity > 1:
        _cq = max(1, int(quantity * max(0.25, _cal_mult) + 0.5))   # group341: nearest share, not floor
        if _cq < quantity:
            logger.info("position-stocks entry: %s sized down %d -> %d shares (calendar x%.2f, no-news move x%.2f)",
                        candidate.symbol, quantity, _cq, _cal_m, _cat_mult)
            _cnew = _cq * candidate.current_ltp
            if _cnew < position_value:
                _hold_release(db, position_value=position_value - _cnew, realized_pnl=0.0)
                position_value = _cnew
            quantity = _cq

    # group392: half size (OPENING_SIZE_MULT) inside the opening window; 1.0 outside it.
    # round 675: the midday window (MIDDAY_SIZE_MULT, 12:00-14:00) works the same way; the two windows never overlap, and the lower of the two is taken.
    _open_mult = min(opening_protect.size_mult(), midday_size.size_mult())
    if _open_mult < 1.0 and quantity > 1:
        _oq = max(1, int(quantity * _open_mult + 0.5))
        if _oq < quantity:
            logger.info("position-stocks entry: %s sized down %d -> %d shares (%s window x%.2f)",
                        candidate.symbol, quantity, _oq, "midday" if midday_size.active() else "opening", _open_mult)
            _onew = _oq * candidate.current_ltp
            if _onew < position_value:
                _hold_release(db, position_value=position_value - _onew, realized_pnl=0.0)
                position_value = _onew
            quantity = _oq

    # E273 round 2: a matched setup's own size (S1: 0.25 in the 09:20 slot, 0.5 later). The LOWER of it and the opening-window multiplier applies; they do not stack.
    if _setup_mult is not None and quantity > 1:
        _sf = setup_live.extra_factor(_setup_mult, _open_mult)
        if _sf < 1.0:
            _sq = max(1, int(quantity * _sf + 0.5))
            if _sq < quantity:
                logger.info("position-stocks entry: %s sized down %d -> %d shares (setup x%.2f, extra x%.2f on top of opening x%.2f)", candidate.symbol, quantity, _sq, _setup_mult, _sf, _open_mult)
                _snew = _sq * candidate.current_ltp
                if _snew < position_value:
                    _hold_release(db, position_value=position_value - _snew, realized_pnl=0.0)
                    position_value = _snew
                quantity = _sq

    entry_stage_timer.mark("sizing")
    is_first = not gate.first_live_order_done
    if is_first and config.FIRST_LIVE_ORDER_MIN_QTY_OVERRIDE:
        logger.warning(
            "position-stocks: FIRST LIVE SUPER ORDER — forcing qty=1 (was %d) "
            "to observe Dhan's actual response. Disable FIRST_LIVE_ORDER_MIN_QTY_OVERRIDE "
            "once you've confirmed a clean fill.", quantity,
        )
        quantity = 1
    else:
        # group479: minimum whole shares (ENTRY_MIN_QTY, default 3, 0 = off), judged after every sizing step above. 1-2 shares cannot scale out or
        # trail and pay the same fixed costs for less edge. The forced 1-share first live order (branch above) is a probe and is never gated.
        _min_q = cost_gate.effective_min_qty(candidate.current_ltp, levels.target_pct, int(getattr(config, "ENTRY_MIN_QTY", 0) or 0))   # E273 round 6: by cost gate
        if _min_q > 0 and quantity < _min_q:
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", f"MIN_QTY:qty={quantity}<{_min_q}:ltp={candidate.current_ltp:.2f}", quality=quality)
            return None

        # group 218 (review item 5): skip an entry whose target cannot pay for its own round-trip costs. Checked with
        # the quantity that will really trade; the forced 1-share first live order above is a deliberate probe and
        # is not gated. See orders/cost_gate.py (off with SCALP_COST_GATE_ENABLED=0).
        _cost_reject = cost_gate.reject_reason(candidate.current_ltp, quantity, levels.target_pct)
        if _cost_reject:
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", f"COST_GATE:{_cost_reject}", quality=quality)
            return None

        # round 590: cheap-stock friction (one tick vs the stop distance) and dust notional, judged on the final stop and quantity. See orders/penny_gate.py.
        _penny_reject = penny_gate.reject_reason(candidate.current_ltp, levels.stop_pct, quantity)
        if _penny_reject:
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _penny_reject, quality=quality)
            return None

    # BUG FIX (this session): quantity is floored to at least 1 share above
    # (and may be forced to exactly 1 by the first-live-order override) —
    # but reserve_capital() above only ever deducted the risk-SIZED
    # `position_value` from the ledger, which can be SMALLER than what
    # `quantity` shares actually cost (a small pool and/or a high-priced
    # stock). Placing the real order anyway would spend more real rupees
    # than the ledger ever accounted for, silently overstating
    # available_capital afterwards — and since this pool is a
    # software-enforced half of one real, shared Dhan account, that
    # unaccounted overspend can eat into real-trade-service's half without
    # either ledger reflecting it. Reserve the real shortfall (if any)
    # before placing the order; skip the entry if even that isn't
    # available rather than place an order the ledger can't actually back.
    actual_cost = quantity * candidate.current_ltp
    if actual_cost > position_value:
        shortfall = actual_cost - position_value
        if not _hold_reserve_more(db, shortfall):
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            _hold_unlock(db, candidate.symbol)
            _log_candidate(
                db, candidate, "SKIPPED",
                f"INSUFFICIENT_CAPITAL_FOR_MIN_QTY:shortfall={shortfall:.2f}",
                quality=quality,
            )
            # FIX (session70): same as INSUFFICIENT_CAPITAL above — raise so
            # _run_cycle() falls through to a cheaper candidate.
            raise InsufficientCapitalSkip(
                f"{candidate.symbol}: INSUFFICIENT_CAPITAL_FOR_MIN_QTY shortfall=₹{shortfall:.2f}"
            )
        position_value = actual_cost

    entry_stage_timer.mark("cost_checks")
    # E276 round 51: total open risk (this pool + real-trade-service + gap allowance on carried positions) must stay under HEAT_LIMIT_PCT of the combined pool.
    # Fail-open; the forced 1-share first live order is a probe and is not gated. Not symbol-specific: it ends the cycle like the other capital refusals.
    if not (is_first and config.FIRST_LIVE_ORDER_MIN_QTY_OVERRIDE):
        _heat_reject = heat_gate.reject_reason(db, candidate.current_ltp, levels.stop_price, quantity, "LONG", (_setup_res or {}).get("id"), candidate.symbol)
        if _heat_reject:
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            _hold_unlock(db, candidate.symbol)
            _log_candidate(db, candidate, "SKIPPED", _heat_reject, quality=quality)
            return None

    entry_stage_timer.mark("heat_gate")
    # Shared cross-service Dhan account-wide order-rate guard (tracking doc
    # §3.8) — checked here, right before the real Dhan call, not earlier:
    # everything above this point (max positions, capital, security
    # resolution) can still reject a candidate for reasons that have
    # nothing to do with order-rate, and none of those should count against
    # the shared budget. Separate from this service's OWN order budget
    # checked above — Dhan's real account-wide cap is shared with
    # real-trade-service too. Fails open on any error (see
    # shared_order_budget.py's docstring).
    if not shared_order_budget.check_and_reserve(db):
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, candidate.symbol)
        _log_candidate(db, candidate, "SKIPPED", "SHARED_ORDER_BUDGET_EXHAUSTED", quality=quality)
        return None

    entry_stage_timer.mark("order_budget")
    # 2026-10-22: the stop / target were built from the scan price; the MARKET order fills at the price NOW. Move both legs to the freshest tick
    # (same stop % / target %) so a fall since the signal is not a hidden tight stop (IONEXCHANG: stop 0.15 % under the fill, out in 21 s).
    _anchor_live = live_anchor.live_price(candidate.symbol)
    levels, _anchor_drift = live_anchor.reanchor(levels, candidate.current_ltp, _anchor_live)
    _ref_price = _anchor_live if _anchor_drift is not None else candidate.current_ltp
    if _anchor_drift is not None:
        logger.info("entry: %s legs anchored to live ₹%.2f (signal ₹%.2f, %+.2f%%): stop ₹%.2f target ₹%.2f",
                    candidate.symbol, _anchor_live, candidate.current_ltp, _anchor_drift, levels.stop_price, levels.target_price)

    entry_stage_timer.mark("live_anchor")
    _hold_sent()   # E334: from here the order may exist at the broker
    try:   # round 614: a live OR rescue for this symbol is now an order attempt: it stays spent (no refund after this point, whatever happens next)
        from orders import or_live as _or_live_k
        _or_live_k.keep(candidate.symbol)
    except Exception:  # noqa: BLE001 - never stop an entry
        logger.debug("entry: or_live keep failed (rescue stays pending, refunded only on a clean skip)", exc_info=True)
    # Place the order
    dhan_super_order_id = None
    plain_order_id = None
    error_msg = None
    try:
        if config.USE_SUPER_ORDER:
            _e_type, _e_px = dhan_client.long_entry_order(_ref_price, float(levels.target_price), float(levels.stop_price))   # E285 round 100: marketable limit with a slippage cap
            result = dhan_client.place_super_order(
                db,
                is_armed=gate.is_armed,
                security_id=security_id,
                exchange_segment=config.SCALP_EXCHANGE_SEGMENT,
                transaction_type="BUY",
                quantity=quantity,
                order_type=_e_type,
                price=_e_px,        # MARKET: the entry reference price (live tick when the legs were re-anchored); LIMIT: a marketable limit just above it (E285 round 100)
                target_price=levels.target_price,
                stop_loss_price=levels.stop_price,
                trailing_jump=0.0,
                product_type=config.SCALP_PRODUCT_TYPE,
                tag="SCALP",
            )
            dhan_super_order_id = str(result.get("orderId") or result.get("id") or "")
        else:
            # Plain MARKET order fallback
            result = dhan_client.place_order(
                db,
                is_armed=gate.is_armed,
                security_id=security_id,
                exchange_segment=config.SCALP_EXCHANGE_SEGMENT,
                transaction_type="BUY",
                quantity=quantity,
                order_type="MARKET",
                price=0.0,
                product_type=config.SCALP_PRODUCT_TYPE,
                tag="SCALP",
            )
            plain_order_id = str((result or {}).get("orderId") or (result or {}).get("id") or "") or None
    except Exception as e:
        _buy_unknown: list = []
        _rec = _recover_ambiguous_buy(db, e, security_id, quantity, candidate.symbol, unknown=_buy_unknown)
        if _rec is not None:
            dhan_super_order_id, plain_order_id = _rec
            error_msg = None
        else:
            error_msg = str(e)
            _skip_msg = None   # E336: written after the branch work below, best effort
            # AUDIT FIX (2026-09-15): classify the BUY-side rejection too — if
            # Dhan rejects the entry itself as "not allowed to be traded in
            # Intraday", record the restriction immediately so this symbol is
            # filtered out of future cycles before capital is ever reserved for
            # it. Previously, a BUY rejection just fell into the generic
            # ORDER_FAILED path with no diagnosis and no learning.
            if dhan_client.is_security_intraday_restricted_error(error_msg):
                logger.error(
                    "position-stocks entry: BUY rejected — %s is INTRADAY_RESTRICTED "
                    "(T2T/ASM/GSM). Recording restriction to exclude from future cycles. "
                    "Error: %s", candidate.symbol, error_msg,
                )
                try:
                    intraday_eligibility.record_restriction(
                        db, candidate.symbol,
                        detail=f"BUY rejection: {error_msg[:200]}",
                    )
                except Exception as rec_e:
                    logger.warning(
                        "position-stocks entry: could not record restriction for %s: %s",
                        candidate.symbol, rec_e,
                    )
                _hold_release(db, position_value=position_value, realized_pnl=0.0)
                _skip_msg = f"ORDER_FAILED_INTRADAY_RESTRICTED:{error_msg}"
            elif dhan_client.is_intraday_cutoff_error(error_msg):
                logger.warning(
                    "position-stocks entry: BUY rejected — INTRADAY_CUTOFF: exchange window "
                    "closed for today. Will retry tomorrow. Error: %s", error_msg,
                )
                _hold_release(db, position_value=position_value, realized_pnl=0.0)
                # E196: the exchange's intraday window is closed for the rest of today (is_intraday_cutoff_error's own docstring says to stop
                # hammering Dhan). Nothing did: every ~15 s cycle sent another doomed BUY (each one also spends the shared order budget).
                entry_pause.pause_all("INTRADAY_CUTOFF", entry_pause.minutes_left_in_ist_day())
                _skip_msg = f"ORDER_FAILED_INTRADAY_CUTOFF:{error_msg}"
            elif dhan_client.is_insufficient_funds_error(error_msg):
                logger.error(
                    "position-stocks entry: BUY rejected — INSUFFICIENT_FUNDS. "
                    "Error: %s", error_msg,
                )
                _hold_release(db, position_value=position_value, realized_pnl=0.0)
                entry_pause.pause_all("INSUFFICIENT_FUNDS", config.ENTRY_MARGIN_PAUSE_MINUTES)   # group209
                _skip_msg = f"ORDER_FAILED_INSUFFICIENT_FUNDS:{error_msg}"
            elif dhan_client.is_circuit_limit_error(error_msg):
                # 2026-09-15 fix (session41b): "Rate Not Within Ckt Limit X To Y"
                # — the stock has already hit its upper circuit; our BUY price
                # was outside the allowed band.  Retrying at the same price can
                # NEVER succeed this session.  Record it as intraday-restricted
                # (same mechanism as T2T/ASM stocks) so it's excluded from all
                # future cycles today — a stock at upper circuit has no intraday
                # exit room even if the BUY did fill.
                logger.error(
                    "position-stocks entry: BUY rejected — CIRCUIT_LIMIT (stock at upper "
                    "circuit, no intraday exit room). Recording restriction for today. "
                    "Error: %s", error_msg,
                )
                _hold_release(db, position_value=position_value, realized_pnl=0.0)
                try:
                    intraday_eligibility.record_restriction(db, candidate.symbol)
                    logger.info(
                        "position-stocks entry: %s added to intraday-restricted set (circuit limit)",
                        candidate.symbol,
                    )
                except Exception as rec_e:
                    logger.warning(
                        "position-stocks entry: failed to record circuit-limit restriction for %s: %s",
                        candidate.symbol, rec_e,
                    )
                _skip_msg = f"ORDER_FAILED_CIRCUIT_LIMIT:{error_msg}"
            else:
                logger.error("position-stocks entry: order placement failed for %s: %s", candidate.symbol, e)
                _hold_release(db, position_value=position_value, realized_pnl=0.0)
                entry_pause.cooldown_symbol(candidate.symbol, config.ENTRY_ORDER_FAILED_COOLDOWN_MINUTES, error_msg)   # group209
                _skip_msg = f"ORDER_FAILED:{error_msg}"
            # AUDIT FIX (session60): every branch above releases capital on a
            # failed BUY — the symbol claim taken above (before adaptive
            # levels were even computed) must be released here too, or a
            # failed order permanently locks this symbol out for this service
            # (real-trade-service is unaffected either way, since it never
            # held the lock).
            # E336: the BUY definitively failed (or its status is unknown): the SKIPPED row is an audit line, not a gate. A failing log write used to escape here BEFORE the symbol
            # claim was released (or the unknown-BUY cooldown and alert ran), and E334 leaves everything alone once the order step is reached, so the claim stayed held.
            try:
                _log_candidate(db, candidate, "SKIPPED", _skip_msg, quality=quality)
            except Exception as _le:  # noqa: BLE001
                logger.warning("entry: SKIPPED row for %s not written (%s) - claim handling continues", candidate.symbol, _le)
            if _buy_unknown:
                # E177: the BUY errored AND Dhan's order book could not be read, so it may be LIVE (a super order carries its own legs at the
                # broker). Releasing the claim and resting the symbol 5 minutes would let the next cycle buy it a second time. Keep it claimed
                # and rested for the session, and tell the operator.
                entry_pause.cooldown_symbol(candidate.symbol, _UNKNOWN_BUY_COOLDOWN_MIN, f"BUY_STATUS_UNKNOWN:{error_msg}")
                logger.critical("position-stocks entry: %s BUY status UNKNOWN (call errored: %s; Dhan order book unreadable) - symbol stays "
                                "claimed and rested for the session; check Dhan", candidate.symbol, error_msg)
                notifier.notify_fire_and_forget(
                    f"🚨 <b>BUY status UNKNOWN</b> — {candidate.symbol} x{quantity}\n"
                    "The order call errored and Dhan's order book could not be read, so it may be live at the broker. "
                    "Check Dhan for this symbol. No new BUY for it today."
                )
                return None
            _hold_unlock(db, candidate.symbol)
            return None

    entry_stage_timer.mark("dhan_order_call")
    # Mark first-live-order done
    if is_first:
        gate.first_live_order_done = True

    # Order budget increment
    if gate.orders_placed_today_date != today:
        gate.orders_placed_today = 0
        gate.orders_placed_today_date = today
    gate.orders_placed_today += 1
    try:
        db.commit()
    except Exception as e:  # noqa: BLE001 - E332: the BUY is already live; a failed order-count write must not stop the position being recorded
        logger.warning("entry: order-budget count for %s failed (%s)", candidate.symbol, e)
        db.rollback()

    entry_stage_timer.mark("gate_commit")
    # DB record
    pos = ScalpPosition(
        market_state=_ms_current_profile()["market_state"],      # Market Weather stamp
        profile_version=_ms_current_profile()["profile_version"],
        symbol=candidate.symbol,
        dhan_security_id=security_id,
        window_source=candidate.window_label,
        status="OPEN",
        entry_price=_ref_price,                              # live tick when re-anchored (reconcile still corrects it to the real fill)
        signal_price=candidate.current_ltp,                  # group280: slippage = fill vs this
        structure_json=_struct_snap,                          # group354
        flow_json=_flow_snap,                                  # group427
        stop_basis=_stop_basis(levels),                        # group395
        quantity=quantity,
        target_price=levels.target_price,
        stop_price=levels.stop_price,
        adaptive_target_pct=levels.target_pct,
        adaptive_stop_pct=levels.stop_pct,
        # AUDIT FIX (this session — "breakeven stop is dead code"):
        # orders/adaptive.py::compute() has always computed
        # breakeven_trigger_pct but nothing ever saved it — see models.py's
        # comment on this column. Persisted here so
        # orders/breakeven.py::run_breakeven_stop() has something to check
        # unrealized gain against for this position.
        breakeven_trigger_pct=levels.breakeven_trigger_pct,
        dhan_super_order_id=dhan_super_order_id,
        # AUDIT FIX (session22 cont'd): dhan_entry_order_id was declared on
        # the model but never written anywhere, so it was always NULL even
        # though the frontend/API now expose it. Per Dhan's super-order
        # response shape (see reconcile.py's docstring), the top-level
        # orderId of a super order IS the ENTRY_LEG's order id — there is
        # no separate id Dhan issues for it — so it's set equal to
        # dhan_super_order_id here rather than left to default to NULL.
        dhan_entry_order_id=dhan_super_order_id or plain_order_id,
        capital_risked=position_value,
        is_first_live_order=is_first,
        opened_at=datetime.now(timezone.utc),
    )
    if not position_save.save_new_position(db, pos):   # E332: bounded retry; the BUY is live, so on total failure keep capital + claim and alert
        position_save.alert_unrecorded("BUY", candidate.symbol, quantity, dhan_super_order_id or plain_order_id, "database error")
        entry_pause.cooldown_symbol(candidate.symbol, _UNKNOWN_BUY_COOLDOWN_MIN, "POSITION_NOT_RECORDED")
        try:
            _log_candidate(db, candidate, "SKIPPED", f"POSITION_NOT_RECORDED:order={dhan_super_order_id or plain_order_id}", quality=quality)
        except Exception:  # noqa: BLE001
            logger.debug("entry: could not log POSITION_NOT_RECORDED (db down)", exc_info=True)
        return None

    entry_stage_timer.mark("position_commit")
    _nifty = trade_gates.last_nifty_change_pct()
    # E336: the position is saved and the BUY is live - a failing audit-row write must not skip the Telegram alert, the approve-first mark or the fill correction below.
    try:
        _log_candidate(db, candidate, "ENTERED",
                       (f"PULLBACK_REARM:{rearm.get('why', '')} " if rearm else "")
                       + f"SUPER_ORDER={dhan_super_order_id or 'plain_order'}"
                       f" nifty_pct={'n/a' if _nifty is None else f'{_nifty:+.2f}'}"
                       f" stop_pct={levels.stop_pct:.2f} target_pct={levels.target_pct:.2f}"
                       f"{opening_gate.entry_features(candidate.symbol, candidate.current_ltp)}",
                       composite_score=candidate.composite_score,
                       quality=quality)
    except Exception as _le:  # noqa: BLE001
        logger.warning("entry: ENTERED row for %s not written (%s)", candidate.symbol, _le)
        try:
            db.rollback()
        except Exception as _re:  # noqa: BLE001
            logger.debug("entry: rollback after the ENTERED row failed (%s)", _re)
    logger.info(
        "position-stocks ENTERED %s x%d @ ₹%.2f target=₹%.2f stop=₹%.2f "
        "(window=%s score=%.3f super_order=%s)",
        candidate.symbol, quantity, candidate.current_ltp,
        levels.target_price, levels.stop_price,
        candidate.window_label, candidate.composite_score,
        dhan_super_order_id or "N/A",
    )
    # BUG FIX (this session — "no notification got for position stocks
    # order on telegram"): notifier.py has existed since session41 but was
    # ONLY ever called for CRITICAL failures (broker mismatches, dead EOD
    # sells) — a completely normal, successful BUY never notified anyone,
    # unlike real-trade-service's entry_engine.py which notifies on every
    # BUY it sends. Mirrors that message shape (see entry_engine.py's
    # "📤 BUY sent (auto)" notify_async call), best-effort/non-blocking
    # same as every other notifier.py call in this codebase.
    entry_stage_timer.mark("log_candidate_entered")
    notifier.notify_fire_and_forget(
        f"📤 <b>BUY placed</b> — {candidate.symbol} x{quantity}\n"
        f"Entry ₹{candidate.current_ltp:.2f} | Target ₹{levels.target_price:.2f} "
        f"({levels.target_pct:.2f}%) | Stop ₹{levels.stop_price:.2f} ({levels.stop_pct:.2f}%)\n"
        f"Window {candidate.window_label} | Capital ₹{position_value:,.2f} "
        f"| Super Order {dhan_super_order_id or 'N/A'}"
        + (f"\n{_cv_note}" if _cv_note else "")
    )
    approve_first.mark_entered(candidate.symbol, {"qty": quantity, "price": candidate.current_ltp})   # group469
    entry_stage_timer.mark("notify_and_approve")
    _correct_entry_fill_now(db, pos)   # round 186
    entry_stage_timer.mark("fill_correction")
    return pos


def _correct_entry_fill_now(db: Session, pos: ScalpPosition) -> None:
    """Round 186 (issue #6): right after a BUY is placed, read Dhan's real average fill and move entry_price / both legs to it (reconcile.correct_entry_now).
    The estimate the legs were armed from stays wrong for ~1-3 s instead of 10-13 s. Never raises; the reconcile loop is the fallback."""
    try:
        from orders import reconcile
        reconcile.correct_entry_now(db, pos)
    except Exception as e:  # noqa: BLE001
        logger.warning("entry: instant fill read failed for %s (reconcile will correct it): %s", getattr(pos, "symbol", "?"), e)


class InsufficientCapitalSkip(Exception):
    """Raised by attempt_entry() when the skip reason is purely a
    capital-sizing problem (INSUFFICIENT_CAPITAL or
    INSUFFICIENT_CAPITAL_FOR_MIN_QTY) — i.e. the candidate itself is
    fine but the pool cannot currently afford it.

    main.py's _run_cycle() catches this and continues to the next
    quality-passing candidate in rank order instead of ending the cycle,
    fixing the TREL/16x pattern where a cheaper already-vetted candidate
    sat unconsidered every cycle while the pool kept re-trying the one
    expensive stock it could not afford.

    Distinguished from a plain None return (other skip reasons such as
    MAX_POSITIONS, KILL_SWITCH, SECURITY_NOT_FOUND, REENTRY_GUARD) which
    correctly end the cycle — those are not capital-sizing problems and
    retrying the next candidate would not help.
    FIX: session70 audit."""


class ManualEntryRejected(Exception):
    """Raised by attempt_manual_entry() for any rejection the caller (a
    live admin request, not a background scan) should see as an explicit
    error response rather than a silently-logged skip — unlike
    attempt_entry() above (called from the unattended scan loop, where a
    None return + a ScalpCandidateLog row is the right contract)."""


def attempt_manual_entry(
    db: Session,
    symbol: str,
    current_ltp: float,
    quantity: Optional[int] = None,
) -> ScalpPosition:
    """Manual BUY (see _attempt_manual_entry_impl). E334: what the entry holds is released if an unexpected error escapes before the order call."""
    _hold_begin()
    try:
        return _attempt_manual_entry_impl(db, symbol, current_ltp, quantity)
    except Exception as _e:  # noqa: BLE001 - re-raised unchanged
        _hold_cleanup(db, _e)
        raise
    finally:
        _hold_end()


def _attempt_manual_entry_impl(
    db: Session,
    symbol: str,
    current_ltp: float,
    quantity: Optional[int] = None,
) -> ScalpPosition:
    """Manual BUY — an admin picks the symbol (and optionally the exact
    quantity) directly from the dashboard, bypassing the screener/quality
    gate entirely (this IS the "manual control to buy" feature — the
    screener only ever proposes candidates automatically; there was no
    path for an admin to just buy something they're watching).

    Deliberately reuses every safety gate attempt_entry() enforces for an
    automatic candidate — armed check, daily-loss kill switch, per-day
    order budget, max-concurrent-positions cap, adaptive target/stop
    sizing, the shared cross-service Dhan order-rate guard, and the same
    Super Order (or plain MARKET fallback) placement path — so a manual
    BUY is exactly as safe as an automatic one, just skipping the
    window-scan/quality-gate SELECTION step, not any of the RISK checks.

    quantity: if given, sizes the position to exactly this many shares
    (reserving quantity * current_ltp from the ledger) instead of the
    automatic risk-based sizing attempt_entry() uses. Still subject to the
    same available_capital check — an admin can't manually buy more than
    the ledger has free, same as the automatic path can't.

    Raises ManualEntryRejected with a human-readable reason on any
    rejection (armed/kill-switch/budget/capital/security-id/Dhan) instead
    of returning None — this is a live admin action expecting an explicit
    error, not a background scan skip. Returns the created ScalpPosition
    on success.
    """
    gate = _get_gate_state(db)

    if not gate.is_armed:
        raise ManualEntryRejected("Service is not armed — arm it before placing a manual BUY.")

    if gate.daily_loss_kill_switch_tripped:
        raise ManualEntryRejected("Daily loss kill switch is tripped — no new entries today.")

    today = ist_today_str()
    # E220: no manual BUY while the market is closed or after today's one-shot EOD sweep (orders/manual_buy_window.py).
    _window = manual_buy_window.check(gate, today)
    if _window:
        raise ManualEntryRejected(_window)

    if gate.orders_placed_today_date == today and gate.orders_placed_today >= config.DAILY_ORDER_BUDGET:
        raise ManualEntryRejected(f"Daily order budget exhausted ({gate.orders_placed_today}).")

    open_count = _count_open_positions(db)
    if open_count >= config.MAX_CONCURRENT_SCALP_POSITIONS:
        raise ManualEntryRejected(
            f"Max concurrent positions reached ({open_count}/{config.MAX_CONCURRENT_SCALP_POSITIONS})."
        )

    if current_ltp <= 0:
        raise ManualEntryRejected(f"No valid live price for {symbol}.")

    symbol = symbol.strip().upper()

    # group279: refuse a price from a feed that has gone quiet. Checked before the symbol claim so nothing has to be
    # released. The automatic path has had this since 2026-10-05 (_price_guard_reject); the manual route did not.
    _stale = _stale_tick_reject(symbol)
    if _stale:
        raise ManualEntryRejected(f"{symbol}: {_stale}. Wait for a fresh tick (is the market open?) and try again.")

    # E178: an earlier BUY of this symbol errored and Dhan's order book could not be read, so it may be LIVE at the broker. The symbol
    # claim stays ours in that case, and try_claim() treats an already-ours claim as no conflict, so without this check a second
    # click would send a second BUY. Only these reasons block; an ordinary failed-placement rest is still the admin's call to retry.
    _unk = entry_pause.symbol_blocked(symbol)
    if _unk and "_STATUS_UNKNOWN" in _unk:          # BUY_STATUS_UNKNOWN (E177/E178) or SELL_STATUS_UNKNOWN (E180: a live short may exist)
        raise ManualEntryRejected(
            f"{symbol}: an earlier order of it errored and Dhan's order book could not be read, so it may be live at the broker. "
            "Check Dhan for this symbol before placing another BUY (this block clears at the next restart or after the session)."
        )

    # AUDIT FIX (2026-09-18): shared_symbol_lock.try_claim() below returns
    # True whenever the lock is already held by THIS service (an
    # already-ours claim is treated as "not a conflict" — see its own
    # docstring), so it never blocked a second manual BUY of a symbol this
    # service already had an OPEN position in. This service has no
    # pyramiding/averaging-in concept (unlike real-trade-service, which
    # explicitly supports it) — MAX_CONCURRENT_SCALP_POSITIONS also counts
    # positions, not distinct symbols, so two rows for the same symbol
    # silently ate two slots of that cap instead of one. The automatic
    # screener already excludes any symbol with an open position
    # (screening/engine.py filters candidates against open ScalpPosition
    # rows); this closes the same gap for the manual path.
    existing_position = (
        db.query(ScalpPosition)
        .filter(ScalpPosition.symbol == symbol)
        .filter(ScalpPosition.status.in_(("OPEN", "EXIT_LEGS_REJECTED")))
        .first()
    )
    if existing_position is not None:
        raise ManualEntryRejected(
            f"{symbol} already has an open position here (id={existing_position.id}, "
            f"status={existing_position.status}) — this service doesn't support "
            "averaging in. Close the existing position first if you want to re-enter."
        )

    # AUDIT FIX (session60): same cross-service symbol lock as attempt_entry()
    # — a manual BUY is exactly as capable of colliding with a
    # real-trade-service holding as an automatic one, and this is the
    # admin-facing path, so it gets an explicit rejection rather than a
    # silent skip.
    if not _hold_claim(db, symbol):
        raise ManualEntryRejected(
            f"{symbol} is already held by real-trade-service on the shared Dhan "
            "account — buying it here too would create a duplicate broker "
            "position. Close it on the other service first if you want to "
            "re-enter it here."
        )

    # Adaptive levels — pct_change=0.0 since this is a manual pick, not a
    # window-scan signal; compute() falls back to ATR-proxy from the tick
    # buffer when available (the normal case for any actively-traded NSE
    # symbol this service's WS feed has already ticked), and only falls
    # back further to a pct_change-derived stop when the buffer is too
    # thin — see adaptive.py's compute() docstring.
    levels: AdaptiveLevels = compute_levels(0.0, current_ltp, symbol=symbol)

    if quantity is not None:
        if quantity <= 0:
            _hold_unlock(db, symbol)
            raise ManualEntryRejected("quantity must be a positive integer.")
        exact_cost = quantity * current_ltp
        if not _hold_reserve_more(db, exact_cost):
            _hold_unlock(db, symbol)
            raise ManualEntryRejected(
                f"Insufficient capital: need ₹{exact_cost:,.2f} for {quantity} shares of {symbol}."
            )
        position_value = exact_cost
    else:
        position_value = _hold_reserve(db, adaptive_stop_pct=levels.stop_pct)
        if position_value is None:
            _hold_unlock(db, symbol)
            raise ManualEntryRejected("Insufficient available capital (or daily-loss kill switch tripped).")
        quantity = sizing.compute_quantity(position_value, current_ltp)
        if quantity is None:
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            _hold_unlock(db, symbol)
            raise ManualEntryRejected(
                f"One share of {symbol} (₹{current_ltp:,.2f}) costs far more than the risk budget "
                f"(₹{position_value:,.2f}) - entry skipped instead of forcing 1 share."
            )
        actual_cost = quantity * current_ltp
        if actual_cost > position_value:
            shortfall = actual_cost - position_value
            if not _hold_reserve_more(db, shortfall):
                _hold_release(db, position_value=position_value, realized_pnl=0.0)
                _hold_unlock(db, symbol)
                raise ManualEntryRejected(
                    f"Insufficient capital to cover the minimum 1-share order "
                    f"(shortfall ₹{shortfall:,.2f})."
                )
            position_value = actual_cost

    try:
        security_id = dhan_client.get_security_id(db, symbol)
    except dhan_client.SecurityNotResolvedError as e:
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, symbol)
        raise ManualEntryRejected(f"Could not resolve a Dhan security id for {symbol}: {e}")
    except Exception:
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, symbol)
        raise

    if not shared_order_budget.check_and_reserve(db):
        _hold_release(db, position_value=position_value, realized_pnl=0.0)
        _hold_unlock(db, symbol)
        raise ManualEntryRejected("Shared cross-service Dhan order-rate budget exhausted for today.")

    is_first = not gate.first_live_order_done
    dhan_super_order_id = None
    plain_order_id = None
    _hold_sent()   # E334
    try:
        if config.USE_SUPER_ORDER:
            result = dhan_client.place_super_order(
                db,
                is_armed=gate.is_armed,
                security_id=security_id,
                exchange_segment=config.SCALP_EXCHANGE_SEGMENT,
                transaction_type="BUY",
                quantity=quantity,
                order_type="MARKET",
                price=current_ltp,
                target_price=levels.target_price,
                stop_loss_price=levels.stop_price,
                trailing_jump=0.0,
                product_type=config.SCALP_PRODUCT_TYPE,
                tag="MANUAL",
            )
            dhan_super_order_id = str(result.get("orderId") or result.get("id") or "")
        else:
            result = dhan_client.place_order(
                db,
                is_armed=gate.is_armed,
                security_id=security_id,
                exchange_segment=config.SCALP_EXCHANGE_SEGMENT,
                transaction_type="BUY",
                quantity=quantity,
                order_type="MARKET",
                price=0.0,
                product_type=config.SCALP_PRODUCT_TYPE,
                tag="MANUAL",
            )
            plain_order_id = str((result or {}).get("orderId") or (result or {}).get("id") or "") or None
    except Exception as e:
        _buy_unknown: list = []
        _rec = _recover_ambiguous_buy(db, e, security_id, quantity, symbol, unknown=_buy_unknown)
        if _rec is not None:
            dhan_super_order_id, plain_order_id = _rec
        else:
            _hold_release(db, position_value=position_value, realized_pnl=0.0)
            if not _buy_unknown:
                _hold_unlock(db, symbol)
            try:        # E336: audit row only - a failing write must not skip the unknown-BUY cooldown and alert below
                db.add(ScalpCandidateLog(
                    symbol=symbol, window_source="MANUAL", pct_change=0.0,
                    composite_score=None, decision="SKIPPED",
                    reason=f"MANUAL_ORDER_FAILED:{e}",
                ))
                db.commit()
            except Exception as _le:  # noqa: BLE001
                logger.warning("manual entry: SKIPPED row for %s not written (%s)", symbol, _le)
                db.rollback()
            if _buy_unknown:
                # E178: same state as attempt_entry (E177). The BUY errored AND Dhan's order book could not be read, so it may be live
                # with no local position. Keep the symbol claimed, rest it for the session, tell the operator, and say so to the admin.
                entry_pause.cooldown_symbol(symbol, _UNKNOWN_BUY_COOLDOWN_MIN, f"BUY_STATUS_UNKNOWN:{e}")
                logger.critical("position-stocks MANUAL BUY %s status UNKNOWN (call errored: %s; Dhan order book unreadable) - symbol stays "
                                "claimed and rested for the session; check Dhan", symbol, e)
                notifier.notify_fire_and_forget(
                    f"🚨 <b>Manual BUY status UNKNOWN</b> — {symbol} x{quantity}\n"
                    "The order call errored and Dhan's order book could not be read, so it may be live at the broker. "
                    "Check Dhan for this symbol. No new BUY for it today."
                )
                raise ManualEntryRejected(
                    f"The manual BUY of {symbol} errored ({e}) and Dhan's order book could not be read, so the order may be LIVE. "
                    "Check Dhan before doing anything else with this symbol; no new BUY for it is allowed until then."
                )
            raise ManualEntryRejected(f"Dhan rejected the manual BUY: {e}")

    if is_first:
        gate.first_live_order_done = True
    if gate.orders_placed_today_date != today:
        gate.orders_placed_today = 0
        gate.orders_placed_today_date = today
    gate.orders_placed_today += 1
    try:
        db.commit()
    except Exception as e:  # noqa: BLE001 - E332: see attempt_entry
        logger.warning("manual entry: order-budget count for %s failed (%s)", symbol, e)
        db.rollback()

    pos = ScalpPosition(
        market_state=_ms_current_profile()["market_state"],      # Market Weather stamp
        profile_version=_ms_current_profile()["profile_version"],
        symbol=symbol,
        dhan_security_id=security_id,
        window_source="MANUAL",
        status="OPEN",
        entry_price=current_ltp,
        signal_price=current_ltp,                            # group280
        stop_basis=_stop_basis(levels),                      # group395
        quantity=quantity,
        target_price=levels.target_price,
        stop_price=levels.stop_price,
        adaptive_target_pct=levels.target_pct,
        adaptive_stop_pct=levels.stop_pct,
        # this session: same fix as attempt_entry() above — see that
        # ScalpPosition() call's comment.
        breakeven_trigger_pct=levels.breakeven_trigger_pct,
        dhan_super_order_id=dhan_super_order_id,
        dhan_entry_order_id=dhan_super_order_id or plain_order_id,
        capital_risked=position_value,
        is_first_live_order=is_first,
        opened_at=datetime.now(timezone.utc),
    )
    if not position_save.save_new_position(db, pos):   # E332
        position_save.alert_unrecorded("Manual BUY", symbol, quantity, dhan_super_order_id or plain_order_id, "database error")
        entry_pause.cooldown_symbol(symbol, _UNKNOWN_BUY_COOLDOWN_MIN, "POSITION_NOT_RECORDED")
        raise ManualEntryRejected(
            f"The manual BUY of {symbol} went to Dhan (order {dhan_super_order_id or plain_order_id}) but the position could not be saved after "
            "retries. Check Dhan and close it by hand; no new BUY for this symbol is allowed today.")

    try:        # E336: the position is saved and the BUY is live - a failing audit-row write must not turn this into an error for the caller
        db.add(ScalpCandidateLog(
            symbol=symbol, window_source="MANUAL", pct_change=0.0,
            composite_score=None, decision="ENTERED",
            reason=f"MANUAL_BUY:SUPER_ORDER={dhan_super_order_id or 'plain_order'}",
        ))
        db.commit()
    except Exception as _le:  # noqa: BLE001
        logger.warning("manual entry: ENTERED row for %s not written (%s)", symbol, _le)
        db.rollback()

    logger.info(
        "position-stocks MANUAL BUY %s x%d @ ₹%.2f target=₹%.2f stop=₹%.2f super_order=%s",
        symbol, quantity, current_ltp, levels.target_price, levels.stop_price,
        dhan_super_order_id or "N/A",
    )
    notifier.notify_fire_and_forget(
        f"📤 <b>Manual BUY placed</b> — {symbol} x{quantity}\n"
        f"Entry ₹{current_ltp:.2f} | Target ₹{levels.target_price:.2f} "
        f"({levels.target_pct:.2f}%) | Stop ₹{levels.stop_price:.2f} ({levels.stop_pct:.2f}%)\n"
        f"Capital ₹{position_value:,.2f} | Super Order {dhan_super_order_id or 'N/A'}"
    )
    _correct_entry_fill_now(db, pos)   # round 186
    return pos