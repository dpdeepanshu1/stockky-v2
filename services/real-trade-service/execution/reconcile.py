"""execution/reconcile.py — the only place a REAL fill becomes "real" in
this service's own DB.

Placing an order (entry_engine) or sending a SELL (exit_engine) only ever
proves Dhan ACCEPTED the request — never that it filled. This module is
what actually asks Dhan "did it fill", via the read-only, non-arming-gated
dhan_client.get_order_list(), and only then calls
portfolio.record_real_fill / record_real_exit_fill. Runs on the same
manual Run Cycle trigger as everything else in this phase (see main.py's
module note on why there's no background scheduler yet) — call it once
per cycle for REAL, same as check_pending_fills is for DEMO.

Defensive key lookup below: the dhanhq SDK response mirrors Dhan's raw v2
JSON keys, but this hasn't been run against a live sandbox in this session
(see the SDK-version caveat in dhan_client.py's docstring) — prefer
several plausible key names over a hard KeyError, and treat "can't tell"
as "leave it PLACED/PENDING_EXIT for next cycle", never as a fill.
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

import config
import models
from execution import dhan_client
from notifier import notify_async
from portfolio.portfolio import (
    record_real_fill, record_real_exit_fill, import_broker_holdings, holdings_sync_reconcile,
)
from resilience.local_cache import load_snapshot, save_snapshot

logger = logging.getLogger("real-trade-reconcile")

_FILLED_STATUSES = {"TRADED", "COMPLETE", "FILLED", "EXECUTED"}
# Dhan's actual v2 orderStatus for a partial fill is "PART_TRADED"
# (confirmed against the same DhanHQ v2 docs/release notes used for the
# filledQty fix above — the field names on the row are identical to a
# fully-TRADED row: filledQty/averageTradedPrice/remainingQuantity are
# all populated on a PART_TRADED row too). PARTIALLY_FILLED is kept as a
# defensive alternate spelling, same harmless-fallback idiom as
# tradedQuantity below. Unlike _FILLED_STATUSES, a status in this set is
# NOT terminal — the order needs to be checked again next cycle, so it
# must stay out of _DEAD_STATUSES and keep the order eligible in the
# PLACED/PARTIAL query below.
_PARTIAL_STATUSES = {"PART_TRADED", "PARTIALLY_FILLED"}
# E346: "EXPIRED" is one of Dhan's order statuses (a DAY order that reached the close unfilled, or whose validity ran out) and every other dead-status list in this
# service already has it (dhan_client._DEAD_ORDER_STATUSES, broker_stop, entry._CANCEL_TERMINAL_STATUSES). Missing here, an EXPIRED row fell through to "still pending at the
# broker" for ever: a BUY stayed PLACED, and an EXPIRED SELL stayed "in flight", which blocks every other exit for the symbol and keeps _repair_orphaned_pending_exits from
# restoring a PENDING_EXIT position.
_DEAD_STATUSES = {"REJECTED", "CANCELLED", "CANCELED", "EXPIRED"}


def _get(row: dict, *keys, default=None):
    for k in keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    return default


def _reject_reason_text(reason, code, broker_row=None) -> str:
    """Round 714 (E736): the broker's own words for a dead order, ready to append to a log line / event note: ' | broker reason: <text> [<code>]'.
    A dead order whose row carries no reason text says so and lists the row's field names once, so the next time the text can be found (INDORAMA, 3 Dec 2026: three
    SELL rejects, the reason was written nowhere). Plain string work only (no try / except: nothing here can raise); empty string only when there is nothing to say."""
    if reason:
        return f" | broker reason: {str(reason)[:200]}" + (f" [{code}]" if code else "")
    if code:
        return f" | broker reason code: [{code}] (no text)"
    if isinstance(broker_row, dict) and broker_row:
        return " | broker reason: none in the order row (fields: " + ",".join(sorted(str(k) for k in broker_row)[:40]) + ")"
    return ""


def _usable_price(v) -> bool:
    """E324: True only for a finite price above zero. Dhan's order book can show averageTradedPrice as 0
    for an order that has not traded (a present field, not a missing one), and a bad feed can send NaN.
    `fill_price is None` let both through, so new shares could be booked at Rs 0 (a BUY with zero cost,
    or a SELL booked as a total loss that then trips the daily-loss limit) or at NaN. An unusable price
    is treated like a missing one: leave the order open and retry next cycle."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return False
    return math.isfinite(x) and x > 0


# session110: Dhan reports averageTradedPrice to paise (2 dp), so each cumulative
# average carries up to +-0.005 of rounding. Deriving an increment's price from
# two such averages multiplies that noise by (cumulative qty / delta qty), which
# for a tiny increment on a big order can swamp the real correction.
_AVG_PRICE_ROUNDING = 0.005
# Circuit limits cap a single-day move at 20%; an increment price further than
# this from the cumulative average means the broker's cumulative figures are
# inconsistent, so the derived value is discarded.
_MAX_INCREMENT_DEVIATION = 0.25


def _increment_price(order: models.TradeOrder, cum_avg: float, cum_qty: int, delta_qty: int) -> float:
    """Price to book `delta_qty` NEWLY-confirmed shares at.

    Dhan's `averageTradedPrice` is the average of the WHOLE order to date, not
    of the new shares, so booking each increment at it drifts the position's
    average, the cash debit and SELL P&L (5 @ 100 then 5 @ 102 reports a
    cumulative 101 -> the second half used to be booked at 101, not 102).

    The increment's own price is recoverable from two consecutive polls:
        (cum_qty * cum_avg  -  previous cumulative value) / delta_qty
    where the previous cumulative value is `order.broker_fill_notional`.

    Falls back to `cum_avg` — the old behaviour, never worse — whenever the
    derivation isn't trustworthy: first fill (increment == cumulative, exact),
    no stored baseline (order booked before the column existed), a non-finite
    or non-positive result, a correction that is smaller than the paise-rounding
    noise in the two averages, or a result implausibly far from `cum_avg`.
    """
    prev_notional = order.broker_fill_notional
    if prev_notional is None or delta_qty <= 0 or cum_qty <= delta_qty or cum_avg <= 0:
        return cum_avg
    inc = (cum_avg * cum_qty - prev_notional) / delta_qty
    if not math.isfinite(inc) or inc <= 0:
        return cum_avg
    prev_qty = cum_qty - delta_qty
    noise = _AVG_PRICE_ROUNDING * (cum_qty + prev_qty) / delta_qty
    if abs(inc - cum_avg) <= noise:
        return cum_avg
    if abs(inc / cum_avg - 1.0) > _MAX_INCREMENT_DEVIATION:
        return cum_avg
    return round(inc, 4)


