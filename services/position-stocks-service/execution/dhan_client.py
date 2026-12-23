"""
execution/dhan_client.py — THE ONLY module in position-stocks-service
allowed to hold a decrypted Dhan credential or call Dhan's API.

DUPLICATED from real-trade-service/execution/dhan_client.py on purpose
(see config.py module docstring for the isolation rationale) — the
tick-rounding, security-id cache, and _clean_security_id logic below are
copied verbatim because they encode real, hard-won fixes (see the
2026-09-07 comments) that this service needs exactly as much as
real-trade-service does. Divergence from here on is additive only
(place_super_order/modify/cancel), never a "simplified" rewrite of the
proven parts.

Credentials: read via auth/dhan_credentials_ro.py — this service NEVER
saves or refreshes a Dhan token itself. See that module's docstring.

Two defense-in-depth layers, same convention as real-trade-service:
  1. Every mutating call re-checks `is_armed` itself.
  2. Read-only calls (funds, positions, super-order list) are NOT gated by
     arming.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import warnings
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional

import httpx
from sqlalchemy.orm import Session

import config
import notifier
from auth import dhan_credentials_ro
from execution import order_rate

logger = logging.getLogger("position-stocks-dhan-client")

# ── Security master cache (symbol -> Dhan security_id) ─────────────────────
_SECURITY_CACHE_TTL_SECONDS = 24 * 60 * 60
_security_cache: dict[str, str] = {}
_security_cache_loaded_at: float = 0.0
# E241b: when the list could not be loaded (cache still empty) the next orders must not each start another ~100 MB download inside the order path.
# After a failed load, get_security_id answers from the empty cache for this long, then tries again (the background warm task retries too).
_SECURITY_LOAD_RETRY_AFTER_FAILURE_S = 60.0
_security_load_failed_at: float = 0.0
# E259: symbols the Dhan list holds only OUTSIDE series EQ (BE / BZ / SM ...), so a miss can say "listed, but not tradable here" instead of "not found";
# and a throttle for the one forced re-load a miss may trigger (the 24 h cache can lag a fresh list).
_security_other_series: dict[str, str] = {}
_security_miss_reload_at: float = 0.0
_SECURITY_MISS_RELOAD_MIN_S = 1800.0


def _norm_series(v) -> str:
    """E259: a blank SEM_SERIES read through pandas is NaN and str(nan) == 'nan', which the series filter (EQ or blank) then rejected - a normal NSE
    equity row with an empty series vanished from the cache. Blank-like values now count as blank, exactly as the CSV fallback path already treated them."""
    t = str(v).strip() if v is not None else ""
    return "" if t.lower() in ("nan", "none", "null") else t
_security_collision_count = 0

NSE_EQ_SEGMENT = "NSE_EQ"
TICK_SIZE = 0.05
_TICK_SIZE_DEC = Decimal("0.05")
_VALID_ORDER_TYPES = {"MARKET", "LIMIT", "STOP_LOSS", "STOP_LOSS_MARKET"}

# SESSION41 FIX (STATUS.md open item #5 — "TICK_SIZE is hardcoded to 0.05
# for all stocks"): confirmed against NSE's actual price-linked tick
# circular (effective 2024-06-10, revised 2025-04-15) that this WAS wrong
# for any candidate priced below ₹250 (real tick ₹0.01, not ₹0.05) and for
# anything above ₹1,000 (real tick coarser than ₹0.05). Duplicated
# verbatim from real-trade-service/execution/dhan_client.py's identical
# session41 fix, per this module's own duplication-on-purpose convention
# (see this file's top docstring) — see that file's comment for the full
# source citation and the "best-effort from live price, not NSE's monthly-
# review closing price" caveat.
_TICK_SIZE_BANDS: list[tuple[float, float]] = [
    (250.0, 0.01),
    (1000.0, 0.05),
    (5000.0, 0.10),
    (10000.0, 0.50),
    (20000.0, 1.00),
    (float("inf"), 5.00),
]


def tick_size_for_price(price: float) -> float:
    """Best-effort NSE price-band tick size for `price` — see
    _TICK_SIZE_BANDS' comment above. Falls back to the flat TICK_SIZE
    default for anything non-numeric or <= 0."""
    try:
        price_f = float(price)
    except (TypeError, ValueError):
        return TICK_SIZE
    if price_f <= 0:
        return TICK_SIZE
    for upper_bound, band_tick in _TICK_SIZE_BANDS:
        if price_f < upper_bound:
            return band_tick
    return TICK_SIZE


def round_to_tick(price: float, tick_size: Optional[float] = None) -> float:
    """Round `price` to the nearest valid exchange tick, in Decimal (not
    binary float) end-to-end — see real-trade-service's dhan_client.py
    2026-09-07 fix comment for why binary float rounding can still fail
    Dhan's tick-multiple check on a price that looks perfectly clean. When
    `tick_size` is not given, it is resolved from `price`'s own NSE price
    band (session41 fix) instead of always using the flat ₹0.05 default."""
    try:
        price_f = float(price)
        if price_f <= 0:
            return price_f
        resolved_tick = tick_size if tick_size is not None else tick_size_for_price(price_f)
        if resolved_tick <= 0:
            return price_f
        price_dec = Decimal(str(price_f))
        tick_dec = Decimal(str(resolved_tick))
        ticks = (price_dec / tick_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        result = (ticks * tick_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return float(result)
    except (TypeError, ValueError, InvalidOperation):
        return price


# group 412 (2026-10-16): STOP orders must carry an exchange-valid price whatever the security's real tick is.
# Live failure: a Railtel delivery stop at 243.59 was rejected 86 times with "EXCH:16283: The order price is not multiple of the
# tick size" - the <=250 band above assumes a 0.01 tick, which the exchange did not accept for that stock. A multiple of 0.05 is
# also a multiple of 0.01, so stop/trigger prices are rounded on a tick of AT LEAST 0.05 (coarser bands above 1,000 unchanged).
# Deliberately limited to stop / trigger prices; entry, target and super-order math keep tick_size_for_price() unchanged.
STOP_MIN_TICK = 0.05


def stop_tick_for_price(price: float) -> float:
    """Tick used for stop / trigger prices: the price band's tick, but never finer than STOP_MIN_TICK."""
    return max(float(tick_size_for_price(price)), STOP_MIN_TICK)


def round_stop_to_tick(price: float) -> float:
    """round_to_tick() with the STOP_MIN_TICK floor (see above). Non-positive / invalid input comes back unchanged."""
    try:
        price_f = float(price)
    except (TypeError, ValueError):
        return price
    if price_f <= 0:
        return price_f
    return round_to_tick(price_f, tick_size=stop_tick_for_price(price_f))


def is_valid_tick_price(price: float, tick_size: Optional[float] = None) -> bool:
    """`tick_size` resolves from `price`'s own NSE price band when not
    given (session41 fix), matching round_to_tick."""
    try:
        price_f = float(price)
        resolved_tick = tick_size if tick_size is not None else tick_size_for_price(price_f)
        price_dec = Decimal(str(price_f))
        tick_dec = Decimal(str(resolved_tick))
        if price_dec <= 0 or tick_dec <= 0:
            return True
        remainder = (price_dec / tick_dec) % 1
        return remainder == 0
    except (TypeError, ValueError, InvalidOperation):
        return False


class SecurityNotResolvedError(Exception):
    pass


class DhanNotConnectedError(Exception):
    pass


class DhanNotArmedError(Exception):
    pass


class DhanNoOrderIdError(RuntimeError):
    """E182: Dhan answered an order placement with success but no order id. The order may or may not exist at the broker, so this
    is classed as AMBIGUOUS (is_ambiguous_placement_error): every caller then looks Dhan's order book up before calling the order
    failed, instead of recording a position with no order id (which no reconcile path can follow)."""


def _require_order_id(result, what: str) -> dict:
    """E182: the placement result when it carries an order id, else DhanNoOrderIdError. Pure."""
    if isinstance(result, dict):
        oid = result.get("orderId") or result.get("order_id") or result.get("id")
        if oid and str(oid).strip():
            return result
    raise DhanNoOrderIdError(f"{what}: Dhan answered success but returned no order id (response data: {str(result)[:160]}) - the order may or may not exist")


def _get_sdk_client(db: Session):
    """Build a fresh dhanhq SDK client from real-trade-service's stored (and
    owned) credentials, read via dhan_credentials_ro.

    SDK version compatibility (2026-09-13, session 8):
      dhanhq <2.1  — constructor is dhanhq(client_id, access_token)
      dhanhq ≥2.1  — constructor is dhanhq(DhanContext(client_id, access_token))
    We probe for DhanContext first (the new style); if it doesn't exist we fall
    back to the old two-arg form. This keeps the code forward-compatible while
    still working with pinned 2.0.2 in environments that haven't upgraded."""
    creds = dhan_credentials_ro.get_decrypted_credentials(db)
    if creds is None:
        raise DhanNotConnectedError(
            "No Dhan credentials found — connect Dhan in real-trade-service "
            "first (position-stocks-service shares the same account/credentials "
            "and never manages its own)."
        )
    client_id, access_token = creds
    try:
        from dhanhq import dhanhq  # noqa: PLC0415
    except ImportError as e:
        raise RuntimeError("dhanhq SDK not installed — check requirements.txt") from e
    try:
        from dhanhq import DhanContext  # noqa: PLC0415 — dhanhq ≥2.1
        return dhanhq(DhanContext(client_id, access_token))
    except ImportError:
        # dhanhq <2.1 (e.g. pinned 2.0.2) — old two-arg positional form
        return dhanhq(client_id, access_token)


def _release_connection(db: Session) -> None:
    """group 267 (2026-10-09): hand this session's pooled DB connection back BEFORE a slow Dhan HTTP call.

    A Session keeps its connection (an open transaction) from the first query until commit / rollback / close, so a
    read-only route that read the credentials and then waited on Dhan held one of the pool's few connections for the
    whole broker round trip. With the pool at 2 + 2 and a dashboard that fires ~10 requests at once, a slow Dhan answer
    left POST /cycle/run waiting 30 s for a free connection and failing with "QueuePool limit of size 2 overflow 2
    reached" (HTTP 500). Only used by read-only callers (``release_db=True``): it is a no-op when the session has any
    pending change, so it can never discard work. Never raises."""
    try:
        if db.new or db.dirty or db.deleted:
            return
        db.rollback()
    except Exception:  # noqa: BLE001
        logger.debug("position-stocks: releasing the DB connection before the Dhan call failed (ignored)", exc_info=True)


def _extract_data(response: dict, key: str = "data"):
    if not isinstance(response, dict):
        return response
    if response.get("status") == "failure":
        remarks = response.get("remarks", "")
        if isinstance(remarks, dict):
            msg = remarks.get("error_message", str(remarks))
        else:
            msg = str(remarks)
        try:                                                    # E285 round 95: a refusal for the source IP pauses new entries and alerts once (orders/ip_guard.py); never raises
            from orders import ip_guard
            ip_guard.on_rejection(f"{msg} {remarks if isinstance(remarks, dict) else ''}")
        except Exception as _e:  # noqa: BLE001
            logger.debug("dhan_client: ip_guard.on_rejection skipped (%s)", _e)      # E285 round 98: logged, no longer silent (the group322 pin); the real error is raised below
        raise RuntimeError(f"Dhan API error: {msg}")
    return response.get(key)


_TRAILING_FLOAT_SUFFIX_RE = re.compile(r"^(\d+)\.0+$")


def _clean_security_id(raw: str) -> str:
    raw = (raw or "").strip()
    m = _TRAILING_FLOAT_SUFFIX_RE.match(raw)
    return m.group(1) if m else raw


