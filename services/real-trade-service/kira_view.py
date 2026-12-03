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
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

MIN_KEY_LEN = 32
RATE_LIMIT_PER_MIN = 30
SYMBOL_PATTERN = r"^[A-Z0-9&_-]{1,20}$"
SYMBOL_RE = re.compile(SYMBOL_PATTERN)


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