async def _book_fill_delta(
    db: Session, order: models.TradeOrder, fill_price: float, delta_qty: int, is_partial: bool,
    cumulative_qty: Optional[int] = None,
) -> None:
    """Book delta_qty NEWLY-confirmed shares for this order into the
    position/account and notify. `delta_qty` must already be the
    incremental amount (fill_qty_cumulative - order.filled_qty_so_far) —
    this function trusts the caller to have done that subtraction; it
    only ever adds, never re-derives, the total.

    Updates order.filled_qty_so_far itself so every caller (the normal
    partial/complete path AND the dead-status-after-partial-fill path)
    gets this bookkeeping for free instead of repeating it."""
    order.filled_qty_so_far = (order.filled_qty_so_far or 0) + delta_qty

    # session110: `fill_price` is the broker's CUMULATIVE average. When the
    # caller supplies the cumulative quantity too, book this increment at its own
    # price and remember the broker's cumulative value for the next poll (set
    # before any commit below so it persists in the same transaction as the fill).
    if cumulative_qty is not None:
        cum_avg = fill_price
        fill_price = _increment_price(order, cum_avg, cumulative_qty, delta_qty)
        order.broker_fill_notional = cum_avg * cumulative_qty

    if order.side == "BUY":
        decision = db.query(models.TradeDecision).filter_by(id=order.decision_id).first()
        # 2026-09-01 fix: previously fell back to a hardcoded 3%/3% stop/
        # target when the decision row couldn't be found (or lacked these
        # fields) — inconsistent with entry_engine's actual flat fallback
        # (FLAT_STOP_PCT/FLAT_TARGET_PCT = 3.2%/6.5%) used everywhere else
        # a stop/target has to be invented without a live ATR read. Reusing
        # those constants here means a rare broken-decision-link case still
        # gets the same risk/reward shape as a normal entry, instead of a
        # tighter, inconsistent one. This should be rare — log it so it's
        # visible rather than a silent, unexplained stop/target on the
        # dashboard.
        from entry_engine.entry import FLAT_STOP_PCT, FLAT_TARGET_PCT
        if decision is not None and decision.proposed_stop is not None:
            stop_price = decision.proposed_stop
        else:
            stop_price = round(fill_price * (1 - FLAT_STOP_PCT / 100.0), 2)
            logger.warning(
                "reconcile: no decision/proposed_stop for order %s (%s) — "
                "using flat %.1f%% fallback stop ₹%.2f instead.",
                order.id, order.symbol, FLAT_STOP_PCT, stop_price,
            )
        if decision is not None and decision.proposed_target is not None:
            target_price = decision.proposed_target
        else:
            target_price = round(fill_price * (1 + FLAT_TARGET_PCT / 100.0), 2)
            logger.warning(
                "reconcile: no decision/proposed_target for order %s (%s) — "
                "using flat %.1f%% fallback target ₹%.2f instead.",
                order.id, order.symbol, FLAT_TARGET_PCT, target_price,
            )
        record_real_fill(db, order, fill_price, delta_qty, stop_price, target_price, is_partial=is_partial)
        if is_partial:
            await notify_async(
                f"🟡 *BUY partial fill* — {order.symbol}\n"
                f"{delta_qty} shares @ ₹{fill_price:.2f} (₹{fill_price * delta_qty:,.2f}) so far\n"
                f"Order {order.filled_qty_so_far}/{order.qty} filled — watching for the rest"
            )
        else:
            await notify_async(
                f"✅ *BUY filled* — {order.symbol}\n"
                f"{delta_qty} shares @ ₹{fill_price:.2f} (₹{fill_price * delta_qty:,.2f})\n"
                f"Stop ₹{stop_price:.2f} · Target ₹{target_price:.2f}"
            )
        return

    # SELL
    # 2026-10-08 (group 260): record the broker-confirmed SELL increment as a TradeFill, exactly like a BUY
    # (record_real_fill does it for entries). Exits used to leave NO trade_fills row, so charges_ledger.report()
    # (which prices orders from trade_fills) never saw a single sell: the cumulative card showed brokerage only
    # for buys and STT / DP / sell-side charges as Rs 0. Done before the position lookup so a sell that has no
    # matching position (booked as "not booked" below) still costs real charges and is still counted. Same
    # transaction as the status/position update that follows (their db.commit()).
    db.add(models.TradeFill(order_id=order.id, qty=delta_qty, price=fill_price,
                            filled_at=datetime.now(timezone.utc)))
    position = db.query(models.TradePosition).filter_by(
        mode="REAL", symbol=order.symbol, status="PENDING_EXIT"
    ).first()
    if position is None:
        # Partial exits never set PENDING_EXIT (see
        # record_real_exit_sent's full=False docstring) — the remainder
        # stays OPEN/PARTIALLY_CLOSED, so look it up by symbol among live
        # positions instead.
        position = db.query(models.TradePosition).filter(
            models.TradePosition.mode == "REAL",
            models.TradePosition.symbol == order.symbol,
            models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED")),
        ).first()
    if position is None:
        logger.warning(
            "reconcile: SELL order %s broker-confirmed %s new shares for %s but no matching REAL "
            "position (OPEN/PARTIALLY_CLOSED/PENDING_EXIT) — fill NOT booked, order status will still "
            "advance so this doesn't get retried forever against a position that isn't there.",
            order.dhan_order_id, delta_qty, order.symbol,
        )
        order.status = "PARTIAL" if is_partial else "FILLED"
        db.commit()
        return

    # 2026-09-15 fix (session40 — see models.py TradePosition.
    # consecutive_exit_failures docstring): a real fill (full or partial)
    # for this position's SELL proves the exit backoff/escalation this
    # counter exists for is no longer needed — reset it the moment any
    # fill is booked, not just on a full CLOSED, so a position that
    # finally gets a partial fill after a rejection streak immediately
    # goes back to normal-cadence retries for its remainder instead of
    # staying in backoff.
    if position.consecutive_exit_failures or position.last_exit_failure_at:
        position.consecutive_exit_failures = 0
        position.last_exit_failure_at = None

    # BUG FIX (2026-08-27): this used to read Dhan's own `remarks` field as
    # "the reason" — broker text, not our trading logic's reason
    # (stop_hit/target_hit_partial/time_stop). Use what exit_engine
    # actually sent instead.
    reason = order.exit_reason or "exit"
    pnl = record_real_exit_fill(db, position, fill_price, delta_qty, str(reason))
    order.status = "PARTIAL" if is_partial else "FILLED"
    db.commit()
    pnl_emoji = "🟢" if pnl >= 0 else "🔴"
    if is_partial:
        await notify_async(
            f"{pnl_emoji} *SELL partial fill* — {order.symbol}\n"
            f"{delta_qty} shares @ ₹{fill_price:.2f}\n"
            f"P&L so far: ₹{pnl:+,.2f} · order {order.filled_qty_so_far}/{order.qty} filled"
        )
    else:
        await notify_async(
            f"{pnl_emoji} *SELL filled* — {order.symbol}\n"
            f"{delta_qty} shares @ ₹{fill_price:.2f}\n"
            f"P&L: ₹{pnl:+,.2f}"
        )