def _add_security(fresh: dict[str, str], sym: str, sec_id_raw: str) -> None:
    global _security_collision_count
    sec_id = _clean_security_id(sec_id_raw)
    if not sym or not sec_id:
        return
    if sym in fresh and fresh[sym] != sec_id:
        _security_collision_count += 1
        logger.warning(
            "Security master has 2+ distinct security_ids for symbol '%s' "
            "(keeping first seen: %s, ignoring: %s).", sym, fresh[sym], sec_id,
        )
        return
    fresh[sym] = sec_id


def _fetch_security_list_quiet(client):
    """group190 (item 18): dhanhq's fetch_security_list reads Dhan's ~100 MB scrip CSV with pandas and, on every
    load, prints "DtypeWarning: Columns (...) have mixed types" from inside the SDK. Harmless (we only read a few
    string columns), so it is silenced for this one call; every other warning is untouched."""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=r"Columns \(.*\) have mixed types", category=Warning)
        return client.fetch_security_list(mode="compact")


def _load_security_cache(db: Session) -> None:
    """Same load logic as real-trade-service's (SDK compact CSV, CSV-download
    fallback), duplicated so this service's cache lives in its own process
    memory and refresh cycle."""
    global _security_cache, _security_cache_loaded_at, _security_collision_count, _security_other_series
    client = _get_sdk_client(db)
    _security_collision_count = 0

    fresh: dict[str, str] = {}
    fresh_other: dict[str, str] = {}      # E259: symbol -> non-EQ series
    try:
        df = _fetch_security_list_quiet(client)
        if df is not None and not df.empty:
            for _, row in df.iterrows():
                try:
                    exch = str(row.get("SEM_EXM_EXCH_ID", row.get("EXCH_ID", ""))).strip()
                    instrument = str(row.get("SEM_INSTRUMENT_NAME", row.get("INSTRUMENT_NAME", ""))).strip()
                    series = _norm_series(row.get("SEM_SERIES", row.get("SERIES", "")))
                    sym = str(row.get("SEM_TRADING_SYMBOL", row.get("TRADING_SYMBOL", ""))).strip().upper()
                    sec_id_raw = str(row.get("SEM_SMST_SECURITY_ID", row.get("SECURITY_ID", ""))).strip()
                    if exch == "NSE" and instrument == "EQUITY" and series in ("EQ", ""):
                        _add_security(fresh, sym, sec_id_raw)
                    elif exch == "NSE" and instrument == "EQUITY" and sym:
                        fresh_other.setdefault(sym, series)
                except Exception:
                    continue
    except Exception as e:
        logger.warning("fetch_security_list failed (%s) — falling back to direct CSV download", e)
        creds = dhan_credentials_ro.get_decrypted_credentials(db)
        if creds is None:
            raise DhanNotConnectedError("No Dhan credentials stored.")
        _client_id, access_token = creds
        try:
            resp = httpx.get(
                "https://images.dhan.co/api-data/api-scrip-master.csv",
                headers={"access-token": access_token},
                timeout=30.0,
            )
            resp.raise_for_status()
            import csv, io
            reader = csv.DictReader(io.StringIO(resp.text))
            for row in reader:
                try:
                    if row.get("SEM_EXM_EXCH_ID") != "NSE":
                        continue
                    if row.get("SEM_INSTRUMENT_NAME") != "EQUITY":
                        continue
                    if row.get("SEM_SERIES") not in (None, "", "EQ"):
                        _sy = (row.get("SEM_TRADING_SYMBOL") or "").strip().upper()
                        if _sy:
                            fresh_other.setdefault(_sy, str(row.get("SEM_SERIES")).strip())
                        continue
                    sym = (row.get("SEM_TRADING_SYMBOL") or "").strip().upper()
                    sec_id_raw = (row.get("SEM_SMST_SECURITY_ID") or "").strip()
                    _add_security(fresh, sym, sec_id_raw)
                except Exception:
                    continue
        except Exception as e2:
            logger.error("Security list download also failed: %s", e2)

    if not fresh:
        logger.error("Dhan instrument list fetch returned 0 usable rows — keeping existing cache.")
        return

    if _security_collision_count:
        logger.warning(
            "position-stocks: %d symbol(s) had 2+ distinct security_ids in this load.",
            _security_collision_count,
        )

    _security_cache = fresh
    _security_other_series = fresh_other
    _security_cache_loaded_at = time.time()
    logger.info("position-stocks: loaded %d NSE equity security IDs from Dhan", len(fresh))


def _reload_on_miss(db: Session) -> bool:
    """E259: at most one forced security-list re-load per _SECURITY_MISS_RELOAD_MIN_S, only after a symbol miss. True when a load ran (the
    cache keeps the old list when the load gives nothing). Never raises."""
    global _security_miss_reload_at
    now = time.time()
    if now - _security_miss_reload_at < _SECURITY_MISS_RELOAD_MIN_S:
        return False
    _security_miss_reload_at = now
    try:
        _load_security_cache(db)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("security list re-load after a miss failed (%s)", e)
        return False


# 2026-12-23 (round 741): the Dhan instrument list (~100k rows, pandas parse, up to two downloads) was first loaded INSIDE
# get_security_id(), i.e. in the entry path: on 23 Dec the first entry of the day (TIPSMUSIC) spent 36.5 s of a 42.9 s
# attempt_entry in "security_id". Same fix as real-trade-service (group 179): a background task loads the list shortly after
# boot and refreshes it before the 24 h TTL, so the entry path finds a warm cache. get_security_id() is unchanged and still
# loads synchronously if the cache is empty. DHAN_SECURITY_WARM_ENABLED=0 turns the task off. No trading rule changes.
_SECURITY_WARM_INITIAL_DELAY_S = 10.0
_SECURITY_WARM_REFRESH_AFTER_S = 18 * 60 * 60     # refresh when the cache is older than this (TTL is 24 h)
_SECURITY_WARM_CHECK_EVERY_S = 6 * 60 * 60
_SECURITY_WARM_RETRY_AFTER_FAILURE_S = 300.0
_SECURITY_WARM_RECHECK_NO_CREDENTIALS_S = 30 * 60
_security_warm_task = None


def _security_warm_enabled() -> bool:
    return (os.getenv("DHAN_SECURITY_WARM_ENABLED") or "").strip().lower() not in ("0", "false", "no", "off")


def warm_security_cache(db: Session, max_age_s: float = _SECURITY_WARM_REFRESH_AFTER_S) -> str:
    """Loads the security list if the cache is empty or older than `max_age_s`.
    Returns "no_credentials", "fresh", "loaded" or "failed". Never raises."""
    try:
        if dhan_credentials_ro.get_decrypted_credentials(db) is None:
            return "no_credentials"
    except Exception as e:  # noqa: BLE001
        logger.debug("warm_security_cache: credentials check failed: %s", e)
        return "no_credentials"
    if _security_cache and (time.time() - _security_cache_loaded_at) <= max_age_s:
        return "fresh"
    try:
        _load_security_cache(db)
    except Exception as e:  # noqa: BLE001
        logger.warning("Dhan security list warm-up failed: %s: %s", type(e).__name__, e)
        return "failed"
    if _security_cache and (time.time() - _security_cache_loaded_at) <= max_age_s:
        return "loaded"
    return "failed"


def _warm_security_cache_own_session() -> str:
    from db import get_session_factory  # noqa: PLC0415
    db = get_session_factory()()
    try:
        return warm_security_cache(db)
    finally:
        db.close()


async def keepwarm_security_cache() -> None:
    """Background loop: load shortly after boot, then keep the cache from reaching its TTL."""
    await asyncio.sleep(_SECURITY_WARM_INITIAL_DELAY_S)
    while True:
        try:
            result = await asyncio.to_thread(_warm_security_cache_own_session)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Dhan security list keep-warm cycle crashed: %s: %s", type(e).__name__, e)
            result = "failed"
        if result == "loaded":
            logger.info("Dhan security list warmed in the background (%d symbols) - first entry skips the download",
                        len(_security_cache))
        wait = {
            "failed": _SECURITY_WARM_RETRY_AFTER_FAILURE_S,
            "no_credentials": _SECURITY_WARM_RECHECK_NO_CREDENTIALS_S,
        }.get(result, _SECURITY_WARM_CHECK_EVERY_S)
        await asyncio.sleep(wait)


def start_security_warm_task():
    """Starts the keep-warm loop once (call from a running event loop). Returns the task or None."""
    global _security_warm_task
    if not _security_warm_enabled():
        return None
    if _security_warm_task is not None and not _security_warm_task.done():
        return _security_warm_task
    _security_warm_task = asyncio.get_running_loop().create_task(keepwarm_security_cache())
    return _security_warm_task


def get_security_id(db: Session, symbol: str) -> str:
    now = time.time()
    global _security_load_failed_at
    if not _security_cache or (now - _security_cache_loaded_at) > _SECURITY_CACHE_TTL_SECONDS:
        if _security_cache or (now - _security_load_failed_at) > _SECURITY_LOAD_RETRY_AFTER_FAILURE_S:
            _load_security_cache(db)
            _security_load_failed_at = 0.0 if _security_cache else time.time()
    sym = symbol.strip().upper().replace(".NS", "").replace(".BO", "")
    sec_id = _security_cache.get(sym)
    if sec_id is None:
        if not _security_cache:
            # E241: the load above left the cache EMPTY (bad / expired Dhan token, Dhan down, download failed). That is not "this symbol is not
            # listed": say so, otherwise a normal stock like HFCL looks like a missing symbol and the real cause (the token) is hidden.
            raise SecurityNotResolvedError(
                f"No Dhan NSE_EQ security_id found for '{sym}'. The Dhan security list is empty (it did not load - check the Dhan token / connection "
                f"and the service log for 'Dhan instrument list fetch returned 0 usable rows').")
        # E259: the cache is loaded but the symbol is not in it. Try ONE forced re-load (throttled) in case the cached list lags, then say WHY.
        if _reload_on_miss(db):
            sec_id = _security_cache.get(sym)
        if sec_id is None:
            other = _security_other_series.get(sym)
            if other:
                raise SecurityNotResolvedError(
                    f"No Dhan NSE_EQ security_id found for '{sym}': Dhan lists it on NSE only in series '{other}' (not EQ - usually trade-for-trade / "
                    f"surveillance, no intraday), so it is not tradable here.")
            raise SecurityNotResolvedError(
                f"No Dhan NSE_EQ security_id found for '{sym}': not in Dhan's NSE equity list ({len(_security_cache)} symbols, checked again just now).")
    return _clean_security_id(sec_id)


def get_funds(db: Session, release_db: bool = False) -> dict:
    """Read-only — no arm check. Used by capital/ledger.py to sync the
    scalp pool's allocation against the account's real available balance.
    release_db=True (read-only routes): give the pooled DB connection back before the Dhan call (group 267)."""
    client = _get_sdk_client(db)
    if release_db:
        _release_connection(db)
    resp = client.get_fund_limits()
    data = _extract_data(resp)
    return data if isinstance(data, dict) else {}


def get_order_list(db: Session, release_db: bool = False) -> list:
    """Read-only — no arm check. Returns all PLAIN (non-super) orders for
    the day, i.e. the same order book place_order()'s own post-placement
    verification reads inline. Added session40 alongside real-trade-
    service's identically-named function so orders/reconcile.py can look
    up a plain EOD_SQUAREOFF MARKET SELL's real fill by dhan_exit_order_id
    — get_super_order_list() (used for the normal TARGET_LEG/STOP_LOSS_LEG
    exit path) never contains plain orders, so that lookup was previously
    impossible from this module. release_db: see get_funds (group 267)."""
    client = _get_sdk_client(db)
    if release_db:
        _release_connection(db)
    resp = client.get_order_list()
    data = _extract_data(resp)
    return data if isinstance(data, list) else []


