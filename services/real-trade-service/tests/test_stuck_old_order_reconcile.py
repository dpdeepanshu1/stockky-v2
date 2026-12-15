"""
A REAL order sent on an earlier day stayed PLACED for ever (PINELABS SELL #1390, 10388 min): Dhan's order book lists today only, so reconcile never
saw the order again, and while it stayed PLACED the stop-loss / target checks of that symbol were switched off (_has_pending_real_sell).

Reconcile now asks Dhan for the order by id and, when Dhan does not return it either, closes a day-old order as EXPIRED - a SELL only when the
broker still holds the shares. Reuses the harness of test_rt_reconcile.py.

Run from services/real-trade-service:
    python3 -m pytest tests/test_stuck_old_order_reconcile.py -q
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import config
import models
from execution import dhan_client
from execution import reconcile as R
from exit_engine import exit as X
from test_rt_reconcile import cash, env, mk_order, mk_pos, positions, row, run, START_CASH  # noqa: F401


def go(db):
    return run(R.reconcile_real_orders(db))


def old(db, order, hours=24 * 7):
    order.created_at = datetime.now(timezone.utc) - timedelta(hours=hours)
    order.updated_at = order.created_at
    db.commit()
    return order


def broker(monkeypatch, holdings=None, positions_=None, by_id=None, holdings_error=None):
    def get_holdings(db_):
        if holdings_error:
            raise holdings_error
        return holdings or []
    monkeypatch.setattr(dhan_client, "get_holdings", get_holdings)
    monkeypatch.setattr(dhan_client, "get_positions", lambda db_: positions_ or [])
    monkeypatch.setattr(dhan_client, "get_order_by_id", lambda db_, oid: (by_id or {}).get(str(oid)))


def held(sym, qty):
    return [{"tradingSymbol": sym, "totalQty": qty}]


def test_old_sell_missing_from_todays_book_is_closed_and_the_position_goes_back_under_watch(env, monkeypatch):
    db, rig = env
    pos = mk_pos(db, symbol="PINELABS", status="PENDING_EXIT", qty=10)
    o = old(db, mk_order(db, side="SELL", symbol="PINELABS", dhan_id="S1", exit_reason="stop_hit"))
    broker(monkeypatch, holdings=held("PINELABS", 10))
    rig.book = []                                                  # today's order book has nothing
    assert X._has_pending_real_sell(db, "PINELABS")                # the bug: this switched the stop-loss off
    t = go(db)
    assert o.status == "EXPIRED" and pos.status == "OPEN" and pos.qty_open == 10
    assert t["stale_orders_closed"] == 1 and t["positions_unstuck"] == 1 and t["errors"] == 0
    assert not X._has_pending_real_sell(db, "PINELABS")
    assert any("PINELABS" in m and "closed" in m for m in rig.sent)
    assert cash(db) == START_CASH                                  # nothing was sold, no cash moves
    go(db)                                                         # a second pass changes nothing
    assert o.status == "EXPIRED" and pos.status == "OPEN"


def test_old_sell_is_left_alone_when_the_broker_holds_fewer_shares_than_the_book(env, monkeypatch):
    db, rig = env
    pos = mk_pos(db, symbol="PINELABS", status="PENDING_EXIT", qty=10)
    o = old(db, mk_order(db, side="SELL", symbol="PINELABS", dhan_id="S1", exit_reason="stop_hit"))
    broker(monkeypatch, holdings=held("PINELABS", 4))              # 6 shares left the account: the sale may have filled
    t = go(db)
    assert o.status == "PLACED" and pos.status == "PENDING_EXIT" and t["stale_orders_closed"] == 0
    assert len(rig.sent) == 1 and "may have filled" in rig.sent[0]
    go(db)
    assert len(rig.sent) == 1                                      # told once, not every cycle


def test_old_sell_is_left_alone_when_the_holdings_cannot_be_read(env, monkeypatch):
    db, rig = env
    pos = mk_pos(db, symbol="PINELABS", status="PENDING_EXIT", qty=10)
    o = old(db, mk_order(db, side="SELL", symbol="PINELABS", dhan_id="S1", exit_reason="stop_hit"))
    broker(monkeypatch, holdings_error=RuntimeError("dhan down"))
    t = go(db)
    assert o.status == "PLACED" and pos.status == "PENDING_EXIT" and t["stale_orders_closed"] == 0 and t["errors"] == 0


def test_dhan_by_id_answer_wins_over_the_fallback(env, monkeypatch):
    """If Dhan still knows the old order, its real status is used: here it TRADED, so the fill is booked, not thrown away."""
    db, rig = env
    pos = mk_pos(db, symbol="PINELABS", status="PENDING_EXIT", qty=10)
    o = old(db, mk_order(db, side="SELL", symbol="PINELABS", dhan_id="S1", exit_reason="stop_hit"))
    broker(monkeypatch, holdings=held("PINELABS", 10), by_id={"S1": row("S1", status="TRADED", avg=120.0, filled=10)})
    t = go(db)
    assert o.status == "FILLED" and t["exits_confirmed"] == 1 and t["stale_orders_closed"] == 0
    assert pos.status == "CLOSED" and pos.qty_open == 0


def test_dhan_by_id_expired_goes_through_the_normal_dead_order_path(env, monkeypatch):
    db, rig = env
    pos = mk_pos(db, symbol="PINELABS", status="PENDING_EXIT", qty=10)
    o = old(db, mk_order(db, side="SELL", symbol="PINELABS", dhan_id="S1", exit_reason="stop_hit"))
    broker(monkeypatch, by_id={"S1": row("S1", status="EXPIRED", avg=None, filled=0)})
    t = go(db)
    assert o.status == "EXPIRED" and pos.status == "OPEN" and t["dead_orders"] == 1 and t["stale_orders_closed"] == 0


def test_a_fresh_order_missing_from_the_book_still_waits(env, monkeypatch):
    db, rig = env
    o = mk_order(db, dhan_id="O1")                                 # sent just now
    broker(monkeypatch)
    t = go(db)
    assert o.status == "PLACED" and t["stale_orders_closed"] == 0


def test_a_resting_broker_stop_is_never_closed_this_way(env, monkeypatch):
    db, rig = env
    mk_pos(db, symbol="PINELABS", status="OPEN", qty=10)
    o = old(db, mk_order(db, side="SELL", symbol="PINELABS", dhan_id="S1", exit_reason="broker_stop"))
    broker(monkeypatch, holdings=held("PINELABS", 10))
    t = go(db)
    assert o.status == "PLACED" and t["stale_orders_closed"] == 0


def test_old_buy_missing_from_the_book_is_closed(env, monkeypatch):
    db, rig = env
    o = old(db, mk_order(db, dhan_id="B1"), hours=30)
    broker(monkeypatch)
    t = go(db)
    assert o.status == "EXPIRED" and t["stale_orders_closed"] == 1 and positions(db) == [] and cash(db) == START_CASH


def test_old_order_with_no_dhan_id_is_closed_too(env, monkeypatch):
    db, rig = env
    o = old(db, mk_order(db, dhan_id=None), hours=30)
    broker(monkeypatch)
    go(db)
    assert o.status == "EXPIRED"


def test_the_switch_turns_it_off(env, monkeypatch):
    db, rig = env
    monkeypatch.setattr(config, "RECONCILE_INVISIBLE_ORDER_HOURS", 0)
    o = old(db, mk_order(db, dhan_id="B1"))
    broker(monkeypatch)
    go(db)
    assert o.status == "PLACED"


def test_get_order_by_id_never_raises_and_checks_the_id(monkeypatch):
    class C:
        def __init__(self, resp): self.resp = resp
        def get_order_by_id(self, oid):
            if isinstance(self.resp, Exception):
                raise self.resp
            return self.resp
    for resp, want in (({"status": "success", "data": {"orderId": "S1", "orderStatus": "EXPIRED"}}, "S1"),
                       ({"status": "success", "data": [{"orderId": "S1"}]}, "S1"),
                       ({"status": "success", "data": {"orderId": "OTHER"}}, None),
                       ({"status": "failure", "remarks": "not found"}, None),
                       (RuntimeError("boom"), None)):
        monkeypatch.setattr(dhan_client, "_get_sdk_client", lambda db, resp=resp: C(resp))
        got = dhan_client.get_order_by_id(None, "S1")
        assert (got or {}).get("orderId") == want