async def _track_exit_failure_and_maybe_alert(
    db: Session, position: models.TradePosition, order: models.TradeOrder, status: str,
    rejection_reason: str | None = None, rejection_code: str | None = None,
) -> None:
    """2026-09-15 fix (session40 — DATAMATICS position 81, 89 consecutive
    REJECTED zero-fill SELL attempts over ~4.5h with no backoff and no
    operator alert — see models.py TradePosition.consecutive_exit_failures
    docstring for the full incident). Called once per dead (REJECTED/
    CANCELLED, zero-fill) SELL. Increments the position's failure streak
    and, once it crosses EXIT_RETRY_ALERT_THRESHOLD (and again on every
    further multiple of it, so a very long stuck streak doesn't go silent
    after the first alert), sends a loud operator notification — repeated
    identical rejections this many times in a row is a signal something
    structural is wrong (wrong order type/price/product reaching the
    broker, a genuinely unsellable position, etc.), not routine broker
    flakiness. exit_engine/exit.py._send_real_sell reads these same two
    fields to back off how often it will even try again.

    2026-09-16 (additive diagnostic): rejection_reason/rejection_code are
    Dhan's own omsErrorDescription/omsErrorCode for this rejection, when the
    broker's response included them (see execution/reconcile.py's capture
    point). Purely informational — included in the alert text so a stuck
    streak's operator alert says WHY, not just HOW MANY, the next time this
    fires live. Both default to None (unchanged behavior) for any caller
    that doesn't have them."""
    position.consecutive_exit_failures = (position.consecutive_exit_failures or 0) + 1
    position.last_exit_failure_at = datetime.now(timezone.utc)
    db.commit()

    n = position.consecutive_exit_failures
    threshold = config.EXIT_RETRY_ALERT_THRESHOLD
    if threshold > 0 and n >= threshold and n % threshold == 0:
        cooldown_seconds = min(
            config.EXIT_RETRY_MAX_COOLDOWN_SECONDS,
            config.EXIT_RETRY_BASE_COOLDOWN_SECONDS * (2 ** (n - 1)),
        )
        reason_line = (
            f"Broker reason: {rejection_reason}{f' [{rejection_code}]' if rejection_code else ''}\n"
            if rejection_reason else ""
        )
        await notify_async(
            f"🚨 *Exit SELL stuck* — {position.symbol}\n"
            f"{n} consecutive broker rejections with ZERO fill (latest: {status}, "
            f"order {order.dhan_order_id}).\n"
            f"{reason_line}"
            f"Backing off to a {cooldown_seconds:.0f}s cooldown before the next retry. "
            f"This many identical rejections in a row usually means something structural "
            f"(wrong order type/price/product reaching the broker, or the position is "
            f"genuinely unsellable right now) — please check manually rather than assume "
            f"it will eventually clear on its own."
        )
        logger.critical(
            "reconcile: position %s (%s) has %d consecutive dead-zero-fill SELL attempts "
            "(latest status=%s, order=%s, broker_reason=%s [%s]) — alerted operator, cooldown=%.0fs",
            position.id, position.symbol, n, status, order.dhan_order_id,
            rejection_reason, rejection_code, cooldown_seconds,
        )