def get_trade_history(db: Session, from_date: str, to_date: str, max_pages: int = 10) -> list:
    """Read-only. Dhan's trade history for [from_date, to_date] (YYYY-MM-DD),
    unlike get_order_list() (today only). Used to recover fills of orders that
    have aged out of the order book (overnight-stop partials, prior-day
    *_PENDING_RECONCILE exits). SDK: dhanhq.get_trade_history(from, to, page).
    Pages until an empty/repeated page; an empty account is not an error."""
    client = _get_sdk_client(db)
    out: list = []
    first_key = None
    for page in range(max_pages):
        resp = client.get_trade_history(from_date, to_date, page)
        try:
            data = _extract_data(resp)
        except RuntimeError as e:
            if "no trade" in str(e).lower() or "no data" in str(e).lower():
                break
            raise
        rows = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else None)
        rows = [r for r in (rows or []) if isinstance(r, dict)]
        if not rows:
            break
        key = (str(rows[0].get("orderId")), str(rows[0].get("exchangeTradeId") or rows[0].get("createTime")))
        if page > 0 and key == first_key:
            break  # API ignored the page number and repeated page 0
        if page == 0:
            first_key = key
        out.extend(rows)
    return out


# ── Order placement (plain — fallback if USE_SUPER_ORDER=false) ──────────
def place_order(
    db: Session,
    *,
    is_armed: bool,
    security_id: str,
    exchange_segment: str,
    transaction_type: str,
    quantity: int,
    order_type: str,
    price: float,
    product_type: str = "INTRADAY",
    validity: str = "DAY",
    tag: Optional[str] = None,
) -> dict:
    """2026-09-15 fix (session40 — same hardening as real-trade-service's
    dhan_client.place_order(), applied here for consistency; see that
    function's docstring for the full DATAMATICS-incident writeup this
    closes). This is the lower-traffic fallback path (USE_SUPER_ORDER=false
    — the primary path is place_super_order() below), but it carries the
    exact same risk: a caller passing order_type="MARKET"/price=0 has no
    way to verify the SDK actually placed a MARKET order rather than
    something else."""
    if not is_armed:
        raise DhanNotArmedError("position-stocks-service is not armed — refusing to place order.")

    order_type = (order_type or "").upper()
    if order_type not in _VALID_ORDER_TYPES:
        raise ValueError(
            f"place_order: refusing to send unrecognized order_type={order_type!r} "
            f"to Dhan — must be one of {sorted(_VALID_ORDER_TYPES)}."
        )

    client = _get_sdk_client(db)

    if order_type == "MARKET":
        if price:
            logger.warning(
                "position-stocks: place_order: order_type=MARKET but caller passed "
                "nonzero price=%s — forcing price to 0.", price,
            )
        price = 0.0
    elif order_type == "LIMIT" and price:
        _band_tick = tick_size_for_price(price)
        tick_safe_price = round_to_tick(price)
        if tick_safe_price != price:
            logger.info(
                "place_order: rounded LIMIT price ₹%.4f -> ₹%.2f to a valid %.2f tick",
                price, tick_safe_price, _band_tick,
            )
        price = tick_safe_price
        if not is_valid_tick_price(price):
            raise ValueError(
                f"Refusing to place LIMIT order at ₹{price} — not a valid ₹{_band_tick} "
                f"tick multiple after rounding."
            )

    outbound = {
        "security_id": security_id, "exchange_segment": exchange_segment,
        "transaction_type": transaction_type, "quantity": quantity,
        "order_type": order_type, "product_type": product_type,
        "price": price, "validity": validity, "tag": tag,
    }
    logger.info("position-stocks: place_order: outbound payload -> %s", outbound)

    order_rate.acquire("place_order")
    resp = client.place_order(
        security_id=security_id,
        exchange_segment=exchange_segment,
        transaction_type=transaction_type,
        quantity=quantity,
        order_type=order_type,
        product_type=product_type,
        price=price,
        validity=validity,
        tag=tag,
    )
    result = _require_order_id(_extract_data(resp), f"place_order {transaction_type} {security_id} x{quantity}")   # E182

    # Best-effort, non-blocking post-placement verification — same
    # rationale as real-trade-service's dhan_client.place_order(). Never
    # raises; the order is already live at the broker regardless.
    placed_order_id = str(result.get("orderId") or result.get("order_id") or "")
    if placed_order_id:
        try:
            list_resp = client.get_order_list()
            broker_rows = _extract_data(list_resp)
            broker_rows = broker_rows if isinstance(broker_rows, list) else []
            broker_row = next(
                (r for r in broker_rows
                 if str(r.get("orderId") or r.get("order_id") or "") == placed_order_id),
                None,
            )
            if broker_row is not None:
                broker_order_type = str(
                    broker_row.get("orderType") or broker_row.get("order_type") or ""
                ).upper()
                broker_price = broker_row.get("price")
                # 2026-09-17 fix: Dhan always echoes a MARKET order back in
                # the order book as a "LIMIT" order with a computed
                # protection price — this is normal NSE-equity broker
                # behavior (a market order is implemented internally as a
                # protected limit order), not evidence the order was placed
                # wrong. It fired on every single market order, so both
                # checks below were permanent false alarms. Only alert when
                # the broker's order type/price diverges in a way that this
                # expected MARKET->LIMIT echo doesn't already explain.
                _is_expected_market_to_limit_echo = (
                    order_type == "MARKET" and broker_order_type == "LIMIT"
                )
                if (
                    broker_order_type
                    and broker_order_type != order_type
                    and not _is_expected_market_to_limit_echo
                ):
                    msg = (
                        f"place_order: BROKER ORDER TYPE MISMATCH for order "
                        f"{placed_order_id} ({transaction_type} {security_id} "
                        f"x{quantity}) — sent order_type={order_type} but Dhan "
                        f"reports orderType={broker_order_type} (price={broker_price}) "
                        f"— investigate immediately."
                    )
                    logger.critical("position-stocks: %s", msg)
                    notifier.notify_critical(msg)
        except Exception as e:  # noqa: BLE001 — verification must never break a real placement
            logger.warning(
                "position-stocks: place_order: post-placement verification failed for "
                "order %s (non-fatal, order is already live): %s", placed_order_id, e,
            )

    return result


def cancel_order(db: Session, *, is_armed: bool, dhan_order_id: str) -> dict:
    """Cancelling is always allowed even when NOT armed."""
    client = _get_sdk_client(db)
    logger.info("position-stocks: Cancelling REAL order %s", dhan_order_id)
    order_rate.acquire("cancel_order")
    resp = client.cancel_order(dhan_order_id)
    return _extract_data(resp) or {}


# ── Super Order (bracket: entry + target + stoploss in one call) ──────────
# See tracking doc §3.4.
#
# 2026-09-15 fix (session41 — LIVE EVIDENCE: this session's candidate log
# showed a 100% BUY failure rate — every quality-gate-passing candidate was
# SKIPPED with "ORDER_FAILED:Dhan API error: Invalid Price for orderType"
# or "ORDER_FAILED:For BUY: targetPrice must be > price." This is why no
# scalp positions were ever opening). This module's own prior comment here
# asserted "price is the ENTRY reference Dhan validates targetPrice/
# stopLossPrice against — it does NOT force a LIMIT fill when
# order_type=MARKET; the fill executes at market. Pass the current live
# LTP." — that assumption was WRONG, confirmed against both the live
# rejections above AND Dhan's own dhanhq-py SDK issue tracker (dhan-oss/
# DhanHQ-py#87): "MARKET orders should not have a price ... the Dhan API
# server correctly rejects such orders if a price is specified", with the
# API's own accepted example sending "price": None for a MARKET entry leg
# alongside a real targetPrice.
#
# It gets worse than a parameter tweak, though — confirmed by pulling the
# ACTUAL pinned SDK source (pip download dhanhq; requirements.txt pins
# `dhanhq>=2.0.2`, and dhanhq==2.0.2 itself has NO Super Order support at
# all — no `place_super_order` exists in that release — so a live
# deployment with USE_SUPER_ORDER enabled must be running whatever newer
# release pip resolved, e.g. 2.2.0, the version actually inspected here).
# `SuperOrder.place_super_order()` in that SDK does its OWN client-side
# validation before ever making an HTTP call:
#     if not all([..., price]): raise ValueError("Missing required
#         parameters...")          # price=None or 0 -> always raises here
#     if price <= 0: raise ValueError("Price must be > 0.")
#     if transaction_type == "BUY":
#         if targetPrice > 0 and not (targetPrice > price):
#             raise ValueError("For BUY: targetPrice must be > price.")
# i.e. the SDK method itself REFUSES to ever send a MARKET entry leg with
# no price (price=None/0 always raises "Missing required parameters" or
# "Price must be > 0." before reaching Dhan at all) — so this service's old
# price=round_to_tick(candidate.current_ltp) was the ONLY way the code
# could get past the SDK's own gate, but that nonzero price is exactly
# what Dhan's SERVER then rejects for a real MARKET order ("Invalid Price
# for orderType"). This is precisely the bug dhan-oss/DhanHQ-py#87
# describes: "place_super_order() forces incorrect argument validations
# ... making it unusable for placing market super orders." There is no
# parameter combination that satisfies both the SDK's client-side check
# and Dhan's server-side check simultaneously for a MARKET entry.
#
# ("For BUY: targetPrice must be > price." specifically is the SDK's OWN
# ValueError text above, verbatim — it was firing client-side, before any
# network call, whenever round_to_tick's tick-granularity rounding of a
# low-priced candidate's target/ref prices happened to collapse
# targetPrice to <= price; "Invalid Price for orderType" is Dhan's real
# server response for every other case, where targetPrice legitimately
# cleared price and the (broken) SDK let the nonzero-price MARKET request
# through to the actual API.)
#
# Fix: for order_type="MARKET", bypass the SDK's broken convenience
# wrapper entirely and post directly through its own underlying HTTP
# client (`client.dhan_http.post(...)`, the exact same plumbing
# place_super_order() itself uses internally — see dhanhq/dhan_http.py),
# building the identical payload shape but with "price": None, exactly
# matching the accepted working example in dhan-oss/DhanHQ-py#87. LIMIT
# entries (not currently used by this service's only caller,
# orders/entry.py, but kept correct for completeness) are unaffected by
# this SDK bug — price > 0 is exactly what the SDK's own validation wants
# there — and still go through place_super_order() normally.
_SUPER_SIDES = ("BUY", "SELL")


def clamp_super_levels(transaction_type: str, ref: float, target_price: float, stop_loss_price: float) -> tuple:
    """Short selling step 4: side-aware one-tick clamps for a Super Order's legs, around the reference price `ref`.

    BUY  (long entry):  target must be ABOVE ref, stop BELOW ref.            (unchanged behaviour)
    SELL (short entry): target must be BELOW ref, stop ABOVE ref (mirrored).
    Tick-rounding on a cheap stock can collapse a leg onto ref; the leg is then moved ONE tick to the correct side. Returns
    (target, stop, notes) with notes a list of human strings for the log. ref <= 0 = nothing to anchor to, levels pass through.
    Raises ValueError for an unknown side, or when a SELL target would have to go to zero or below (a cover price must exist).
    Pure, no I/O; this is the one place that knows the SELL orientation.
    """
    side = (transaction_type or "").strip().upper()
    if side not in _SUPER_SIDES:
        raise ValueError(f"clamp_super_levels: unknown transaction_type {transaction_type!r} (must be BUY or SELL)")
    t_price, s_price = float(target_price), float(stop_loss_price)
    notes: list = []
    if not ref or ref <= 0:
        return t_price, s_price, notes
    band_tick = tick_size_for_price(ref)
    if side == "BUY":
        if t_price <= ref:
            t_price = round_to_tick(ref + band_tick)
            notes.append(f"target={target_price:.2f} <= ref={ref:.2f} after rounding - bumped to {t_price:.2f} (1 tick above ref)")
        if s_price >= ref:
            s_price = round_to_tick(ref - band_tick)
            notes.append(f"stop={stop_loss_price:.2f} >= ref={ref:.2f} after rounding - clamped to {s_price:.2f} (1 tick below ref)")
        return t_price, s_price, notes
    # SELL (short): profit when the price FALLS, so the target sits below ref and the protective stop above it.
    if t_price >= ref:
        t_price = round_to_tick(ref - band_tick)
        notes.append(f"target={target_price:.2f} >= ref={ref:.2f} after rounding - moved to {t_price:.2f} (1 tick below ref)")
    if s_price <= ref:
        s_price = round_to_tick(ref + band_tick)
        notes.append(f"stop={stop_loss_price:.2f} <= ref={ref:.2f} after rounding - moved to {s_price:.2f} (1 tick above ref)")
    if t_price <= 0:
        raise ValueError(f"clamp_super_levels: SELL target would be {t_price} at ref {ref} - refusing (no valid cover price)")
    return t_price, s_price, notes


