"""kira_view.py - the framework-free half of the read-only /kira routes (E738): key check, rate limit, response shapes.

Standard library only, so it is testable without FastAPI or a database. Nothing here reads or writes anything.
"""
from __future__ import annotations

import hmac
import math
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

MIN_KEY_LEN = 32
RATE_LIMIT_PER_MIN = 30
SYMBOL_PATTERN = r"^[A-Z0-9&_-]{1,20}$"
SYMBOL_RE = re.compile(SYMBOL_PATTERN)
MAX_QUOTE_SYMBOLS = 100
IST = timezone(timedelta(hours=5, minutes=30))


class RateLimiter:
    """At most `limit` calls in any `window` seconds, per process."""

    def __init__(self, limit: int = RATE_LIMIT_PER_MIN, window: float = 60.0):
        self.limit, self.window = limit, window
        self._hits: deque = deque()
        self._lock = threading.Lock()

    def allow(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            while self._hits and now - self._hits[0] >= self.window:
                self._hits.popleft()
            if len(self._hits) >= self.limit:
                return False
            self._hits.append(now)
            return True


def check_key(presented: str, limiter: RateLimiter) -> int:
    """HTTP status for this request: 503 key not set / too short, 401 wrong key, 429 too many, 200 go.
    Only correct keys count against the limit, so a stranger cannot use up KIRA's allowance (nginx limits them)."""
    expected = (os.environ.get("KIRA_READ_KEY") or "").strip()
    if len(expected) < MIN_KEY_LEN:
        return 503
    if not hmac.compare_digest((presented or "").encode("utf-8"), expected.encode("utf-8")):
        return 401
    return 200 if limiter.allow() else 429


def as_of() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _price(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) and v > 0 else None


def portfolio_view(rows: Iterable[Dict[str, Any]], prices: Dict[str, Any]) -> Dict[str, Any]:
    """rows = [{"symbol","qty_open","avg_entry_price","status"}] -> the keys KIRA reads.
    A missing live price gives ltp = pnl = null, and total_pnl = null: no figure is filled in from an older value."""
    out: List[Dict[str, Any]] = []
    total, missing = 0.0, 0
    for r in rows:
        ltp = _price(prices.get(r["symbol"]))
        avg = _price(r.get("avg_entry_price"))
        qty = r.get("qty_open")
        pnl = round((ltp - avg) * qty, 2) if ltp is not None and avg is not None and qty is not None else None
        if pnl is None:
            missing += 1
        else:
            total += pnl
        out.append({"symbol": r["symbol"], "qty": qty, "avg_price": avg, "ltp": ltp, "pnl": pnl, "status": r.get("status")})
    return {"mode": "REAL", "positions": out, "count": len(out), "price_missing": missing,
            "total_pnl": None if missing else round(total, 2)}


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


def parse_symbols(raw: str) -> Optional[List[str]]:
    """"A,B" -> unique symbols; None when empty, too many, or any one is not a plain symbol."""
    out = list(dict.fromkeys(s.strip().upper() for s in (raw or "").split(",") if s.strip()))
    if not out or len(out) > MAX_QUOTE_SYMBOLS or not all(SYMBOL_RE.match(s) for s in out):
        return None
    return out


def quotes_view(cache: Dict[str, Any], symbols: List[str], now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Only the asked symbols of the gateway's bulk quote cache, each with its OWN age (meta.quote_ts), else the cache's age."""
    now_ts = time.time() if now_ts is None else now_ts
    quotes = cache.get("quotes") if isinstance(cache.get("quotes"), dict) else {}
    meta = cache.get("meta") if isinstance(cache.get("meta"), dict) else {}
    stamps = meta.get("quote_ts") if isinstance(meta.get("quote_ts"), dict) else {}
    map_age = _num(cache.get("age_sec"))
    out: Dict[str, Any] = {}
    missing: List[str] = []
    for sym in symbols:
        row = quotes.get(sym) or quotes.get(f"{sym}.NS")
        price = _price((row or {}).get("price")) if isinstance(row, dict) else None
        if price is None:
            missing.append(sym)
            continue
        ts = _num(stamps.get(sym))
        age = max(0, round(now_ts - ts)) if ts else map_age
        out[sym] = {"ltp": price, "previous_close": _num(row.get("previous_close")),
                    "change_pct": _num(row.get("day_change_pct")), "age_sec": age}
    return {"quotes": out, "missing": missing}


def ist_day_start_utc(now: Optional[datetime] = None) -> datetime:
    """Midnight IST of today, as the naive UTC datetime the tables store."""
    now = now or datetime.now(timezone.utc)
    start = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).replace(tzinfo=None)


def today_view(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Positions CLOSED today: [{"symbol","realized_pnl","net_realized_pnl","entry"}]. A total is null when any part of it is unknown."""
    trades = [{"symbol": r["symbol"], "gross_pnl": _num(r.get("realized_pnl")), "net_pnl": _num(r.get("net_realized_pnl")),
               "entry": r.get("entry")} for r in rows]

    def _sum(key: str) -> Optional[float]:
        vals = [t[key] for t in trades]
        return None if any(v is None for v in vals) else round(sum(vals), 2)

    return {"mode": "REAL", "closed": len(trades), "gross_pnl": _sum("gross_pnl"), "net_pnl": _sum("net_pnl"),
            "winners": sum(1 for t in trades if (t["gross_pnl"] or 0) > 0),
            "losers": sum(1 for t in trades if (t["gross_pnl"] or 0) < 0), "trades": trades}


def position_stocks_view(rows: Any) -> Dict[str, Any]:
    """Open rows of position-stocks-service GET /positions, in the keys KIRA reads."""
    out: List[Dict[str, Any]] = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or r.get("status") not in ("OPEN", "EXIT_LEGS_REJECTED"):
            continue
        out.append({"symbol": r.get("symbol"), "side": r.get("side"), "qty": r.get("quantity"), "avg_price": _num(r.get("entry_price")),
                    "ltp": _price(r.get("current_price")), "pnl": _num(r.get("unrealized_pnl")), "status": r.get("status")})
    missing = sum(1 for p in out if p["pnl"] is None)
    return {"positions": out, "count": len(out), "price_missing": missing,
            "total_pnl": None if missing else round(sum(p["pnl"] for p in out), 2)}