def _restore_orphaned_position(db: Session, position: models.TradePosition, note: str) -> None:
    """Revert a PENDING_EXIT position back to a live status once we know
    its SELL definitively died with zero fill.

    There's no separate "status before PENDING_EXIT" column (see
    record_real_exit_sent — it overwrites status unconditionally when the
    SELL is sent, and full=True is only ever used for the WHOLE open qty,
    never a partial), so the pre-exit status is gone by the time we get
    here. realized_pnl is only ever nonzero after a PRIOR partial-exit fill
    was actually booked for this position (record_real_exit_fill is the
    only writer of it), so its presence is a reliable, already-available
    signal for whether this position was OPEN or PARTIALLY_CLOSED right
    before the now-dead SELL was sent — no schema change needed."""
    restored = "PARTIALLY_CLOSED" if position.realized_pnl else "OPEN"
    position.status = restored
    db.add(models.TradePositionEvent(
        position_id=position.id, event_type="EXIT_ORDER_DEAD",
        detail=f"{note} — restored to {restored} for re-evaluation next cycle",
    ))
    logger.warning(
        "reconcile: position %s (%s) restored from PENDING_EXIT to %s — %s",
        position.id, position.symbol, restored, note,
    )


def _repair_orphaned_pending_exits(db: Session, tally: dict) -> None:
    """Self-heal pass for positions ALREADY stuck at PENDING_EXIT with no
    active SELL order left to reconcile them.

    BUG (found 2026-09-04, dashboard showed ASHOKLEY/ADANIPOWER stuck
    PENDING_EXIT with the reconcile banner reading "checked 0"): the
    per-order loop below only ever revisits an order that's still PLACED/
    PARTIAL. A SELL that died (REJECTED/CANCELLED) at the broker with
    ZERO fill, in a cycle BEFORE this fix existed, already advanced past
    that query — its order.status is permanently REJECTED/CANCELLED now,
    so `pending_orders` never finds it again, and the dead-status branch
    below (which now reverts the position itself the moment an order
    dies) never got the chance to run for it. Its position is left at
    PENDING_EXIT forever: open_positions() excludes that status, so
    exit_engine never re-evaluates it, and nothing ever sells it again —
    a true orphan, invisible to every other part of this pipeline.

    Runs BEFORE the pending_orders early-return so it fires even when
    there is nothing left to check (exactly this bug's symptom), the same
    way _self_heal_orders already self-heals stale PLACED orders on every
    positions/orders read, not just on a manual Run Cycle."""
    orphans = (
        db.query(models.TradePosition)
        .filter(models.TradePosition.mode == "REAL", models.TradePosition.status == "PENDING_EXIT")
        .all()
    )
    fixed = 0
    for pos in orphans:
        still_in_flight = db.query(models.TradeOrder).filter(
            models.TradeOrder.mode == "REAL",
            models.TradeOrder.symbol == pos.symbol,
            models.TradeOrder.side == "SELL",
            models.TradeOrder.status.in_(("PLACED", "PARTIAL")),
            # group322: a resting broker-side stop is not a software exit in flight
            or_(models.TradeOrder.exit_reason.is_(None), models.TradeOrder.exit_reason != "broker_stop"),
        ).first()
        if still_in_flight is not None:
            continue  # genuinely still awaiting the broker — leave it for the loop below
        _restore_orphaned_position(
            db, pos, "no active SELL order found for this PENDING_EXIT position"
        )
        fixed += 1
    if fixed:
        db.commit()
    tally["positions_unstuck"] = fixed


async def _off(fn, *args, **kwargs):
    """round 668 (D7e): one blocking step of reconcile_real_orders (a Dhan HTTP call, a DB query or a commit) in a worker thread, so a
    stalled call no longer freezes the shared event loop (/health, dashboard polls). Steps still run one after another on the same
    Session, so ordering and the caller's locks are unchanged. Kill-switch: RECONCILE_OFF_LOOP=0 runs every step inline as before."""
    if os.environ.get("RECONCILE_OFF_LOOP", "1").strip().lower() in ("0", "false", "no", "off"):
        return fn(*args, **kwargs)
    return await asyncio.to_thread(fn, *args, **kwargs)


def _sent_age_hours(order, now: datetime) -> float:
    """Hours since this order was sent (created_at, not updated_at: a DAY order dies the day it was sent, whatever touched the row since)."""
    ts = order.created_at or order.updated_at
    if ts is None:
        return 0.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0.0, (now - ts).total_seconds() / 3600.0)


def _invisible_order_due(order, now: datetime) -> bool:
    """True for a PLACED / PARTIAL REAL order old enough that it cannot still be live (every order is validity DAY and Dhan's order
    book lists today only). A resting broker-side stop is left alone, exactly as everywhere else."""
    hours = int(getattr(config, "RECONCILE_INVISIBLE_ORDER_HOURS", 24) or 0)
    if hours <= 0 or order.exit_reason == "broker_stop":
        return False
    return _sent_age_hours(order, now) >= hours