def place_super_order(
    db: Session,
    *,
    is_armed: bool,
    security_id: str,
    exchange_segment: str,
    transaction_type: str,
    quantity: int,
    order_type: str,
    price: float,
    target_price: float,
    stop_loss_price: float,
    trailing_jump: float = 0.0,
    product_type: str = "INTRADAY",
    tag: Optional[str] = None,
) -> dict:
    if not is_armed:
        raise DhanNotArmedError("position-stocks-service is not armed — refusing to place super order.")
    client = _get_sdk_client(db)

    order_type_upper = (order_type or "").upper()

    if order_type_upper == "MARKET":
        if price:
            logger.info(
                "position-stocks: place_super_order: order_type=MARKET — "
                "dropping reference price=%s (see 2026-09-15 session41 fix "
                "note above: the SDK's place_super_order() cannot send a "
                "MARKET entry leg with no price at all, and Dhan's server "
                "rejects one WITH a price — routing around the SDK's "
                "broken wrapper via client.dhan_http.post() directly).",
                price,
            )
        dhan_http = getattr(client, "dhan_http", None)
        if dhan_http is None:
            # Only reachable on a pre-2.1-style SDK build with no
            # dhan_http attribute exposed — and per the module note above,
            # such a build (dhanhq==2.0.2) has no Super Order support at
            # all anyway, so USE_SUPER_ORDER should never be true against
            # one. Fail loudly rather than silently falling through to the
            # SDK's own broken place_super_order() (which would just
            # reproduce the exact bug this fix exists to close).
            raise RuntimeError(
                "place_super_order: MARKET entry requires client.dhan_http "
                "(direct HTTP access) to work around a known SDK validation "
                "bug (dhan-oss/DhanHQ-py#87) — this SDK build doesn't "
                "expose it. Upgrade dhanhq (this service needs >=2.2.0) or "
                "set USE_SUPER_ORDER=false to use the plain-order fallback."
            )
        # BUG FIX (session48 followup): Dhan's server validates targetPrice > price even
        # for MARKET orders when price is None. We don't send price at all (None/null) to
        # tell Dhan it's market, but targetPrice and stopLossPrice must still be sane.
        # Also guard against round_to_tick collapsing target to == or < reference price
        # on very low-priced stocks — add at least 1 tick to ensure targetPrice > price
        # (Dhan compares against the actual fill price, not our reference, so this is safe).
        ref     = float(price) if price else 0.0
        # Short selling step 4: the clamps are side-aware (BUY: target above / stop below ref; SELL mirrored). BUY output is unchanged.
        t_price, s_price, _clamp_notes = clamp_super_levels(transaction_type, ref, target_price, stop_loss_price)
        for _note in _clamp_notes:
            logger.warning("position-stocks: place_super_order MARKET (%s): %s", transaction_type.upper(), _note)
        payload = {
            "transactionType": transaction_type.upper(),
            "exchangeSegment": exchange_segment.upper(),
            "productType": product_type.upper(),
            "orderType": "MARKET",
            "securityId": security_id,
            "quantity": int(quantity),
            # price=None tells Dhan this is a true MARKET entry (no price peg).
            # Do NOT send price key at all — some Dhan gateway versions reject
            # a null price even for MARKET; omitting is always safe.
            "targetPrice": t_price,
            "stopLossPrice": s_price,
            "trailingJump": float(trailing_jump),
        }
        if tag:
            payload["correlationId"] = tag
        logger.info(
            "position-stocks: Placing REAL Super Order (direct HTTP, MARKET "
            "entry, SDK bypass): %s %s x%s target=%s stop=%s (%s)",
            transaction_type, security_id, quantity, t_price, s_price,
            product_type,
        )
        order_rate.acquire("place_super_order")
        resp = dhan_http.post("/super/orders", payload)
        return _require_order_id(_extract_data(resp), f"place_super_order {transaction_type} {security_id} x{quantity}")   # E182

    # LIMIT (or any other) entry — the SDK's own client-side validation
    # (price > 0, targetPrice > price for BUY, etc.) is exactly what we
    # want here, so go through place_super_order() normally, same as
    # before this fix.
    #
    # AUDIT FIX (prior session): ref_price was only rounded to a valid
    # tick when order_type=="LIMIT" originally, but the caller's price can
    # still carry binary-float WS-feed artifacts (see round_to_tick's own
    # docstring) — rounding here closes that gap.
    #
    # SESSION41 FIX (STATUS.md open item #6): this path is not currently
    # exercised by any caller (orders/entry.py only ever sends MARKET), but
    # was flagged as "re-check if you ever switch to LIMIT entries" — so
    # add the same fail-loudly guard place_order() already has, instead of
    # relying solely on the SDK's own ValueError text (which fires deep
    # inside a third-party call and gives no symbol/side context in the
    # traceback). This is additive safety, not a behaviour change for
    # MARKET, which returns above before reaching this branch.
    if order_type_upper == "LIMIT" and not price:
        raise ValueError(
            f"place_super_order: order_type=LIMIT requires a positive price "
            f"({transaction_type} {security_id} x{quantity}) — refusing to "
            f"call the SDK with price={price!r}, which would only surface "
            f"as an opaque 'Missing required parameters' ValueError from "
            f"inside the SDK with no symbol context."
        )
    ref_price = round_to_tick(price) if price else price
    if order_type_upper == "LIMIT" and not is_valid_tick_price(ref_price):
        raise ValueError(
            f"place_super_order: refusing to place LIMIT entry for "
            f"{security_id} at ₹{ref_price} — not a valid "
            f"₹{tick_size_for_price(ref_price)} tick multiple after rounding."
        )

    # Short selling step 4: fail loudly, with symbol context, on a leg that sits on the wrong side of the entry price for this direction.
    # A LIMIT entry is not rewritten here: a wrong-way leg is a caller bug, not a rounding artefact.
    if ref_price and order_type_upper == "LIMIT":
        _side = transaction_type.strip().upper()
        if _side == "SELL" and not (float(target_price) < float(ref_price) < float(stop_loss_price)):
            raise ValueError(f"place_super_order: SELL {security_id} x{quantity} needs target < price < stop (target={target_price}, price={ref_price}, stop={stop_loss_price})")
        if _side == "BUY" and not (float(stop_loss_price) < float(ref_price) < float(target_price)):
            raise ValueError(f"place_super_order: BUY {security_id} x{quantity} needs stop < price < target (target={target_price}, price={ref_price}, stop={stop_loss_price})")

    logger.info(
        "position-stocks: Placing REAL Super Order: %s %s x%s ref=%s target=%s stop=%s (%s, %s)",
        transaction_type, security_id, quantity, ref_price, target_price, stop_loss_price,
        order_type, product_type,
    )
    # AUDIT FIX: dhanhq 2.0.x's place_super_order() does not accept a `tag`
    # kwarg — the SDK simply doesn't forward it and raises TypeError on some
    # versions. Attempt with `tag` first (future-compatible); fall back to
    # without if the SDK rejects it. The tag is informational (used by
    # /dhan/live-orders to distinguish SCALP from real-trade-service orders)
    # — losing it is not a trading-safety failure, just a visibility gap.
    try:
        order_rate.acquire("place_super_order")
        resp = client.place_super_order(
            security_id=security_id,
            exchange_segment=exchange_segment,
            transaction_type=transaction_type,
            quantity=quantity,
            order_type=order_type,
            product_type=product_type,
            price=ref_price,
            targetPrice=target_price,
            stopLossPrice=stop_loss_price,
            trailingJump=trailing_jump,
            tag=tag,
        )
    except TypeError:
        logger.info(
            "position-stocks: place_super_order: SDK rejected `tag` kwarg — "
            "retrying without it (dhanhq <2.1 compatibility)"
        )
        resp = client.place_super_order(
            security_id=security_id,
            exchange_segment=exchange_segment,
            transaction_type=transaction_type,
            quantity=quantity,
            order_type=order_type,
            product_type=product_type,
            price=ref_price,
            targetPrice=target_price,
            stopLossPrice=stop_loss_price,
            trailingJump=trailing_jump,
        )
    return _require_order_id(_extract_data(resp), f"place_super_order {transaction_type} {security_id} x{quantity}")   # E182


def get_positions(db: Session) -> list:
    """Read-only, no arm check. Dhan's open positions for today (rows carry securityId, productType, netQty (negative = short), sellAvg, buyAvg).
    Dhan answers status=failure "no positions" when there are none: that is an empty list, any other failure raises. E242: the SELL probe's ground truth
    for "is a short really open", because the Super Order list alone has been seen to say PENDING while the position existed."""
    client = _get_sdk_client(db)
    resp = client.get_positions()
    try:
        data = _extract_data(resp)
    except RuntimeError as e:
        if "no positions" in str(e).lower():
            return []
        raise
    return data if isinstance(data, list) else []


def short_entry_order(live: float, target_price: float, stop_price: float) -> tuple:
    """E243: (order_type, price) for a SELL Super Order entry. A marketable LIMIT just under the last price when SHORT_ENTRY_MARKETABLE_LIMIT is on and the legs still sit on
    the right sides of it (target < price < stop); otherwise the old ("MARKET", live). Never raises."""
    try:
        import config
        if getattr(config, "SHORT_ENTRY_MARKETABLE_LIMIT", True) and live and live > 0:
            px = round_to_tick(float(live) * (1.0 - float(getattr(config, "SHORT_ENTRY_CUSHION_PCT", 0.3)) / 100.0))
            if px > 0 and is_valid_tick_price(px) and float(target_price) < px < float(stop_price):
                return "LIMIT", px
    except Exception as e:  # noqa: BLE001
        logger.warning("position-stocks: short_entry_order fell back to MARKET (%s)", e)
    return "MARKET", live


def long_entry_order(live: float, target_price: float, stop_price: float) -> tuple:
    """E285 round 100: (order_type, price) for a BUY Super Order entry. A marketable LIMIT a little ABOVE the live price (LONG_ENTRY_CUSHION_PCT, rounded UP to a tick and never
    under the live price) when LONG_ENTRY_MARKETABLE_LIMIT is on and the legs still sit on the right sides of it (stop < price < target); otherwise the old ("MARKET", live).
    The cushion is the slippage cap: the order cannot fill above it. Never raises."""
    try:
        import config
        if getattr(config, "LONG_ENTRY_MARKETABLE_LIMIT", True) and live and live > 0:
            raw = float(live) * (1.0 + float(getattr(config, "LONG_ENTRY_CUSHION_PCT", 0.3)) / 100.0)
            px = round_to_tick(raw)
            tick = tick_size_for_price(px)
            if px < raw - 1e-9:                                   # nearest-tick rounding went down: take the next tick up so the cushion is never smaller than asked
                px = round_to_tick(px + tick)
            if px < float(live):
                px = round_to_tick(float(live))
            if px > 0 and is_valid_tick_price(px) and float(stop_price) < px < float(target_price):
                return "LIMIT", px
    except Exception as e:  # noqa: BLE001
        logger.warning("position-stocks: long_entry_order fell back to MARKET (%s)", e)
    return "MARKET", live


