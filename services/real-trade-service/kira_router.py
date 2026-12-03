"""kira_router.py - READ-ONLY routes for the KIRA assistant (E738). Public URL: /realtrade/kira/...

GET only: health, portfolio (REAL), today (REAL), positionstocks, quote, quotes, watchlist, signals. Auth = header x-kira-key == KIRA_READ_KEY (32+ characters;
unset = every route answers 503). The key opens these routes and nothing else: it is not an admin login.

Rules for this file:
  * no route other than GET, and no import of anything that places, changes, closes or reconciles an order;
  * the database is only SELECTed from. It does NOT call main.list_positions: that handler first runs _self_heal_orders,
    which for REAL reconciles against Dhan and writes rows.
"""
from __future__ import annotations

import logging
import os

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from starlette.concurrency import run_in_threadpool

import config
import kira_view

logger = logging.getLogger("kira-readonly")

_LIMITER = kira_view.RateLimiter()
_DETAIL = {503: "KIRA_READ_KEY not configured", 401: "unauthorized", 429: "slow down"}


def require_kira_key(x_kira_key: str = Header(default="")) -> None:
    code = kira_view.check_key(x_kira_key, _LIMITER)
    if code != 200:
        raise HTTPException(status_code=code, detail=_DETAIL[code])


router = APIRouter(prefix="/kira", tags=["kira-readonly"], dependencies=[Depends(require_kira_key)])


def _open_real_positions() -> list:
    """One SELECT in its own session; never committed."""
    import models
    from db import get_session_factory

    session = get_session_factory()()
    try:
        rows = (session.query(models.TradePosition)
                .filter(models.TradePosition.mode == "REAL",
                        models.TradePosition.status.in_(("OPEN", "PARTIALLY_CLOSED", "PENDING_EXIT")))
                .order_by(models.TradePosition.symbol)
                .all())
        return [{"symbol": p.symbol, "qty_open": p.qty_open, "avg_entry_price": p.avg_entry_price, "status": p.status} for p in rows]
    finally:
        session.close()


def _closed_today() -> list:
    """REAL positions closed since midnight IST. One SELECT; never committed."""
    import models
    from db import get_session_factory

    session = get_session_factory()()
    try:
        rows = (session.query(models.TradePosition)
                .filter(models.TradePosition.mode == "REAL", models.TradePosition.status == "CLOSED",
                        models.TradePosition.closed_at >= kira_view.ist_day_start_utc())
                .order_by(models.TradePosition.closed_at)
                .all())
        return [{"symbol": p.symbol, "realized_pnl": p.realized_pnl, "net_realized_pnl": p.net_realized_pnl,
                 "entry": p.entry_decision_label} for p in rows]
    finally:
        session.close()


async def _position_stocks_rows() -> list:
    """position-stocks-service's own read route (inside the compose network)."""
    base = (os.getenv("POSITION_STOCKS_URL") or "").strip().rstrip("/") or "http://position-stocks-service:8006"
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(f"{base}/positions")
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, list):
            raise ValueError("unexpected response")
        return data
    except Exception as e:  # noqa: BLE001 - a failure must not read as "no positions"
        logger.warning("kira: position-stocks read failed: %s", e)
        raise HTTPException(status_code=502, detail="position stocks unavailable")


async def _display_prices(symbols: list) -> dict:
    """The dashboard's display-price cache. A failure gives {} (shown as unknown), never an error."""
    if not symbols:
        return {}
    try:
        from market_feed.feed import get_display_prices
        return await get_display_prices(symbols)
    except Exception as e:  # noqa: BLE001
        logger.warning("kira: price lookup failed: %s", e)
        return {}


async def _gateway_get(path: str, params: dict | None = None) -> dict:
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(f"{config.API_GATEWAY_URL.rstrip('/')}{path}", params=params)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise ValueError("unexpected response")
        return data
    except Exception as e:  # noqa: BLE001
        logger.warning("kira: gateway %s failed: %s", path, e)
        raise HTTPException(status_code=502, detail="gateway unavailable")


@router.get("/health")
async def health():
    return {"ok": True, "as_of": kira_view.as_of()}


@router.get("/portfolio")
async def portfolio():
    try:
        rows = await run_in_threadpool(_open_real_positions)
    except Exception as e:  # noqa: BLE001 - a database problem must not read as "no positions"
        logger.warning("kira: position read failed: %s", e)
        raise HTTPException(status_code=503, detail="positions unavailable")
    prices = await _display_prices([r["symbol"] for r in rows])
    return {**kira_view.portfolio_view(rows, prices), "as_of": kira_view.as_of()}


@router.get("/today")
async def today():
    """REAL positions closed today (IST). Partial exits of positions still open are not counted."""
    try:
        rows = await run_in_threadpool(_closed_today)
    except Exception as e:  # noqa: BLE001
        logger.warning("kira: today read failed: %s", e)
        raise HTTPException(status_code=503, detail="trades unavailable")
    return {**kira_view.today_view(rows), "as_of": kira_view.as_of()}


@router.get("/positionstocks")
async def positionstocks():
    return {**kira_view.position_stocks_view(await _position_stocks_rows()), "as_of": kira_view.as_of()}


@router.get("/quotes")
async def quotes(symbols: str = Query(..., max_length=2200)):
    """Cached bhav of up to 100 symbols, comma separated. The whole cache is too big for KIRA to read."""
    wanted = kira_view.parse_symbols(symbols)
    if wanted is None:
        raise HTTPException(status_code=422, detail="symbols: 1-100 comma separated NSE symbols")
    cache = await _gateway_get("/data-feed/bulk-cache")
    return {**kira_view.quotes_view(cache, wanted), "as_of": kira_view.as_of()}


@router.get("/quote")
async def quote(symbol: str = Query(..., pattern=kira_view.SYMBOL_PATTERN)):
    prices = await _display_prices([symbol])
    return {"symbol": symbol, "ltp": prices.get(symbol), "as_of": kira_view.as_of()}


@router.get("/watchlist")
async def watchlist():
    data = await _gateway_get("/watchlist")
    return {"symbols": data.get("symbols") or [], "as_of": kira_view.as_of()}


@router.get("/signals")
async def signals():
    """The stored Hot Picks of the last 24 hours (the one signal list Stockky keeps and serves)."""
    data = await _gateway_get("/stockky-hot/table", {"hours": 24})
    return {"source": "hot_picks_24h", "signals": (data.get("rows") or [])[:20], "as_of": kira_view.as_of()}