async def _retire_invisible_order(db: Session, order: models.TradeOrder, now: datetime, tally: dict) -> bool:
    """A PLACED / PARTIAL order that Dhan's order book no longer lists and that is older than RECONCILE_INVISIBLE_ORDER_HOURS (see
    config). Before this, such an order stayed PLACED for ever (INCIDENT: PINELABS SELL #1390, 10388 minutes): reconcile waited for
    Dhan to list it, Dhan lists only today's orders, and while it stayed PLACED _has_pending_real_sell kept the stop-loss / target
    checks of that symbol switched OFF.

    Closes it as EXPIRED and, for a SELL whose position is PENDING_EXIT, puts the position back under watch. Real money, so:
      * a SELL is closed only when the broker still holds at least the book's shares for the symbol (nothing left the account). If
        the holdings cannot be read, or the broker holds LESS than the book, the sale may have filled: nothing is changed and the
        operator is told once - holdings_sync caps the book qty to the broker's, after which the next pass can close the order;
      * a fill that was never booked is not lost: import_broker_holdings / holdings_sync_reconcile run before this on every cycle.
    Returns True when the order was closed. Never raises (the caller's per-order guard still wraps it)."""
    side = str(order.side or "").upper()
    sym = str(order.symbol or "").upper().strip()
    age_h = _sent_age_hours(order, now)
    positions = []
    if side == "SELL":
        positions = await _off(lambda: db.query(models.TradePosition).filter(
            models.TradePosition.mode == "REAL", models.TradePosition.symbol == order.symbol,
            models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED", "PENDING_EXIT"))).all())
        book_qty = sum(int(p.qty_open or 0) for p in positions)
        try:
            from execution.hourly_reconcile import broker_qty_map
            holdings = await _off(dhan_client.get_holdings, db)
            live = await _off(dhan_client.get_positions, db)
            at_broker = int(broker_qty_map(holdings, live).get(sym, 0))
        except Exception as e:  # noqa: BLE001
            logger.warning("reconcile: stale SELL %s order %s left open - broker holdings unreadable (%s)", sym, order.id, e)
            return False
        if positions and at_broker < book_qty:
            logger.warning("reconcile: stale SELL %s order %s left open - broker holds %d, book %d: it may have filled", sym, order.id, at_broker, book_qty)
            _key = f"stale_sell_unclear_alerted_order_{order.id}"
            if not load_snapshot(db, _key):
                save_snapshot(db, _key, {"alerted_at": str(now)})
                await notify_async(
                    f"⚠️ *Old SELL order cannot be settled by itself* — {sym} order #{order.id}\n"
                    f"Sent about {int(age_h)} h ago and no longer in Dhan's order book. Dhan holds {at_broker} share(s), this book {book_qty}, "
                    "so the sale may have filled. Check Dhan Orders / Holdings; the holdings sync will line the book up with Dhan."
                )
            return False

    unfilled = max(0, int(order.qty or 0) - int(order.filled_qty_so_far or 0))
    order.status = "EXPIRED"
    order.updated_at = now
    db.add(models.TradeOrderEvent(
        order_id=order.id, event_type="EXPIRED",
        detail=(f"Sent {int(age_h)} h ago (DAY order) and no longer in Dhan's order book - it cannot be live. Closed locally with {unfilled} share(s) unfilled"
                + (", the broker still holds the shares" if side == "SELL" else "") + "."),
    ))
    restored = 0
    if side == "SELL" and order.exit_reason != "broker_stop":
        for pos in positions:
            if pos.status == "PENDING_EXIT":
                _restore_orphaned_position(db, pos, f"SELL order {order.dhan_order_id or order.id} is a day old and no longer at Dhan, the shares were never sold")
                restored += 1
    await _off(db.commit)
    tally["stale_orders_closed"] = tally.get("stale_orders_closed", 0) + 1
    tally["positions_unstuck"] = tally.get("positions_unstuck", 0) + restored
    logger.warning("reconcile: stale %s %s order %s (%d h old, not in Dhan's order book) closed as EXPIRED; %d position(s) restored", side, sym, order.id, int(age_h), restored)
    await notify_async(
        f"🧹 *Old {side} order closed* — {sym} order #{order.id}\n"
        f"Sent about {int(age_h)} h ago, no longer in Dhan's order book, so it cannot fill. Marked EXPIRED."
        + ("\nThe position is back under its stop / target watch." if restored else "")
    )
    return True


async def reconcile_real_orders(db: Session) -> dict:
    """One pass over every REAL order still PLACED or PARTIAL, and every
    REAL position PENDING_EXIT. Returns a tally for the cycle summary.

    PARTIAL means the broker has confirmed SOME fill for this order
    (order.filled_qty_so_far > 0, tracked via db.py's additive migration)
    but the order itself hasn't reached a terminal broker status yet —
    unlike FILLED/REJECTED/CANCELLED, it must stay in this query so the
    rest of the fill (or a cancel of the remainder) gets picked up on a
    later cycle instead of silently stopping after the first partial."""
    tally = {"checked": 0, "entries_filled": 0, "partial_fills": 0, "exits_confirmed": 0,
             "dead_orders": 0, "errors": 0, "positions_unstuck": 0, "holdings_imported": 0,
             "ghost_positions_closed": 0, "stale_orders_closed": 0}
    # ADDED (this session — item 5 from the follow-up: "REAL_RECONCILE_MIN_
    # INTERVAL_SECONDS (20s) may need tuning, but I don't have your actual
    # Dhan API latency — worth checking logs for how long reconcile_real_
    # orders calls actually take"). No timing was ever logged, so there was
    # nothing to check. _t0/_log_duration below log every call's wall-clock
    # duration at INFO, from every return path, so a quick log grep
    # ("reconcile_real_orders took") tells you directly whether 20s is
    # enough headroom or needs raising — no more guessing.
    _t0 = time.perf_counter()

    def _log_duration(label: str) -> None:
        logger.info("reconcile_real_orders took %.2fs (%s)", time.perf_counter() - _t0, label)

    await _off(_repair_orphaned_pending_exits, db, tally)   # round 668 (D7e): off the event loop

    # 2026-09-04 fix: pre-existing/manually-bought Dhan holdings (confirmed
    # against a user's Portfolio.csv export — Devyani International,
    # Paradeep Phosphates, Suzlon Energy, Vodafone Idea had no row here at
    # all) were invisible to /positions, /orders, and exit_engine because
    # nothing ever imported them. Runs every cycle, before the
    # pending_orders early-return, same self-heal treatment as the orphan
    # repair above — idempotent (see import_broker_holdings' own
    # already-tracked check), so this is a no-op once a holding is in.
    try:
        # AUDIT FIX (session62): import_broker_holdings is now async — it
        # batch-fetches a live quote per new symbol (for ATR-adaptive
        # stop/target, see its own docstring) via market_feed.get_quotes.
        tally["holdings_imported"] = await import_broker_holdings(db)
    except Exception as e:  # noqa: BLE001 — must never block the rest of the cycle
        logger.warning("reconcile: import_broker_holdings failed: %s", e)

    # 2026-09-08 fix (see portfolio.holdings_sync_reconcile's own docstring
    # for the full incident writeup — Stockky's DB showing 19 OPEN REAL
    # positions against only 4 real Dhan holdings): the mirror-image of
    # import_broker_holdings above. Runs every cycle, same self-heal
    # treatment and same "must never block the cycle" contract.
    try:
        ghost_result = await _off(holdings_sync_reconcile, db)   # round 668 (D7e): broker call + DB sweep off the event loop
        tally["ghost_positions_closed"] = ghost_result["closed"]
        if ghost_result["closed"]:
            await notify_async(
                f"🧹 *Holdings sync* — force-closed {ghost_result['closed']} ghost "
                f"position(s) not found at Dhan (holdings or live positions):\n"
                f"{', '.join(ghost_result['symbols'])}\n"
                f"These were tracked as OPEN here but Dhan's own account doesn't hold "
                f"them — cash refunded, no P&L booked."
            )
    except Exception as e:  # noqa: BLE001 — must never block the rest of the cycle
        logger.warning("reconcile: holdings_sync_reconcile failed: %s", e)

    pending_orders = await _off(lambda: db.query(models.TradeOrder).filter(
        models.TradeOrder.mode == "REAL", models.TradeOrder.status.in_(("PLACED", "PARTIAL"))
    ).all())   # round 668 (D7e)
    if not pending_orders:
        _log_duration("no pending orders")
        return tally

    try:
        broker_orders = await _off(dhan_client.get_order_list, db)   # round 668 (D7e): broker HTTP off the event loop
    except Exception as e:  # noqa: BLE001 — a reconcile failure must never crash the cycle
        logger.warning("reconcile: could not fetch Dhan order list: %s", e)
        tally["errors"] += 1
        _log_duration("order-list fetch failed")
        return tally

    by_id: dict[str, dict] = {}
    for row in broker_orders or []:
        oid = str(_get(row, "orderId", "order_id", default=""))
        if oid:
            by_id[oid] = row

    for order in pending_orders:
        tally["checked"] += 1
        _oid_for_log = order.dhan_order_id
        try:
            _now = datetime.now(timezone.utc)
            if not order.dhan_order_id:
                if _invisible_order_due(order, _now):   # a day-old order that was never given a Dhan id cannot be live either
                    await _retire_invisible_order(db, order, _now, tally)
                continue
            broker_row = by_id.get(str(order.dhan_order_id))
            if broker_row is None:
                if not _invisible_order_due(order, _now):
                    continue  # not visible yet — check again next cycle, never assume
                # Dhan's order book lists today only: ask for this one order by id, and only when Dhan does not know it either
                # close it (see _retire_invisible_order for the safety checks)
                broker_row = await _off(dhan_client.get_order_by_id, db, order.dhan_order_id)
                if broker_row is None:
                    await _retire_invisible_order(db, order, _now, tally)
                    continue

            # 2026-09-15 fix (session40 — see dhan_client.place_order's
            # docstring for the full DATAMATICS incident this complements).
            # dhan_client.place_order already checks this once, right after
            # placement — this is the durable, every-cycle version: for as
            # long as an order stays PLACED/PARTIAL, re-verify on every
            # reconcile pass that Dhan's own order_type/price for it still
            # matches what this service's own record says it sent. Alerted
            # once per order (dedup via the snapshot cache — a mismatch that
            # persists across cycles must not re-alert every single pass).
            broker_order_type = str(
                _get(broker_row, "orderType", "order_type", default="")
            ).upper()
            broker_order_price = _get(broker_row, "price", default=None)
            our_order_type = (order.order_type or "").upper()
            # 2026-09-17 fix: Dhan echoes every MARKET order back in the order
            # book as a "LIMIT" order carrying a computed protection price — this
            # is standard NSE-equity broker behavior (a market order is
            # implemented internally as a protected limit order), not a sign the
            # order was placed differently than intended. It fires on every
            # single market order, so treating it as a mismatch was a permanent
            # false alarm that drowned out any real mismatch. Only alert when the
            # broker's order type diverges in a way our own MARKET->LIMIT mapping
            # doesn't already explain.
            _is_expected_market_to_limit_echo = (
                our_order_type == "MARKET" and broker_order_type == "LIMIT"
            )
            if (
                broker_order_type
                and broker_order_type != our_order_type
                and not _is_expected_market_to_limit_echo
            ):
                _mismatch_key = f"ordertype_mismatch_alerted_order_{order.id}"
                if not load_snapshot(db, _mismatch_key):
                    save_snapshot(db, _mismatch_key, {"alerted_at": str(datetime.now(timezone.utc))})
                    logger.critical(
                        "reconcile: BROKER ORDER TYPE MISMATCH — order %s (%s %s, our record "
                        "says order_type=%s) but Dhan's order book reports orderType=%s "
                        "(price=%s). This order was placed differently than this service "
                        "believes — investigate immediately.",
                        order.dhan_order_id, order.side, order.symbol, order.order_type,
                        broker_order_type, broker_order_price,
                    )
                    await notify_async(
                        f"🚨 *Broker order-type mismatch* — {order.symbol} {order.side}\n"
                        f"order {order.dhan_order_id}: we sent order_type={order.order_type}, "
                        f"but Dhan's own order book reports orderType={broker_order_type} "
                        f"(price={broker_order_price}).\n"
                        f"This means an order is being placed differently than this service "
                        f"believes — please investigate."
                    )

            status = str(_get(broker_row, "orderStatus", "order_status", default="")).upper()

            # DIAGNOSTIC (2026-09-16, additive, no behavior change): capture Dhan's
            # own rejection-reason text when the broker's order-book response
            # includes it, so a REJECTED/CANCELLED order stops being a bare status
            # string with no "why". Field names per Dhan's documented Postback
            # payload schema (https://dhanhq.co/docs/v2/postback/), which uses the
            # same order-object shape as the orderbook GET this module already
            # polls: `omsErrorCode` / `omsErrorDescription`. Not independently
            # reconfirmed that GET /orders echoes these two fields identically to
            # the Postback payload — if they're absent here, `_get` just returns
            # None like it does for any other missing field, so this is purely
            # additive: it can only ADD information to the alert/log/event detail
            # below, never change what already gets logged. Exactly the kind of
            # data point needed to confirm/refute the DATAMATICS SDK MARKET→LIMIT
            # theory and the emergency_gap_down retry-cause question the next
            # time either recurs live.
            rejection_reason = _get(broker_row, "omsErrorDescription", "omsErrorMessage", default=None)
            rejection_code = _get(broker_row, "omsErrorCode", default=None)

            # filledQty is Dhan v2 GET /orders' actual field name (confirmed against
            # DhanHQ v2 docs/release notes: "filledQty, remainingQuantity and
            # averageTradedPrice is available as part of all GET Order APIs").
            # tradedQuantity/traded_quantity — the ONLY keys previously checked here
            # — belong to a different endpoint (v2/trades tradebook, and the old v1
            # orders API), so they never appear on this orderbook response and
            # fill_qty was always None. See this module's docstring update for the
            # full filledQty incident writeup.
            #
            # NOTE on precision: fill_price below is the broker's CUMULATIVE
            # average price for the whole order to date, not the average price
            # of just this delta — Dhan's v2 orderbook doesn't expose a
            # per-poll incremental price, only the tradebook (v2/trades) does,
            # and pulling that in is a bigger change than this fix (flagged as
            # out of scope in the filledQty incident entry). Using the
            # cumulative average as a stand-in for the increment's price is a
            # small, known approximation — it converges to the exact figure
            # once the order finishes, and is materially closer than not
            # booking the partial fill at all.
            fill_price = _get(broker_row, "averageTradedPrice", "average_traded_price", "tradedPrice", default=None)
            fill_qty_cumulative = _get(broker_row, "filledQty", "filled_qty", "tradedQuantity", "traded_quantity", default=None)
            if fill_qty_cumulative is None:
                # Cross-check: quantity - remainingQuantity gives the same number
                # via a second, independent field pair, in case a future SDK/API
                # version ever renames filledQty again.
                qty_total = _get(broker_row, "quantity", "qty", default=None)
                qty_remaining = _get(broker_row, "remainingQuantity", "remaining_quantity", default=None)
                if qty_total is not None and qty_remaining is not None:
                    try:
                        fill_qty_cumulative = int(qty_total) - int(qty_remaining)
                    except (TypeError, ValueError):
                        fill_qty_cumulative = None

            already_booked = order.filled_qty_so_far or 0
            delta_qty = None
            if fill_qty_cumulative is not None:
                try:
                    delta_qty = int(fill_qty_cumulative) - already_booked
                except (TypeError, ValueError):
                    delta_qty = None

            if status in _DEAD_STATUSES:
                # A partial fill can be followed by the REMAINDER being
                # rejected/cancelled (e.g. a day order Dhan auto-cancels at
                # close after only some of it traded) — those already-executed
                # shares are real fills that happened at the broker and must
                # be booked before the order is marked dead, or they'd
                # silently disappear from this system's own books while still
                # sitting in the actual Dhan account/position.
                if delta_qty and delta_qty > 0 and not _usable_price(fill_price):
                    # E171: shares did trade but the broker row carries no price yet. Marking the order dead here would treat it as
                    # a zero-fill (restore the position, count a failure) and lose the fill. Leave it PLACED/PARTIAL; next cycle retries.
                    logger.critical(
                        "reconcile: order %s (%s %s) is %s with %s new filled share(s) but no usable average price (%r) - leaving it open to retry",
                        order.dhan_order_id, order.side, order.symbol, status, delta_qty, fill_price,
                    )
                    continue
                if delta_qty and delta_qty > 0 and _usable_price(fill_price):
                    await _book_fill_delta(db, order, float(fill_price), delta_qty, is_partial=True,
                                           cumulative_qty=int(fill_qty_cumulative))
                    tally["partial_fills"] += 1
                elif (order.side == "SELL" and order.exit_reason != "broker_stop"
                      and not (order.filled_qty_so_far or 0)):
                    # E171: "not filled_qty_so_far" - a SELL that already booked a partial fill in an earlier cycle and is now
                    # cancelled for the rest is NOT a zero-fill rejection. Counting it bumped the exit-failure streak and its
                    # backoff, delaying the sale of the remaining shares, and logged a false "zero fill" note.
                    # group322: a dead broker-side stop (cancelled by us, rejected, expired) is not a failed exit - no
                    # position restore, no failure streak / backoff, no alert; it only gets its status below.
                    # BUG FIX (2026-09-04, see _repair_orphaned_pending_exits'
                    # docstring for the full incident): a SELL that dies with
                    # ZERO fill must not leave its position stuck at
                    # PENDING_EXIT — fix it the moment we learn the order is
                    # dead, in this same cycle, rather than waiting for the
                    # repair pass to catch it as an orphan next time.
                    dead_position = db.query(models.TradePosition).filter_by(
                        mode="REAL", symbol=order.symbol, status="PENDING_EXIT"
                    ).first()
                    if dead_position is None:
                        # Partial exits never set PENDING_EXIT — same
                        # OPEN/PARTIALLY_CLOSED lookup as _book_fill_delta's
                        # SELL branch above, so a dead zero-fill SELL against
                        # the remainder of an already-partially-exited
                        # position still gets its failure streak tracked below.
                        dead_position = db.query(models.TradePosition).filter(
                            models.TradePosition.mode == "REAL",
                            models.TradePosition.symbol == order.symbol,
                            models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED")),
                        ).first()
                    if dead_position is not None:
                        _restore_orphaned_position(
                            db, dead_position,
                            f"SELL order {order.dhan_order_id} came back {status.lower()} with zero fill" + _reject_reason_text(rejection_reason, rejection_code, broker_row),
                        )
                        tally["positions_unstuck"] += 1
                        await _track_exit_failure_and_maybe_alert(
                            db, dead_position, order, status,
                            rejection_reason=rejection_reason, rejection_code=rejection_code,
                        )
                dead_status = "REJECTED" if status == "REJECTED" else ("EXPIRED" if status == "EXPIRED" else "CANCELLED")
                if order.side == "SELL":      # round 714 (E736): every dead SELL logs the broker's reason (or that the row had none)
                    logger.warning("reconcile: SELL %s order %s %s is %s%s", order.symbol, order.dhan_order_id, order.exit_reason or "-", status,
                                   _reject_reason_text(rejection_reason, rejection_code, broker_row) or " | broker reason: unavailable")
                order.status = dead_status
                # BUG FIX (2026-09-18, user-reported: a manually-placed BUY on a
                # T2T/ASM-restricted symbol — e.g. product_type=INTRADAY — got
                # rejected with Dhan's own "not allowed to be traded in
                # Intraday" message, but the symbol was never learned into
                # intraday_eligibility.py's restricted-symbol list, because
                # record_restriction() was only ever called from exit_engine.py
                # (the SELL side, which sees the live exception synchronously).
                # A REJECTED BUY only surfaces here, via reconcile polling the
                # broker order book, so this was the missing call site for
                # buy-side rejections. Applies to any dead order regardless of
                # side — a SELL rejected for this reason gets learned here too,
                # as a harmless duplicate of exit_engine's own recording (same
                # idempotent upsert, see record_restriction's docstring).
                # Best-effort: must never block the dead-order bookkeeping below.
                if dhan_client.is_security_intraday_restricted_error(rejection_reason or ""):
                    try:
                        from intraday_eligibility import record_restriction
                        record_restriction(db, order.symbol, rejection_reason)
                    except Exception as _rie:
                        logger.warning(
                            "reconcile: failed to record intraday restriction for %s (%s) — "
                            "continuing with dead-order bookkeeping anyway.",
                            order.symbol, _rie,
                        )
                note = f" (after {order.filled_qty_so_far} of {order.qty} already filled)" if order.filled_qty_so_far else ""
                # DIAGNOSTIC (2026-09-16): append Dhan's own rejection reason/code
                # when present, additive only — see the capture point above.
                reason_note = f" — {rejection_reason}" if rejection_reason else ""
                code_note = f" [{rejection_code}]" if rejection_code else ""
                db.add(models.TradeOrderEvent(order_id=order.id, event_type=dead_status,
                                               detail=f"Broker reported {status}{note}{reason_note}{code_note}"))
                await _off(db.commit)   # round 668 (D7e)
                tally["dead_orders"] += 1
                continue

            is_partial_status = status in _PARTIAL_STATUSES
            is_complete_status = status in _FILLED_STATUSES
            if not (is_partial_status or is_complete_status):
                continue  # still pending at the broker, nothing confirmed yet

            if fill_price is None or fill_qty_cumulative is None:
                logger.warning("reconcile: order %s reports %s but no fill price/qty — leaving as-is.",
                                order.dhan_order_id, status)
                continue

            if delta_qty is None:
                # session109 FIX: filledQty was present but not a number (the
                # int() above raised) — the fill size is UNKNOWN, not zero.
                # This used to fall into the 'nothing new to book' branch
                # below and stamp a TRADED order FILLED with no position and no
                # cash movement; reconcile only polls PLACED/PARTIAL orders, so
                # that real broker fill was then never looked at again. Treat
                # it exactly like the other unusable-fill cases above (no
                # price / no qty): leave the order as-is and retry next cycle.
                logger.warning(
                    "reconcile: order %s reports %s but filled qty %r is not a number — leaving as-is.",
                    order.dhan_order_id, status, fill_qty_cumulative,
                )
                continue

            if delta_qty <= 0:
                # Nothing NEW to book this pass (e.g. still PART_TRADED at the
                # same cumulative qty as last cycle) — but if the broker has
                # since moved it to a terminal filled status, finalize the
                # order status even though there's no new qty to add. Also
                # guards against a broker-side qty going backwards somehow
                # (delta_qty < 0) being booked as a negative fill.
                if is_complete_status and order.status != "FILLED":
                    order.status = "FILLED"
                    await _off(db.commit)   # round 668 (D7e)
                continue

            if not _usable_price(fill_price):
                # E324: shares traded but the price is 0 / NaN / non-numeric - booking it would create a
                # Rs 0 (or NaN) fill. Same handling as a missing price: stay open, retry next cycle.
                logger.warning(
                    "reconcile: order %s reports %s with %s new filled share(s) but unusable average price %r - leaving as-is.",
                    order.dhan_order_id, status, delta_qty, fill_price,
                )
                continue

            await _book_fill_delta(db, order, float(fill_price), delta_qty, is_partial=is_partial_status,
                                   cumulative_qty=int(fill_qty_cumulative))
            if is_partial_status:
                tally["partial_fills"] += 1
            elif order.side == "BUY":
                tally["entries_filled"] += 1
            else:
                tally["exits_confirmed"] += 1
        except Exception as exc:  # noqa: BLE001 — one poisoned order must never block the rest of the queue
            # AUDIT FIX: an exception here used to escape the whole pass — the caller only logged
            # "self-heal failed", never marked the reconcile done, and the same order failed again at the
            # same point every cycle, so every order queued behind it (incl. SELL confirmations) was
            # never reconciled. Roll back this order's partial writes, count it, and keep going.
            db.rollback()
            tally["errors"] += 1
            logger.error(
                "reconcile: order %s (dhan id %s) failed — skipped this cycle, will retry next: %s",
                getattr(order, "id", "?"), _oid_for_log, exc, exc_info=True,
            )

    _log_duration("completed")
    return tally