def get_super_order_list(db: Session, release_db: bool = False) -> list:
    """Read-only — no arm check. Used by the exit monitor to poll leg status.
    release_db=True (read-only routes): give the pooled DB connection back before the Dhan call (group 267)."""
    client = _get_sdk_client(db)
    if release_db:
        _release_connection(db)
    resp = client.get_super_order_list()
    data = _extract_data(resp)
    return data if isinstance(data, list) else []


def cancel_super_order(db: Session, *, order_id: str, order_leg: str) -> dict:
    """Cancelling is always allowed even when NOT armed. order_leg must be
    one of ENTRY_LEG, TARGET_LEG, STOP_LOSS_LEG."""
    client = _get_sdk_client(db)
    logger.info("position-stocks: Cancelling REAL super order %s leg=%s", order_id, order_leg)
    order_rate.acquire("cancel_super_order")
    resp = client.cancel_super_order(order_id, order_leg)
    return _extract_data(resp) or {}


def modify_super_order(
    db: Session,
    *,
    order_id: str,
    order_leg: str,
    stop_loss_price: Optional[float] = None,
    target_price: Optional[float] = None,
    trailing_jump: float = 0.0,
) -> dict:
    """Modify a leg of an already-placed Super Order.

    Added this session to back orders/breakeven.py::run_breakeven_stop() —
    the first real caller. Only STOP_LOSS_LEG and TARGET_LEG are wired
    here (ENTRY_LEG modification is not something this service has ever
    needed — entries are MARKET orders that fill immediately or don't).

    Deliberately no is_armed check, same policy as cancel_super_order()
    just above: tightening/protecting an EXISTING position (moving a stop
    up, trimming a target) must never be gated by the arm switch — only
    PLACING new risk (place_super_order) should be. is_armed only guards
    against opening new exposure while disarmed; it was never meant to
    stop the service from managing risk it already took on.

    Per dhanhq's own _super_order.py, the STOP_LOSS_LEG/TARGET_LEG payload
    branches of modify_super_order don't actually use order_type — it's
    only read for ENTRY_LEG, which this function doesn't support — so a
    fixed placeholder is passed through and ignored by the SDK.
    """
    if order_leg not in ("STOP_LOSS_LEG", "TARGET_LEG"):
        raise ValueError(
            f"modify_super_order: unsupported order_leg={order_leg!r} — "
            f"only STOP_LOSS_LEG/TARGET_LEG are wired here."
        )
    # Validate leg-specific price args BEFORE touching credentials/SDK client —
    # a missing price is a caller bug, not something that should cost a DB
    # round trip + decryption first (found session112 round18 while adding
    # coverage: the old order made these ValueErrors untestable without also
    # mocking the credentials DB call, which was the tell).
    kwargs: dict = {}
    if order_leg == "STOP_LOSS_LEG":
        if stop_loss_price is None:
            raise ValueError("modify_super_order: STOP_LOSS_LEG requires stop_loss_price.")
        kwargs["stopLossPrice"] = round_to_tick(float(stop_loss_price))
        kwargs["trailingJump"] = float(trailing_jump)
    else:  # TARGET_LEG
        if target_price is None:
            raise ValueError("modify_super_order: TARGET_LEG requires target_price.")
        kwargs["targetPrice"] = round_to_tick(float(target_price))

    if modify_room(order_id) <= 0:                              # E285 round 95: Dhan's 25-modifications-per-order cap; refuse here instead of spending an order call on a certain refusal
        _MODIFY_STATS["refused"] += 1                           # E285 round 96: counted for GET /live/state
        raise DhanModifyCapReached(f"modify_super_order: order {order_id} has already taken {modify_count(order_id)} modifies (Dhan allows {int(getattr(config, 'DHAN_MODIFY_CAP_PER_ORDER', 25))} per order) - leg left as it is.")
    client = _get_sdk_client(db)

    logger.info(
        "position-stocks: Modifying REAL super order %s leg=%s -> %s",
        order_id, order_leg, kwargs,
    )
    order_rate.acquire("modify_super_order", wait=True)       # E282 round 77: the only call that may wait for the per-second budget
    resp = client.modify_super_order(
        order_id=order_id,
        order_type="MARKET",  # ignored by the SDK for this leg_name — see docstring above
        leg_name=order_leg,
        **kwargs,
    )
    out = _extract_data(resp) or {}
    _MODIFY_COUNT[str(order_id)] = modify_count(order_id) + 1       # only an accepted modify counts
    if len(_MODIFY_COUNT) > 2000:                                    # a day holds a few dozen orders; keep the dict small across a long-lived process
        for k in list(_MODIFY_COUNT)[:1000]:
            _MODIFY_COUNT.pop(k, None)
    return out


_STOP_LEG_PRICE_KEYS = ("triggerPrice", "stopLossPrice", "stopPrice", "price")


def read_stop_leg_price(row: dict) -> Optional[float]:
    """STOP_LOSS_LEG stop price on one /v2/super/orders row, or None when no readable positive price is shown."""
    if not isinstance(row, dict):
        return None
    for leg in row.get("legDetails") or []:
        if isinstance(leg, dict) and str(leg.get("legName", "")).upper() == "STOP_LOSS_LEG":
            for k in _STOP_LEG_PRICE_KEYS:
                try:
                    v = float(leg.get(k))
                except (TypeError, ValueError):
                    continue
                if v > 0:
                    return v
    for k in ("stopLossPrice", "stop_loss_price"):
        try:
            v = float(row.get(k))
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v
    return None


def _stop_leg_verdict(row: Optional[dict], expected_price: float, tolerance: Optional[float]) -> Optional[bool]:
    if row is None:
        return None
    for leg in row.get("legDetails") or []:
        if isinstance(leg, dict) and str(leg.get("legName", "")).upper() == "STOP_LOSS_LEG":
            if str(leg.get("orderStatus") or "").upper() in ("REJECTED", "CANCELLED", "CANCELED", "EXPIRED"):
                return False
    seen = read_stop_leg_price(row)
    if seen is None:
        return None
    tol = tolerance if tolerance is not None else tick_size_for_price(expected_price)
    return abs(seen - float(expected_price)) <= tol + 1e-9


def verify_stop_leg(db: Session, *, order_id: str, expected_price: float, tolerance: Optional[float] = None) -> Optional[bool]:
    """Read the Super Order back after a stop move (group 340). True = Dhan's STOP_LOSS_LEG shows the price (within a tick); False = another
    price or dead leg (re-read once after STOP_VERIFY_RETRY_WAIT_S first); None = could not tell / switched off (callers treat as 'as before').
    Never raises."""
    try:
        import config as _cfg
        import time as _t
        if not getattr(_cfg, "STOP_VERIFY_ENABLED", True):
            return None
        def _look():
            rows = get_super_order_list(db)
            return next((r for r in rows if str(r.get("orderId") or "") == str(order_id)), None)
        v = _stop_leg_verdict(_look(), expected_price, tolerance)
        if v is False:
            wait = float(getattr(_cfg, "STOP_VERIFY_RETRY_WAIT_S", 0.4) or 0.0)
            if wait > 0:
                _t.sleep(wait)
            v = _stop_leg_verdict(_look(), expected_price, tolerance)
        return v
    except Exception as e:  # noqa: BLE001
        logger.warning("position-stocks: verify_stop_leg(%s) could not read the order back: %s", order_id, e)
        return None


def convert_position(
    db: Session,
    *,
    is_armed: bool,
    security_id: str,
    exchange_segment: str,
    position_type: str,
    convert_qty: int,
    from_product_type: str = "INTRADAY",
    to_product_type: str = "CNC",
) -> dict:
    """Convert an open position's product type via POST /positions/convert
    (Dhan API v2 — https://dhanhq.co/docs/v2/portfolio/#convert-position).

    Added 2026-09-18 (user audit finding): OVERNIGHT_HOLD_ENABLED's carry
    path previously just skipped this app's own EOD squareoff call for a
    "carried" position and left it as-is. That did NOTHING, because every
    entry here uses product_type=INTRADAY (config.SCALP_PRODUCT_TYPE,
    deliberately "NOT CNC" — see that config comment, which exists for a
    good same-day reason: CNC would need CDSL eDIS/TPIN clearance to sell
    the SAME day, which a scalp strategy can't tolerate). An INTRADAY
    position is force-squared-off by Dhan's OWN broker-side RMS before/at
    market close regardless of what this app decides — so "carrying" an
    INTRADAY position past the close was never actually possible; the
    feature was carrying nothing, or worse, could leave a position with
    no live protective order in the gap between this app's own EOD skip
    and Dhan's later forced RMS squareoff.

    This function is the fix: explicitly convert INTRADAY -> CNC via
    Dhan's own conversion endpoint BEFORE Dhan's RMS cutoff (this must be
    called from the 15:00 EOD path — well before Dhan's ~15:20-15:30
    intraday auto-squareoff — never later). A converted position becomes
    a real T1/demat holding, same as real-trade-service's CNC entries,
    which means it inherits that service's own well-documented CDSL eDIS
    constraint: selling it the NEXT day requires the account holder to
    manually verify holdings (TPIN) in the Dhan app first, or next-day
    stop-loss/exit attempts will be rejected. See the carry-notification
    message in orders/eod_squareoff.py, which now says this explicitly.

    Deliberately no is_armed check on conversion itself for the same
    reason cancel/modify_super_order have none: this MANAGES exposure
    already taken on (converting it so it's actually protected/carryable
    at all), it doesn't open new exposure. is_armed is still checked by
    the caller before this whole carry path runs, same as before.

    Returns the raw response dict. Callers MUST treat a non-2xx/failed
    call as "conversion did not happen" and fall back to squaring off
    the position instead (e.g. insufficient margin for full CNC funding
    is a normal, expected rejection reason, not a bug) — never assume
    success and skip squareoff based on this call alone without checking
    its result.
    """
    if str(position_type or "").strip().upper() == "SHORT":
        # Short selling: a short is intraday only. Converting it to delivery would need shares the account does not hold.
        raise ValueError("convert_position: refusing to convert a SHORT position to CNC - shorts are never carried overnight")
    if not is_armed:
        raise DhanNotArmedError("position-stocks-service is not armed — refusing to convert position.")
    client = _get_sdk_client(db)
    dhan_http = getattr(client, "dhan_http", None)
    if dhan_http is None:
        raise RuntimeError(
            "convert_position: requires client.dhan_http (direct HTTP access) — "
            "this SDK build doesn't expose it. Same requirement as the MARKET "
            "super-order path above; upgrade dhanhq (>=2.2.0)."
        )
    payload = {
        "dhanClientId": getattr(client, "client_id", None) or getattr(client, "dhan_client_id", None),
        "fromProductType": from_product_type.upper(),
        "exchangeSegment": exchange_segment.upper(),
        "positionType": position_type.upper(),
        "securityId": security_id,
        "tradingSymbol": "",
        "convertQty": int(convert_qty),
        "toProductType": to_product_type.upper(),
    }
    logger.warning(
        "position-stocks: converting REAL position security_id=%s qty=%d %s -> %s "
        "(overnight carry)",
        security_id, convert_qty, from_product_type, to_product_type,
    )
    order_rate.acquire("convert")
    resp = dhan_http.post("/positions/convert", payload)
    return _extract_data(resp) or {}


# ── CDSL eDIS check (2026-09-19 — ported from real-trade-service, which
# already had this because it's always used CNC entries; this service
# never needed it until convert_position() above introduced the first
# CNC exposure this service has ever had) ───────────────────────────────
_EDIS_APPROVED_KEYS = ("aprvdQty", "approvedQty", "approved_qty", "aprvd_qty")
_EDIS_TOTAL_KEYS = ("totalQty", "total_qty", "dpQty", "dp_qty")


def _first_present(row: dict, keys: tuple) -> Optional[float]:
    for k in keys:
        if k in row and row[k] is not None:
            try:
                return float(row[k])
            except (TypeError, ValueError):
                continue
    return None


def edis_inquire(db: Session, isin: str = "ALL") -> dict:
    """GET /v2/edis/inquire/{isin} — check whether holdings are currently
    eDIS-approved for sale. Pass "ALL" (default) for a whole-portfolio
    check. Ported verbatim (credentials call swapped for this service's
    read-only dhan_credentials_ro) from real-trade-service's own
    edis_inquire, which has the same NOTE about unconfirmed live field
    names as edis_verification_summary below."""
    creds = dhan_credentials_ro.get_decrypted_credentials(db)
    if creds is None:
        raise DhanNotConnectedError("No Dhan credentials stored — connect Dhan first.")
    _client_id, access_token = creds
    resp = httpx.get(
        f"https://api.dhan.co/v2/edis/inquire/{isin}",
        headers={"Content-Type": "application/json", "access-token": access_token},
        timeout=15.0,
    )
    resp.raise_for_status()
    return resp.json() or {}


_DDPI_TTL_OK_S = 3600.0        # a known answer is reused for an hour
_DDPI_TTL_UNKNOWN_S = 300.0    # a failed / unreadable answer is retried after 5 min
_ddpi_cache: dict = {"at": 0.0, "ttl": 0.0, "value": None}


def ddpi_status(db: Session) -> dict:
    """E259: is DDPI (Demat Debit and Pledge Instruction, Dhan's standing 'fast sell' authorisation) Active on the account? GET /v2/profile -> field
    "ddpi" ("Active" / "Deactive"). Returns {"active": True | False | None, "raw": <text or None>}; None = could not tell (never treated as active).
    With DDPI active a SELL of a holding needs no daily CDSL TPIN step, so the daily eDIS 'pending' verdict and the 'Verify Holdings' alert do not apply.
    NOT yet confirmed against a live response from this account: if "raw" comes back None, the profile body had no 'ddpi' key. Never raises."""
    now = time.time()
    c = _ddpi_cache
    if c["value"] is not None and (now - c["at"]) < c["ttl"]:
        return dict(c["value"])
    out = {"active": None, "raw": None}
    try:
        creds = dhan_credentials_ro.get_decrypted_credentials(db)
        if creds is not None:
            _cid, token = creds
            resp = httpx.get("https://api.dhan.co/v2/profile", headers={"Content-Type": "application/json", "access-token": token}, timeout=10.0)
            resp.raise_for_status()
            body = resp.json() or {}
            body = body.get("data") if isinstance(body.get("data"), dict) else body
            raw = body.get("ddpi") if isinstance(body, dict) else None
            if raw is not None:
                txt = str(raw).strip()
                out = {"active": txt.lower() in ("active", "true", "enabled", "yes", "y"), "raw": txt}
    except Exception as e:  # noqa: BLE001
        logger.debug("ddpi_status: profile read failed (%s)", e)
    c.update(at=now, ttl=_DDPI_TTL_OK_S if out["active"] is not None else _DDPI_TTL_UNKNOWN_S, value=out)
    return dict(out)


def edis_verification_summary(db: Session) -> dict:
    """Summarize edis_inquire("ALL") into "is today's CDSL authorization
    already done for every current holding?" Three outcomes, kept
    distinct rather than collapsed to a boolean — see
    real-trade-service's identical function for the full reasoning
    (verified_today True/False/None).

    NOTE: same caveat as real-trade-service's copy — the exact field
    names Dhan's v2 edis/inquire response uses for per-holding
    approved/total qty haven't been confirmed against a live response
    from THIS service's account either. If this returns
    verified_today=None with detail="unrecognized shape" in practice,
    capture one real response body and add its key names to
    _EDIS_APPROVED_KEYS/_EDIS_TOTAL_KEYS above.
    """
    from datetime import datetime, timezone
    checked_at = datetime.now(timezone.utc).isoformat()
    # E259: DDPI active = holdings sell without the daily TPIN step, whatever the per-holding inquire rows say
    try:
        _dd = ddpi_status(db)
    except Exception:  # noqa: BLE001
        _dd = {"active": None}
    if _dd.get("active") is True:
        return {"verified_today": True, "no_holdings": False, "ddpi_active": True, "checked_at": checked_at,
                "detail": "DDPI is Active on the Dhan account - holdings can be sold without the daily TPIN step.",
                "holdings_total": 0, "holdings_pending": 0, "pending_symbols": []}
    try:
        raw = edis_inquire(db, isin="ALL")
    except DhanNotConnectedError as e:
        return {"verified_today": None, "checked_at": checked_at, "detail": str(e),
                "holdings_total": 0, "holdings_pending": 0, "pending_symbols": []}
    except Exception as e:
        return {"verified_today": None, "checked_at": checked_at,
                "detail": f"eDIS inquire call failed: {e}",
                "holdings_total": 0, "holdings_pending": 0, "pending_symbols": []}

    rows = raw if isinstance(raw, list) else (
        raw.get("data") or raw.get("holdings") or raw.get("result") or []
        if isinstance(raw, dict) else []
    )
    if not rows:
        return {"verified_today": None, "checked_at": checked_at,
                "detail": "No holdings returned by eDIS inquire (nothing to authorize, or unrecognized response shape).",
                "holdings_total": 0, "holdings_pending": 0, "pending_symbols": []}

    pending = []
    unrecognized = 0
    for row in rows:
        if not isinstance(row, dict):
            unrecognized += 1
            continue
        approved = _first_present(row, _EDIS_APPROVED_KEYS)
        total = _first_present(row, _EDIS_TOTAL_KEYS)
        if approved is None or total is None:
            unrecognized += 1
            continue
        if approved < total:
            label = row.get("isin") or row.get("tradingSymbol") or row.get("symbol") or "unknown"
            pending.append(label)

    if unrecognized == len(rows):
        return {"verified_today": None, "checked_at": checked_at,
                "detail": "eDIS inquire returned holdings but in an unrecognized shape "
                          "(see _EDIS_APPROVED_KEYS/_EDIS_TOTAL_KEYS note above).",
                "holdings_total": len(rows), "holdings_pending": 0, "pending_symbols": []}

    return {
        "verified_today": len(pending) == 0,
        "checked_at": checked_at,
        "detail": "all holdings approved" if not pending else f"{len(pending)} holding(s) pending eDIS approval",
        "holdings_total": len(rows),
        "holdings_pending": len(pending),
        "pending_symbols": pending,
    }


# ── Overnight protective stop (2026-09-19, option 3 fix) ────────────────────
def place_cnc_stop_loss_market(
    db: Session,
    *,
    is_armed: bool,
    security_id: str,
    exchange_segment: str,
    quantity: int,
    trigger_price: float,
    tag: Optional[str] = None,
) -> dict:
    """Place a STOP_LOSS_MARKET SELL order on an existing CNC holding to act
    as a protective overnight stop-loss.

    Mechanics (verified against dhanhq SDK 2.2.0, dhanhq/_order.py):
      order_type    = "STOP_LOSS_MARKET"
      price         = 0.0   (no limit peg — fill executes at market once triggered)
      trigger_price = <level> (exchange activates the order when LTP drops to this)
      product_type  = "CNC"  (must match the converted holding, not INTRADAY)
      transaction_type = "SELL"

    The SDK's place_order() accepts `trigger_price` as an explicit kwarg and
    includes it as "triggerPrice" in the JSON payload (confirmed: _order.py
    line 83 default signature, line 126 payload construction).  Dhan holds
    this as a PASSIVE order in the order book (status "PENDING" or "TRANSIT")
    until the trigger is hit — it does NOT execute immediately.

    Post-placement verification (non-blocking):
      After the REST call returns, we read the order back from get_order_list()
      and assert:
        a) the broker echoes order_type == STOP_LOSS_MARKET (not MARKET/LIMIT)
        b) status is in {PENDING, TRANSIT, OPEN} — i.e. it's live, not already
           rejected/cancelled
      If either check fails we raise RuntimeError with a full description so
      the caller (eod_squareoff.py's carry path) can treat this as a failed
      placement and fall back to squaring off the position.

    This function is NOT gated by is_armed for the same reason cancel_order/
    cancel_super_order/modify_super_order/convert_position are exempt: it
    manages exposure already taken on (adding a stop to a held CNC position),
    not opening new exposure.  The is_armed parameter is still accepted and
    checked here as a belt-and-suspenders guard, but the real caller
    (eod_squareoff.py's carry path) already verified is_armed before entering
    that branch.
    """
    if not is_armed:
        raise DhanNotArmedError(
            "position-stocks-service is not armed — refusing to place overnight "
            "protective stop order."
        )

    trigger_price_rounded = round_stop_to_tick(float(trigger_price))   # group 412: >= 0.05 tick (EXCH:16283 on a sub-250 stop)
    if trigger_price_rounded <= 0:
        raise ValueError(
            f"place_cnc_stop_loss_market: trigger_price must be > 0 "
            f"(got {trigger_price!r} -> rounded {trigger_price_rounded!r})."
        )

    client = _get_sdk_client(db)

    logger.warning(
        "position-stocks: placing REAL overnight protective stop: "
        "STOP_LOSS_MARKET SELL %s x%d trigger=₹%.2f (CNC)",
        security_id, quantity, trigger_price_rounded,
    )

    order_rate.acquire("place_order")
    resp = client.place_order(
        security_id=security_id,
        exchange_segment=exchange_segment,
        transaction_type="SELL",
        quantity=int(quantity),
        order_type="STOP_LOSS_MARKET",
        product_type="CNC",
        price=0.0,
        trigger_price=trigger_price_rounded,
        validity="DAY",
        tag=tag,
    )
    result = _extract_data(resp) or {}

    placed_order_id = str(result.get("orderId") or result.get("order_id") or "")
    if not placed_order_id:
        raise RuntimeError(
            f"place_cnc_stop_loss_market: Dhan did not return an orderId in the "
            f"placement response — treating as placement failure. "
            f"Raw result: {result!r}"
        )

    # ── Post-placement verification (blocking, raises on failure) ──────────
    # Unlike place_order()'s non-blocking best-effort check, this one MUST
    # raise if the order isn't confirmed live — the caller uses the returned
    # order_id as evidence the stop is protecting the position.  A silent
    # failure here means a carried position with no real stop.
    try:
        list_resp = client.get_order_list()
        broker_rows = _extract_data(list_resp)
        broker_rows = broker_rows if isinstance(broker_rows, list) else []
        broker_row = next(
            (r for r in broker_rows
             if str(r.get("orderId") or r.get("order_id") or "") == placed_order_id),
            None,
        )
    except Exception as e:
        raise RuntimeError(
            f"place_cnc_stop_loss_market: placed order {placed_order_id} but "
            f"get_order_list() failed during post-placement verification — "
            f"cannot confirm stop is live: {e}"
        ) from e

    if broker_row is None:
        raise RuntimeError(
            f"place_cnc_stop_loss_market: placed order {placed_order_id} but it "
            f"was NOT found in get_order_list() immediately after placement — "
            f"treating as placement failure (order may have been rejected silently)."
        )

    broker_order_type = str(
        broker_row.get("orderType") or broker_row.get("order_type") or ""
    ).upper()
    broker_status = str(
        broker_row.get("orderStatus") or broker_row.get("status") or ""
    ).upper()
    _LIVE_STATUSES = {"PENDING", "TRANSIT", "OPEN"}

    if broker_order_type not in ("STOP_LOSS_MARKET", "SL-M", "SLM"):
        raise RuntimeError(
            f"place_cnc_stop_loss_market: ORDER TYPE MISMATCH for {placed_order_id} "
            f"— sent STOP_LOSS_MARKET but Dhan reports orderType={broker_order_type!r}. "
            f"Full broker row: {broker_row!r}"
        )
    if broker_status and broker_status not in _LIVE_STATUSES:
        raise RuntimeError(
            f"place_cnc_stop_loss_market: order {placed_order_id} placed but broker "
            f"status={broker_status!r} is not a live pending state "
            f"({_LIVE_STATUSES}) — order may have been rejected immediately. "
            f"Full broker row: {broker_row!r}"
        )

    logger.info(
        "position-stocks: overnight protective stop CONFIRMED live — "
        "order_id=%s type=%s status=%s trigger=₹%.2f",
        placed_order_id, broker_order_type, broker_status, trigger_price_rounded,
    )
    result["orderId"] = placed_order_id
    return result


def cancel_cnc_stop_loss_order(
    db: Session,
    *,
    order_id: str,
) -> dict:
    """Cancel a plain (non-super) order — used to cancel an overnight
    protective stop that is no longer needed (e.g. position manually closed
    before market open, or morning recheck finds the stop already triggered).

    No is_armed check — cancelling a protective order is a risk-reducing or
    cleanup action, same policy as cancel_order() above.
    """
    client = _get_sdk_client(db)
    logger.info("position-stocks: cancelling overnight protective stop order %s", order_id)
    order_rate.acquire("cancel_order")
    resp = client.cancel_order(order_id)
    return _extract_data(resp) or {}


# ── E114: plain-order short support (orders/plain_short.py) ─────────────────────────────────────────────
def place_intraday_buy_stop(db: Session, *, is_armed: bool, security_id: str, exchange_segment: str, quantity: int, trigger_price: float,
                            tag: Optional[str] = None) -> dict:
    """BUY STOP_LOSS_MARKET, INTRADAY: the broker stop of a plain-order short (a short's stop sits ABOVE the price; Dhan fires the BUY when the LTP reaches the trigger).
    Same mechanics and the same blocking read-back as place_cnc_stop_loss_market (trigger_price kwarg, price 0): raises when Dhan gives no order id, the order is not
    in the book, the book says another order type, or its status is not live - the caller treats any raise as 'no stop exists' and covers the short."""
    if not is_armed:
        raise DhanNotArmedError("position-stocks-service is not armed - refusing to place a short's protective stop order.")
    trig = round_stop_to_tick(float(trigger_price))
    if trig <= 0:
        raise ValueError(f"place_intraday_buy_stop: trigger_price must be > 0 (got {trigger_price!r} -> {trig!r}).")
    client = _get_sdk_client(db)
    logger.warning("position-stocks: placing REAL short protective stop: STOP_LOSS_MARKET BUY %s x%d trigger=\u20b9%.2f (INTRADAY)", security_id, quantity, trig)
    order_rate.acquire("place_order")
    resp = client.place_order(security_id=security_id, exchange_segment=exchange_segment, transaction_type="BUY", quantity=int(quantity),
                              order_type="STOP_LOSS_MARKET", product_type="INTRADAY", price=0.0, trigger_price=trig, validity="DAY", tag=tag)
    result = _extract_data(resp) or {}
    oid = str(result.get("orderId") or result.get("order_id") or "")
    if not oid:
        raise RuntimeError(f"place_intraday_buy_stop: Dhan did not return an orderId (raw: {result!r}) - treating as placement failure.")
    try:
        rows = _extract_data(client.get_order_list())
        rows = rows if isinstance(rows, list) else []
        row = next((r for r in rows if str(r.get("orderId") or r.get("order_id") or "") == oid), None)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"place_intraday_buy_stop: placed {oid} but the order list could not be read, so the stop is not confirmed live: {e}") from e
    if row is None:
        raise RuntimeError(f"place_intraday_buy_stop: placed {oid} but it is not in the order list - treating as placement failure.")
    otype = str(row.get("orderType") or row.get("order_type") or "").upper()
    status = str(row.get("orderStatus") or row.get("status") or "").upper()
    if otype not in ("STOP_LOSS_MARKET", "SL-M", "SLM"):
        raise RuntimeError(f"place_intraday_buy_stop: ORDER TYPE MISMATCH for {oid}: sent STOP_LOSS_MARKET, Dhan reports {otype!r} (row: {row!r})")
    if status and status not in ("PENDING", "TRANSIT", "OPEN"):
        raise RuntimeError(f"place_intraday_buy_stop: order {oid} status {status!r} is not a live pending state (row: {row!r})")
    result["orderId"] = oid
    return result


def place_intraday_sell_stop(db: Session, *, is_armed: bool, security_id: str, exchange_segment: str, quantity: int, trigger_price: float,
                             tag: Optional[str] = None) -> dict:
    """E285 round 98 (half-sell probe only): SELL STOP_LOSS_MARKET, INTRADAY - the broker stop of a LONG whose Super Order legs were cancelled (a long's stop sits BELOW the price;
    Dhan fires the SELL when the LTP falls to the trigger). The mirror of place_intraday_buy_stop with the same blocking read-back: raises when Dhan gives no order id, the order is
    not in the book, the book says another order type, or its status is not live - the caller treats any raise as 'no stop exists'. Nothing in the live entry or exit path calls this.

    Round 151 (3 Nov, ONGC probe): Dhan REJECTED the SELL STOP_LOSS_MARKET with price 0.0: "Trigger Price should be greater than Price" (a SELL stop is checked against its price field).
    When that exact refusal comes back, the stop is sent ONCE more as a stop-limit: order_type STOP_LOSS with a limit price SELL_STOP_LIMIT_BUFFER_PCT below the trigger (at least one tick
    below, so the rule holds). The returned dict carries `order_type_sent` and `limit_price` so the probe records which form Dhan accepts. Any other refusal still raises at once."""
    if not is_armed:
        raise DhanNotArmedError("position-stocks-service is not armed - refusing to place a protective SELL stop order.")
    trig = round_stop_to_tick(float(trigger_price))
    if trig <= 0:
        raise ValueError(f"place_intraday_sell_stop: trigger_price must be > 0 (got {trigger_price!r} -> {trig!r}).")
    client = _get_sdk_client(db)

    def _send(order_type: str, price: float) -> dict:
        logger.warning("position-stocks: placing REAL protective stop: %s SELL %s x%d trigger=\u20b9%.2f price=%.2f (INTRADAY)", order_type, security_id, quantity, trig, price)
        order_rate.acquire("place_order")
        resp = client.place_order(security_id=security_id, exchange_segment=exchange_segment, transaction_type="SELL", quantity=int(quantity),
                                  order_type=order_type, product_type="INTRADAY", price=price, trigger_price=trig, validity="DAY", tag=tag)
        return _extract_data(resp) or {}

    sent_type, limit_price = "STOP_LOSS_MARKET", 0.0
    try:
        result = _send(sent_type, 0.0)
    except Exception as e:  # noqa: BLE001
        if "trigger price should be greater than price" not in str(e).lower():
            raise
        buf = float(getattr(config, "SELL_STOP_LIMIT_BUFFER_PCT", 0.5) or 0.5)
        limit_price = round_to_tick(trig * (1.0 - buf / 100.0))
        if limit_price >= trig:                       # a tiny price on a coarse tick: step one tick down
            limit_price = round_to_tick(trig - tick_size_for_price(trig))
        if limit_price <= 0 or limit_price >= trig:
            raise
        sent_type = "STOP_LOSS"
        logger.warning("position-stocks: Dhan refused the SELL STOP_LOSS_MARKET (%s); retrying once as STOP_LOSS limit %.2f under trigger %.2f", str(e)[:120], limit_price, trig)
        result = _send(sent_type, limit_price)
    oid = str(result.get("orderId") or result.get("order_id") or "")
    if not oid:
        raise RuntimeError(f"place_intraday_sell_stop: Dhan did not return an orderId (raw: {result!r}) - treating as placement failure.")
    try:
        rows = _extract_data(client.get_order_list())
        rows = rows if isinstance(rows, list) else []
        row = next((r for r in rows if str(r.get("orderId") or r.get("order_id") or "") == oid), None)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"place_intraday_sell_stop: placed {oid} but the order list could not be read, so the stop is not confirmed live: {e}") from e
    if row is None:
        raise RuntimeError(f"place_intraday_sell_stop: placed {oid} but it is not in the order list - treating as placement failure.")
    otype = str(row.get("orderType") or row.get("order_type") or "").upper()
    status = str(row.get("orderStatus") or row.get("status") or "").upper()
    ok_types = ("STOP_LOSS_MARKET", "SL-M", "SLM") if sent_type == "STOP_LOSS_MARKET" else ("STOP_LOSS", "SL", "STOP_LOSS_LIMIT")
    if otype not in ok_types:
        raise RuntimeError(f"place_intraday_sell_stop: ORDER TYPE MISMATCH for {oid}: sent {sent_type}, Dhan reports {otype!r} (row: {row!r})")
    if status and status not in ("PENDING", "TRANSIT", "OPEN"):
        raise RuntimeError(f"place_intraday_sell_stop: order {oid} status {status!r} is not a live pending state (row: {row!r})")
    result["orderId"] = oid
    result["order_type_sent"] = sent_type
    result["limit_price"] = limit_price
    return result


def get_order_row(db: Session, order_id: str) -> Optional[dict]:
    """The order-book row of one plain order, None when it is not in the book. RAISES when the book call fails (a Dhan 'failure' answer, a network error), so callers can
    tell 'not there' from 'could not read'. An answer that is not a list reads as an empty book, which callers must treat as 'not there', never as 'dead'."""
    rows = get_order_list(db)
    return next((r for r in rows if isinstance(r, dict) and str(r.get("orderId") or r.get("order_id") or "") == str(order_id)), None)


# ── Rejection classifiers (mirrors real-trade-service/execution/dhan_client.py) ─
# Added this session after screenshots confirmed all three rejection types fire
# on SELL attempts from this service too — the classifiers already exist in
# real-trade-service but were never ported here, so eod_squareoff.py and future
# exit paths had no way to distinguish them from generic failures.

_INTRADAY_CUTOFF_MARKERS = (
    "cannot be placed at this time", "intraday orders cannot be placed",
    "square off time", "square-off time", "market is closed for intraday",
)

_SECURITY_INTRADAY_RESTRICTED_MARKERS = (
    "not allowed to be traded in intraday", "not allowed to trade in intraday",
)

_INSUFFICIENT_FUNDS_MARKERS = (
    "insufficient funds", "insufficient fund", "add rs.", "add funds",
)

# 2026-09-15 fix (session41b): eMudhra and similar stocks hit NSE circuit-
# limit price bands — "Rate Not Within Ckt Limit X To Y" from Dhan's RMS.
# A circuit-limit rejection means the LIMIT price we sent fell outside the
# exchange-enforced price band for that symbol. For a BUY this happens when
# the stock has already hit its upper circuit and our order price is above
# the allowed upper band.  Retrying at the same price can NEVER succeed (the
# band only widens at the start of the next session), so we must NOT hammer
# Dhan with repeated identical orders.  The screener should also avoid
# picking circuit-hit stocks because there is no room to exit intraday.
#
# BUG FIX (session112 round 22 — PB FinTech/POLICYBZR stuck-OPEN incident,
# user-reported): Dhan's RMS uses at least two DIFFERENT phrasings for the
# same underlying rejection depending on the trigger path — the super-order
# STOP_LOSS_LEG's own rejection (and Allied Digital Services' plain-order
# rejection observed live) came back as:
#     "RMS:...:Order rejected, Stock in circuit freeze. Place order
#      within 78.95 to 113.60."
# — "circuit FREEZE", not "circuit LIMIT"/"ckt limit" — which none of the
# markers above match (confirmed: is_circuit_limit_error() returned False
# for this exact live message). The practical effect: _fire_flat_sell()'s
# EOD-squareoff/manual-exit retry loop (orders/eod_squareoff.py) treated a
# permanent, session-long circuit-freeze rejection as an "unclassified
# (possibly transient)" error — wasting retry attempts against a rejection
# that can never succeed at any price until the freeze lifts, instead of
# failing fast with the correct circuit-limit classification/notification/
# cooldown path the "Ckt limit" wording already gets. Adding the "circuit
# freeze"/"in circuit freeze" markers closes that gap; every existing
# marker is left as-is since "Rate Not Within Ckt Limit" is a real,
# separately-observed phrasing too.
_CIRCUIT_LIMIT_MARKERS = (
    "rate not within ckt limit", "not within circuit limit",
    "ckt limit", "circuit limit", "within ckt",
    "circuit freeze", "in circuit freeze",
)


def is_intraday_cutoff_error(message: str) -> bool:
    """True when Dhan rejects because the exchange intraday window has
    closed for today (~15:20-15:25 IST). Retrying the same INTRADAY order
    cannot succeed for the rest of today — caller should note the reason
    and stop hammering Dhan until the next trading day."""
    m = (message or "").lower()
    return any(marker in m for marker in _INTRADAY_CUTOFF_MARKERS)


def is_security_intraday_restricted_error(message: str) -> bool:
    """True when Dhan rejects because the symbol is on T2T/ASM/GSM
    surveillance — can NEVER be traded INTRADAY regardless of time of day.
    Caller should record the symbol in ScalpIntradayRestrictedSecurity so
    future cycles skip it before even trying to buy."""
    m = (message or "").lower()
    return any(marker in m for marker in _SECURITY_INTRADAY_RESTRICTED_MARKERS)


def is_invalid_ip_error(message: str) -> bool:
    """E285 round 95: True when Dhan refuses an order call because the request's source IP is not registered (Dhan's FAQ shows "DH-905 Invalid IP"). Same markers as orders/ip_guard."""
    from orders import ip_guard
    return ip_guard.is_ip_rejection(message)


DHAN_API_BASE = "https://api.dhan.co/v2"


def get_outbound_ip() -> Optional[str]:
    """Best-effort: the IP an IP-echo service sees for this host. Dhan's own detectedIP (get_ip_status) is the one that counts; this is the fallback when getIP cannot be read. Never raises."""
    try:
        resp = httpx.get("https://api.ipify.org?format=json", timeout=6.0)
        resp.raise_for_status()
        return resp.json().get("ip")
    except Exception as e:  # noqa: BLE001
        logger.warning("position-stocks: get_outbound_ip lookup failed: %s", e)
        return None


def get_ip_status(db: Session) -> dict:
    """E285 round 95: Dhan's own view of this host's IP (GET /v2/ip/getIP: the IPs on file, the IP Dhan detected, and whether they match), summarised by orders/ip_guard.summarize_ip_status.
    Read-only (not IP-gated, no order is touched). Raises DhanNotConnectedError when no credentials are stored; any HTTP or parse failure comes back as {verdict: UNKNOWN, error: ...}."""
    from orders import ip_guard
    creds = dhan_credentials_ro.get_decrypted_credentials(db)
    if creds is None:
        raise DhanNotConnectedError("No Dhan credentials found - connect Dhan in real-trade-service first.")
    client_id, access_token = creds
    _release_connection(db)
    outbound = get_outbound_ip()
    try:
        resp = httpx.get(f"{DHAN_API_BASE}/ip/getIP", headers={"access-token": access_token, "client-id": str(client_id), "Accept": "application/json"}, timeout=8.0)
        resp.raise_for_status()
        out = ip_guard.summarize_ip_status(resp.json(), outbound)
    except Exception as e:  # noqa: BLE001
        out = ip_guard.summarize_ip_status(None, outbound)
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        out["advice"] = "Could not read Dhan's IP status (token expired, or Dhan unreachable). " + (f"This host's IP by an echo service: {outbound}." if outbound else "")
    return out


# E285 round 95: Dhan allows 25 modifications per order. In-memory count of the successful modify_super_order calls per order id (a restart starts at 0: Dhan's own refusal then still applies).
_MODIFY_COUNT: dict = {}


def modify_count(order_id: str) -> int:
    return int(_MODIFY_COUNT.get(str(order_id), 0))


def modify_room(order_id: str) -> int:
    """How many more modifies the order can take before the cap (a large number when the cap logic is off)."""
    if not bool(getattr(config, "DHAN_MODIFY_CAP_ENABLED", True)):
        return 10 ** 6
    return int(getattr(config, "DHAN_MODIFY_CAP_PER_ORDER", 25)) - modify_count(order_id)


_MODIFY_STATS: dict = {"refused": 0}                      # E285 round 96: modifies refused at the cap since the process started


def modify_stats() -> dict:
    """E285 round 96: for GET /live/state - the cap, the reserve, how many orders are being counted, the highest count on any order, how many orders are inside the reserve (the trail has stopped on them) and how many modifies were refused at the cap."""
    cap = int(getattr(config, "DHAN_MODIFY_CAP_PER_ORDER", 25))
    reserve = max(0, int(getattr(config, "DHAN_MODIFY_RESERVE", 3)))
    counts = list(_MODIFY_COUNT.values())
    return {"enabled": bool(getattr(config, "DHAN_MODIFY_CAP_ENABLED", True)), "cap": cap, "reserve": reserve, "orders_counted": len(counts), "max_modifies_on_one_order": max(counts) if counts else 0,
            "orders_trail_stopped": sum(1 for c in counts if cap - c <= reserve), "refused_at_cap": int(_MODIFY_STATS["refused"])}


def trail_has_room(order_id: str) -> bool:
    """True while the stop TRAIL may still modify this order: it stops DHAN_MODIFY_RESERVE short of the cap so the last modifies stay for the protective moves."""
    return modify_room(order_id) > max(0, int(getattr(config, "DHAN_MODIFY_RESERVE", 3)))


class DhanModifyCapReached(RuntimeError):
    """Raised before any call to Dhan when an order has already taken DHAN_MODIFY_CAP_PER_ORDER modifies."""


def is_insufficient_funds_error(message: str) -> bool:
    """True when Dhan's RMS margin engine rejects for a funds shortfall.
    For INTRA SELL orders, this usually means Dhan is treating the order
    as a new short (no matching MIS position to net against), not a
    position close — the position_value capital is tied up, but the
    account's free margin is insufficient for the gross exposure."""
    m = (message or "").lower()
    return any(marker in m for marker in _INSUFFICIENT_FUNDS_MARKERS)


def is_circuit_limit_error(message: str) -> bool:
    """True when Dhan rejects because the order price fell outside the
    exchange-enforced circuit-breaker band for this symbol.
    Example: 'RMS:221260915797007:Rate Not Within Ckt Limit 395.25 To 592.85'
    This is a PERMANENT rejection for the current session — retrying the
    same price can never succeed.  Callers should:
      - BUY side: skip the entry; record the symbol so it is avoided for
        the rest of today (it's already at/near circuit; no intraday upside).
      - SELL side: there is nothing to do except wait — if the stock has
        hit its LOWER circuit, the stock may resume later in the session.
        Log once and do NOT hammer Dhan with retries."""
    m = (message or "").lower()
    return any(marker in m for marker in _CIRCUIT_LIMIT_MARKERS)


# ── group313: BUY placement that errored on OUR side may still have reached Dhan ──────────────────────────────────────
# A read timeout / reset / 5xx after the request left means Dhan may have accepted the entry. Treating that as "failed"
# released the capital and the symbol claim while a live position (and its stop) existed at the broker. Dhan does not echo
# correlationId/tag on this account (see main.py /dhan/live-orders), so the lookup matches on security id + side + quantity +
# a young createTime instead of an id. Fails open: any doubt -> None -> the caller keeps its old "failed" handling.
_AMBIGUOUS_TYPE_NAMES = frozenset({
    "ReadTimeout", "ReadError", "WriteError", "RemoteProtocolError", "ChunkedEncodingError", "ConnectionResetError",
    "ConnectionAbortedError", "IncompleteRead", "ServerDisconnectedError", "DhanNoOrderIdError",
})
_NOT_SENT_TYPE_NAMES = frozenset({"ConnectTimeout", "ConnectError", "PoolTimeout", "NameResolutionError", "ConnectionRefusedError"})
_AMBIGUOUS_MARKERS = (
    "read timed out", "timed out", "readtimeout", "connection reset", "connection aborted", "remote end closed",
    "server disconnected", "incompleteread", "bad gateway", "gateway time-out", "gateway timeout", "service unavailable",
)
_AMBIGUOUS_HTTP_RE = re.compile(r"(?<![\d.:])50[234](?![\d.])")      # a bare HTTP 502/503/504, not digits inside an RMS id or price
_NOT_SENT_MARKERS = ("connect timeout", "connecttimeout", "name resolution", "connection refused", "failed to establish a new connection")
_DEAD_BUY_STATUSES = frozenset({"REJECTED", "CANCELLED", "EXPIRED"})


def is_ambiguous_placement_error(exc) -> bool:
    """True when an order-placement exception does NOT prove Dhan never received the order (timeout / dropped connection /
    gateway 5xx after sending). A refused or never-established connection, and any ordinary Dhan rejection, are not ambiguous."""
    names = {c.__name__ for c in type(exc).__mro__}
    msg = str(exc or "").lower()
    if names & _NOT_SENT_TYPE_NAMES or any(m in msg for m in _NOT_SENT_MARKERS):
        return False
    if names & _AMBIGUOUS_TYPE_NAMES:
        return True
    return any(m in msg for m in _AMBIGUOUS_MARKERS) or bool(_AMBIGUOUS_HTTP_RE.search(msg))


def match_recent_buy_order(rows, security_id, quantity, now=None, within_s: float = 180.0, exclude_ids=(), transaction_type: str = "BUY") -> Optional[dict]:
    """Newest live BUY row (transaction_type="SELL" for a short entry) for this security id and exact quantity created within `within_s` seconds, whose id is not already
    ours. Needs a parseable createTime (IST when naive); without one nothing is matched. Pure."""
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    now_dt = now if isinstance(now, datetime) else datetime.now(ist)
    skip = {str(x) for x in (exclude_ids or ()) if x}
    best = None
    best_age = None
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if str(r.get("transactionType") or r.get("transaction_type") or "").upper() != (transaction_type or "BUY").strip().upper():
            continue
        if str(r.get("securityId") or r.get("security_id") or "") != str(security_id):
            continue
        if str(r.get("orderStatus") or r.get("order_status") or "").upper() in _DEAD_BUY_STATUSES:
            continue
        try:
            if int(float(r.get("quantity") or 0)) != int(quantity):
                continue
        except (TypeError, ValueError):
            continue
        oid = str(r.get("orderId") or r.get("order_id") or r.get("id") or "")
        if not oid or oid in skip:
            continue
        raw_t = r.get("createTime") or r.get("create_time")
        try:
            t = datetime.fromisoformat(str(raw_t).replace("Z", "+00:00").replace(" ", "T")[:19])
            t = t.replace(tzinfo=ist) if t.tzinfo is None else t
            age = (now_dt - t).total_seconds()
        except (TypeError, ValueError):
            continue
        if age < -30 or age > within_s:
            continue
        if best is None or age < best_age:
            best, best_age = r, age
    return best


def find_recent_buy_order(db: Session, security_id, quantity, super_order: bool = True, exclude_ids=(), within_s: float = 180.0, transaction_type: str = "BUY") -> Optional[dict]:
    """Ask Dhan (super-order list or plain order book) for a BUY that an errored placement may have created. Read-only."""
    rows = get_super_order_list(db) if super_order else get_order_list(db)
    return match_recent_buy_order(rows, security_id, quantity, exclude_ids=exclude_ids, within_s=within_s, transaction_type=transaction_type)
