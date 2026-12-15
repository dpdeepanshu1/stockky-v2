"""
config.py — Real Automatic Trade service configuration.

Encodes the four decisions confirmed 2026-08-25:

  1. Entry style   : limit order inside a bounded entry zone, time-boxed
                      validity — never a chasing market order. See
                      ENTRY_* below; enforced in entry_engine (Phase 2).
  2. Risk defaults : conservative — 1% account risk per trade, 3% max
                      daily loss, 3 concurrent positions. These are
                      SEEDED into trade_risk_config on first boot and are
                      then admin-editable via the UI (only while
                      disarmed) — this module only supplies the seed.
  3. Database      : SAME Oracle Autonomous DB the rest of Stockky uses.
                      No separate DB — new tables, same instance. See
                      oracle_compat.py / db.py, which reuse the exact
                      ORACLE_* env contract every other service already
                      has on Render.
  4. Dhan token    : manual daily paste by default (DHAN_TOTP_ENABLED
                      defaults False). TOTP auto-refresh is wired as an
                      opt-in path in auth/dhan_credentials.py so flipping
                      it on later needs no code changes, only an env var
                      + the TOTP secret.

Nothing in this file talks to the network or the DB — it's pure
environment/constant resolution so every other module can import it
without side effects.
"""
from __future__ import annotations

import os

from env_util import env_float_safe, env_int_safe  # E503: a typo / blank setting must not stop the import
# ── Service identity ────────────────────────────────────────────────────────
SERVICE_NAME = "real-trade-service"
PORT = int(((os.getenv("PORT") or "").strip() or "8005"))

# ── Upstream Stockky services (recommendations only — this service never
#    writes back into api-gateway's data) ───────────────────────────────────
API_GATEWAY_URL = (os.getenv("API_GATEWAY_URL") or "").strip().rstrip("/") or "https://stockky-api-gateway.onrender.com"

def _env_url(name: str, default: str, rstrip: bool = True) -> str:
    """URL setting from the environment with a blank-safe fallback.

    os.getenv(name, default) only falls back when the variable is UNSET, so an empty or
    whitespace-only value (a blank Render dashboard variable, `NAME=` in an env_file) overrode a working
    default and every request went to "/path". Blank / whitespace-only (and, with rstrip, slash-only)
    values now use `default`; padded values are trimmed.
    """
    raw = (os.getenv(name) or "").strip()
    if rstrip:
        raw = raw.rstrip("/")
    return raw or (default.rstrip("/") if rstrip else default)


# Short-Term Trading Upgrade (2026-09-02): analysis-intelligence-service's
# event sub-service, used only by watchlist_engine/sources.py's Tier 2
# fallback (raw catalyst feed, pre-scoring — see that module's docstring).
# Independent from API_GATEWAY_URL so Tier 2 keeps working via its own
# circuit breaker even when api-gateway (Tier 1) is unhealthy.
EVENT_URL = _env_url("EVENT_URL", "https://stockky-event-tracker.onrender.com")

# 2026-09-11 fix — needed for the volume-shock quality gate (see
# candidate_engine/candidates.py's _quality_gate_fund_tech). Mirrors the
# exact same ANALYSIS_INTELLIGENCE_URL / TECHNICAL_URL / FUNDAMENTAL_URL
# pattern decision-prediction-service and api-gateway already use — this
# service just never defined them because nothing here called into
# analysis-intelligence-service before now. docker-compose.yml sets
# TECHNICAL_URL/FUNDAMENTAL_URL explicitly for the container network; the
# onrender.com defaults below match the Render-hosted deployment already
# used by ANALYSIS_INTELLIGENCE_URL elsewhere in this codebase.
_ANALYSIS_INTELLIGENCE_URL = _env_url("ANALYSIS_INTELLIGENCE_URL", "https://analysis-intelligence-service.onrender.com")
TECHNICAL_URL = _env_url("TECHNICAL_URL", f"{_ANALYSIS_INTELLIGENCE_URL}/technical")
FUNDAMENTAL_URL = _env_url("FUNDAMENTAL_URL", f"{_ANALYSIS_INTELLIGENCE_URL}/fundamental")

# ── Admin auth (Layer 1) ─────────────────────────────────────────────────────
# Argon2id hash of the admin password — generate once with:
#   python -c "from argon2 import PasswordHasher; print(PasswordHasher().hash('yourpassword'))"
# and paste the hash (never the plaintext) into Render's env. If unset, the
# service refuses to boot into a usable state (see main.py startup check) —
# there is no default password.
#
# IMPORTANT — the hash looks like $argon2id$v=19$m=65536,t=3,p=4$....
# The leading `$argon2id`, `$v=19`, `$m=...` segments are NOT dollar-sign
# escapes for you to strip; they're part of the hash. BUT if you put that
# raw string in a local .env file that docker-compose loads (not Render's
# own env UI), docker-compose's own variable interpolation will try to
# expand $argon2id / $v / $m / ... as if THEY were variables — which is
# exactly the "variable is not set. Defaulting to a blank string" warnings
# and the resulting auth failures. Two ways to avoid that entirely:
#   1. In .env (docker-compose only — never needed on Render), double every
#      literal $ as $$:  ADMIN_PASSWORD_HASH=$$argon2id$$v=19$$m=65536,...
#   2. Or set ADMIN_PASSWORD_HASH_B64 instead (base64 of the raw hash) —
#      no $ characters, so no interpolation problem, on either platform:
#        python -c "import base64; print(base64.b64encode(b'<hash>').decode())"
# Either input is accepted; ADMIN_PASSWORD_HASH takes priority if both are set.
_ADMIN_HASH_B64 = (os.getenv("ADMIN_PASSWORD_HASH_B64") or "").strip()
if _ADMIN_HASH_B64 and not (os.getenv("ADMIN_PASSWORD_HASH") or "").strip():
    try:
        import base64 as _b64
        ADMIN_PASSWORD_HASH = _b64.b64decode(_ADMIN_HASH_B64).decode("utf-8").strip()
    except Exception:
        ADMIN_PASSWORD_HASH = ""
else:
    ADMIN_PASSWORD_HASH = (os.getenv("ADMIN_PASSWORD_HASH") or "").strip()
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")

# Session token signing secret + lifetime. Idle timeout is intentionally
# short (real-money surface) — every mutating call re-validates the session,
# not just page load (see auth/admin_auth.py).
SESSION_SECRET = (os.getenv("SESSION_SECRET") or "").strip()
SESSION_IDLE_TIMEOUT_MINUTES = env_int_safe("SESSION_IDLE_TIMEOUT_MINUTES", 30, positive=True)

# group 460: "Change password" on the login page. OFF unless true here; the new password is one DB row shared with the other trading service
# (keep the flag the same on both). ADMIN_IGNORE_PASSWORD_OVERRIDE=true is lock-out recovery: the env hash is used again.
ADMIN_PASSWORD_CHANGE_ENABLED = (os.getenv("ADMIN_PASSWORD_CHANGE_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")
ADMIN_IGNORE_PASSWORD_OVERRIDE = (os.getenv("ADMIN_IGNORE_PASSWORD_OVERRIDE") or "").strip().lower() in ("1", "true", "yes", "on")

# ── Dhan credential encryption (Layer 2) ─────────────────────────────────────
# Fernet key encrypting the stored Dhan client-id/access-token at rest.
# Generate once with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
DHAN_CREDENTIAL_ENC_KEY = (os.getenv("DHAN_CREDENTIAL_ENC_KEY") or "").strip()

# Decision 4: manual token paste by default. Dhan access tokens are
# generated from the Dhan developer console (web.dhan.co → DhanHQ Trading
# APIs → generate access token) and are valid for DHAN_TOKEN_LIFETIME_DAYS.
# Confirmed directly against this account's own Dhan dashboard: manual
# (non-TOTP) tokens here expire in ~24h — default set to 1 day accordingly.
# Override via env if a different plan/account issues longer-lived tokens.
# With DHAN_TOTP_ENABLED=False, the service surfaces "🔴 Token expired —
# reauthenticate" and auto-disarms rather than silently failing orders
# (see auth/dhan_credentials.py:is_token_valid / gate state machine in
# main.py).
# Flip DHAN_TOTP_ENABLED to true + set DHAN_TOTP_SECRET once TOTP is
# enabled on the Dhan account, and the same background refresh job
# self-heals the token instead.
DHAN_TOKEN_LIFETIME_DAYS = env_float_safe("DHAN_TOKEN_LIFETIME_DAYS", 1, positive=True)
DHAN_TOTP_ENABLED = os.getenv("DHAN_TOTP_ENABLED", "false").lower() == "true"
DHAN_TOTP_SECRET = (os.getenv("DHAN_TOTP_SECRET") or "").strip()  # only read when the above is true

# §2 proactive TOTP refresh loop (execution/auto_pilot.py:_totp_refresh_loop,
# auth/dhan_credentials.py:token_needs_refresh). Added alongside the
# 2026-09-01 TOTP proactive-refresh fix but missed from config.py at the
# time — caused AttributeError on startup (auto_pilot.start() logs both
# values unconditionally, even with DHAN_TOTP_ENABLED=false). Fixed here.
# How often the background loop wakes to check whether the current Dhan
# token is inside the refresh margin. No-op wake (cheap) while
# DHAN_TOTP_ENABLED=false.
DHAN_TOTP_REFRESH_CHECK_INTERVAL_SECONDS = max(
    60, env_int_safe("DHAN_TOTP_REFRESH_CHECK_INTERVAL_SECONDS", 900)
)
# How close to the token's effective expiry (DHAN_HARD_CAP_HOURS-clamped,
# see auth/dhan_credentials.py:_effective_expiry) the loop proactively
# refreshes, instead of waiting for it to actually expire.
DHAN_TOTP_REFRESH_MARGIN_HOURS = env_float_safe("DHAN_TOTP_REFRESH_MARGIN_HOURS", 2, lo=0)

# Dhan sandbox vs live base URL — sandbox is the default until Phase 2's
# validation runs are done. NOTE: nothing imports DHAN_BASE_URL yet (the order path goes through
# the Dhan SDK and execution/dhan_client.py's eDIS calls hardcode https://api.dhan.co/v2), so this
# value is only a resolved, validated setting for now.
_DHAN_DEFAULT_BASE = "https://api.dhan.co/v2"


def _dhan_base_url(name: str) -> str:
    """Dhan REST base from the environment, never blank and never a non-https host.

    os.getenv(name, default) only falls back when the variable is UNSET, so a blank
    DHAN_LIVE_URL (`DHAN_LIVE_URL=` in an env_file) became "" and every order call went to
    "/orders". Blank / whitespace-only / slash-only values use the official base. A value
    that is not https:// is refused (the access token travels on this URL), so it also falls
    back to the official base instead of sending the token over plain http or to a typo host.
    """
    raw = (os.getenv(name) or "").strip().rstrip("/")
    if raw.lower().startswith("https://") and len(raw) > len("https://"):
        return raw
    return _DHAN_DEFAULT_BASE


# A blank DHAN_ENV used to raise KeyError at import; blank now means the safe default (sandbox).
# A non-blank value that is neither "sandbox" nor "live" still fails fast, with a clear message.
DHAN_ENV = (os.getenv("DHAN_ENV") or "").strip().lower() or "sandbox"  # "sandbox" | "live"
if DHAN_ENV not in ("sandbox", "live"):
    raise ValueError(f"DHAN_ENV must be 'sandbox' or 'live', got {DHAN_ENV!r}")
DHAN_BASE_URL = {
    "sandbox": _dhan_base_url("DHAN_SANDBOX_URL"),  # Dhan uses one base URL for both;
    "live": _dhan_base_url("DHAN_LIVE_URL"),        # sandbox = separate app/token
}[DHAN_ENV]

# ── Decision 1: entry style — bounded limit order, time-boxed ──────────────
ENTRY_ORDER_TYPE = "LIMIT"
ENTRY_ZONE_UPPER_PCT = env_float_safe("ENTRY_ZONE_UPPER_PCT", 0.5, lo=0)   # limit at most +0.5% above signal price
ENTRY_VALIDITY_MINUTES = env_int_safe("ENTRY_VALIDITY_MINUTES", 15, positive=True)  # one candle; cancel-and-reassess if unfilled
ENTRY_NO_CHASE = True  # never re-price an unfilled entry upward; re-evaluate next cycle instead

# 2026-09-08 fix (holdings-sync ghost-position reconciliation — see
# portfolio.holdings_sync_reconcile): a REAL position this service booked
# OPEN from an order Dhan's orderbook reported as TRADED/COMPLETE, but that
# never actually shows up in Dhan's own get_positions()/get_holdings()
# snapshot on a later cycle, is treated as a ghost and force-closed rather
# than left open forever pointing at shares this account doesn't actually
# hold (root cause of Stockky showing 19 OPEN positions against only 4 real
# Dhan holdings). This guard window exists purely to avoid a false positive
# on a position that filled only seconds/minutes ago — Dhan's own
# positions/holdings feed isn't guaranteed to reflect a same-cycle fill
# instantly, so a position younger than this is left alone and re-checked
# next cycle instead of being force-closed on its very first pass.
HOLDINGS_SYNC_GUARD_MINUTES = env_int_safe("HOLDINGS_SYNC_GUARD_MINUTES", 30, lo=0)

# E285 round 168 (CHOICEIN, 3 Nov): holdings_sync_reconcile reads a Dhan positions row's netQty as the shares held (a closed same-day row has netQty 0 and buyQty > 0 and used
# to read as "still held", so a stale OPEN row was never closed). false = the old max(netQty, buyQty) reading.
HOLDINGS_SYNC_NET_QTY = ((os.getenv("HOLDINGS_SYNC_NET_QTY") or "").strip() or "true").lower() == "true"

# E172: when Dhan's holdings AND positions both come back empty while this book has open REAL positions, the empty answer must be
# seen again after this many seconds before anything is force-closed (an empty reply during an outage would otherwise close every
# position older than the guard above). 0 = old behaviour (close on the first empty read).
HOLDINGS_SYNC_EMPTY_CONFIRM_SECONDS = env_int_safe("HOLDINGS_SYNC_EMPTY_CONFIRM_SECONDS", 120, lo=0)

# A13: hourly read-only broker-vs-book drift check (execution/hourly_reconcile.py). 0 = off. It never changes the book;
# it reports drift (GET /reconcile-report/REAL) and sends one Telegram message when the drift set changes.
HOURLY_RECONCILE_INTERVAL_MINUTES = max(0, env_int_safe("HOURLY_RECONCILE_INTERVAL_MINUTES", 60))
# A REAL order still PLACED / PARTIAL after this many minutes is reported as a stale order.
HOURLY_RECONCILE_STALE_ORDER_MINUTES = max(10, env_int_safe("HOURLY_RECONCILE_STALE_ORDER_MINUTES", 90))

# E-stuck-order: Dhan's order book (GET /orders) lists TODAY's orders only, and every order this service sends is validity DAY. A REAL order that is
# still PLACED / PARTIAL this many hours after it was sent, and that Dhan no longer lists, cannot be live: reconcile asks Dhan for the order by id
# and, failing that, closes it locally (a SELL only when the broker still holds the shares), so it stops blocking the stop-loss / target checks of
# its symbol. 0 = off (old behaviour: wait for ever).
RECONCILE_INVISIBLE_ORDER_HOURS = max(0, env_int_safe("RECONCILE_INVISIBLE_ORDER_HOURS", 24))

# ── 2026-09-08 — cycle-level entry quality filter (user-requested calibration
# improvement, SyncContext STOCKKY decision #30) ────────────────────────────
# Gates 1-5 in entry_engine/entry.py (actionable label / live price / regime /
# drift / R:R floor) plus risk_engine's per-trade and portfolio caps are all
# INDEPENDENT per-candidate checks — a mediocre setup that just barely clears
# every individual floor gets entered exactly like a genuinely strong one.
# Watching the live book (2026-09-08: 19 open REAL positions, a large
# majority small losers) showed this concretely: too many marginal setups
# were being let through, diluting capital across weak candidates instead of
# concentrating it in the best few the pipeline found *that cycle*.
#
# This adds one more gate AFTER a candidate has already individually cleared
# gates 1-5 and risk_engine: rank every risk-approved candidate THIS CYCLE
# against each other by a composite quality score (see
# entry_engine.entry._composite_quality_score) and only actually place orders
# for the top ENTRY_MAX_NEW_PER_CYCLE of them, and only if that composite
# score also clears ENTRY_MIN_COMPOSITE_SCORE. Everything that was
# risk-approved but didn't make the cut is left WAIT (not REJECTED — a
# genuinely good setup, just not the best of this cycle's batch) so it's
# still visible next cycle instead of being silently discarded.
ENTRY_CYCLE_QUALITY_FILTER_ENABLED = ((os.getenv("ENTRY_CYCLE_QUALITY_FILTER_ENABLED") or "").strip() or "true").lower() == "true"
ENTRY_MAX_NEW_PER_CYCLE = env_int_safe("ENTRY_MAX_NEW_PER_CYCLE", 3, lo=0)

# group 332: "best 3 to 5" shortlist inside Gate 6 + Market Board nudge (entry_engine/shortlist.py, board_client.py).
#   ENTRY_SHORTLIST_ENABLED    best ENTRY_SHORTLIST_MAX risk-approved candidates are ranked; entries come from its first ENTRY_MAX_NEW_PER_CYCLE
#   ENTRY_BOARD_NUDGE_ENABLED  position-stocks Market Board conviction/rank/zone/chase moves the composite by at most +/-ENTRY_BOARD_MAX_NUDGE
#   ENTRY_FETCH_BY_CONVICTION  an entry pass looks at the 20 highest-conviction queued rows (+5 oldest), not just the 20 oldest
# Ranking only: no gate is lowered, every one fails open (no board = no nudge).
def _g332(name: str, default: str) -> str:
    return (os.getenv(name) or "").strip() or default
ENTRY_SHORTLIST_ENABLED = _g332("ENTRY_SHORTLIST_ENABLED", "true").lower() not in ("0", "false", "no", "off")
ENTRY_SHORTLIST_MAX = max(1, min(10, int(_g332("ENTRY_SHORTLIST_MAX", "5"))))
# group 335: when a selected pick's broker placement fails for a reason about that symbol, the next shortlisted pick is placed in the same cycle
# (ENTRY_SHORTLIST_FALLTHROUGH=false = old behaviour: it waits for the next cycle).
ENTRY_SHORTLIST_FALLTHROUGH = _g332("ENTRY_SHORTLIST_FALLTHROUGH", "true").lower() not in ("0", "false", "no", "off")
ENTRY_BOARD_NUDGE_ENABLED = _g332("ENTRY_BOARD_NUDGE_ENABLED", "true").lower() not in ("0", "false", "no", "off")
ENTRY_BOARD_MAX_NUDGE = float(_g332("ENTRY_BOARD_MAX_NUDGE", "6.0"))
ENTRY_BOARD_CACHE_TTL_S = float(_g332("ENTRY_BOARD_CACHE_TTL_S", "30"))
ENTRY_BOARD_TIMEOUT_S = float(_g332("ENTRY_BOARD_TIMEOUT_S", "2.5"))
ENTRY_BOARD_URL = _g332("ENTRY_BOARD_URL", _g332("POSITION_STOCKS_SERVICE_URL", "http://position-stocks-service:8006").rstrip("/") + "/board")
ENTRY_FETCH_BY_CONVICTION = _g332("ENTRY_FETCH_BY_CONVICTION", "true").lower() not in ("0", "false", "no", "off")
# group 338: the entry engine is long-only, so a risk-approved candidate the Market Board ranks BEARISH is left out of the shortlist whenever
# at least one non-bearish candidate remains (upper-circuit entries keep their bypass). ENTRY_SHORTLIST_DROP_BEARISH=false = nudge only (group332).
ENTRY_SHORTLIST_DROP_BEARISH = _g332("ENTRY_SHORTLIST_DROP_BEARISH", "true").lower() not in ("0", "false", "no", "off")
# group 338: Top picks cards (entry_engine/top_picks.py, GET /top-picks/{mode}). Display only.
#   TOP_PICKS_N cards shown (best 3 to 5) | TOP_PICKS_MIN_SHOWN fewer fresh engine picks than this -> strongest bullish board rows fill the list
#   (flagged "board preview") | TOP_PICKS_FRESH_S how long an entry cycle's shortlist counts as fresh | TOP_PICKS_MIN_CONVICTION preview floor
TOP_PICKS_N = max(1, min(10, int(_g332("TOP_PICKS_N", "5"))))
TOP_PICKS_MIN_SHOWN = max(0, min(10, int(_g332("TOP_PICKS_MIN_SHOWN", "3"))))
TOP_PICKS_FRESH_S = max(30.0, float(_g332("TOP_PICKS_FRESH_S", "900")))
TOP_PICKS_MIN_CONVICTION = float(_g332("TOP_PICKS_MIN_CONVICTION", "60"))
ENTRY_MIN_COMPOSITE_SCORE = env_float_safe("ENTRY_MIN_COMPOSITE_SCORE", 50.0)
# Weights must sum to 1.0 — conviction (the pipeline's own scoring across
# analysis-intelligence/decision-prediction), reward:risk (how much upside
# per unit of downside this specific setup offers), and drift safety (how
# close price still is to the original signal — a candidate that's already
# run far from its signal is chasing, even if it still numerically clears
# the drift gate).
# 2026-09-09 reweight (session20 — see CHANGES_2026-09-09_GATE6_RR_WEIGHT_
# STRUCTURAL_FIX.md): rr_norm was carrying 35% of the composite on the
# assumption R:R varies meaningfully between setups (up toward the 4.0
# ceiling for a great one). It doesn't — _atr_stop_target_pct() derives
# target_pct as stop_pct * (ATR_TARGET_MULTIPLIER/ATR_STOP_MULTIPLIER), a
# FIXED 2.0:1 ratio (3.0/1.5) for every ATR-based candidate and 2.03:1 for
# the flat fallback (6.5/3.2), always — never higher, regardless of setup
# quality. Since MIN_REWARD_RISK_RATIO is also 2.0, rr_norm is ~0 for
# virtually every candidate that ever reaches Gate 6, every cycle, by
# construction — not because the setups are weak. That made the 50-point
# floor arithmetically unreachable for anything below HIGH_CONVICTION even
# after the same-day conviction-score bump above (base tier tops out at
# conviction(60)*0.50 + ~0 + drift(15) = 45, never 50, at ANY drift value —
# confirmed against live session20 data: 30+ risk-approved candidates all
# stuck at composite 40-47.5, zero entries all day). Rebalanced weight off
# the non-discriminating RR term and onto drift-safety, which does vary
# per-candidate and is exactly what Gate 6's own docstring says it should
# reward. RR keeps a small (10%) weight rather than 0 in case a future fix
# to _atr_stop_target_pct (e.g. technical-level-based targets) makes it
# genuinely variable again — no need to touch this file when that happens.
ENTRY_COMPOSITE_WEIGHT_CONVICTION = env_float_safe("ENTRY_COMPOSITE_WEIGHT_CONVICTION", 0.65, lo=0)
ENTRY_COMPOSITE_WEIGHT_RR = env_float_safe("ENTRY_COMPOSITE_WEIGHT_RR", 0.10, lo=0)
ENTRY_COMPOSITE_WEIGHT_DRIFT = env_float_safe("ENTRY_COMPOSITE_WEIGHT_DRIFT", 0.25, lo=0)
# R:R at or above this is scored as "excellent" (100/100 on that sub-score) —
# not a hard ceiling on trades, only on how much extra composite credit an
# already-generous R:R keeps earning past this point.
ENTRY_COMPOSITE_RR_CEILING = env_float_safe("ENTRY_COMPOSITE_RR_CEILING", 4.0, lo=0)

# 2026-09-09 fix (session20 — see candidate_engine/candidates.py's
# _recently_candidated_symbols docstring for the full incident): a candidate
# WAIT'd ONLY by Gate 6's cycle-level concentration filter (risk-approved,
# just not in this cycle's top ENTRY_MAX_NEW_PER_CYCLE, or below the
# composite floor) is marked consumed immediately, same as an ENTER or a
# real gate-1-5/risk_engine WAIT. Without this, that symbol was silently
# excluded from re-candidacy for the full CANDIDATE_DEDUPE_COOLDOWN_HOURS
# (6h) / volume_shock's 2h — contradicting Gate 6's own WAIT message, which
# tells the dashboard it's "re-evaluated fresh next cycle". This is how
# soon (in minutes) such a symbol becomes eligible again — set close to
# AUTO_PILOT_INTERVAL_SECONDS (180s default) with headroom, not to the
# multi-hour dedupe window. Gate 1-5/risk_engine WAITs and real ENTERs are
# unaffected — they keep the full cooldown.
ENTRY_GATE6_REQUEUE_MINUTES = env_int_safe("ENTRY_GATE6_REQUEUE_MINUTES", 15, lo=0)

# 2026-09-10 (session22): candidates re-queued overnight by the EOD signal
# scan (see auto_pilot._eod_signal_scan / _prepick and config's
# EOD_SIGNAL_SCAN_* block below) get a flat bonus added to their raw
# composite score before Gate 6 ranks the cycle. Rationale: these candidates
# already survived a full day's price action (today's move didn't fade into
# the close) AND a second, end-of-day re-scan of the source feeds (catching
# results/board/bulk-block catalysts that landed AFTER the candidate was
# first seen this morning) — that's strictly more confirmation than an
# intraday candidate gets, so it earns a modest ranking boost, not a floor
# bypass like UPPER_CIRCUIT's. Still has to clear every individual gate
# (extension/drift caps, risk_engine, cash) fresh at tomorrow's open — the
# bonus only affects Gate 6's cross-candidate ranking, never gates 1-5.
ENTRY_OVERNIGHT_PRIORITY_BONUS = env_float_safe("ENTRY_OVERNIGHT_PRIORITY_BONUS", 12.0)

# ── Decision 2: conservative risk defaults (seed values only — admin can
#    edit via UI while disarmed; risk_engine always reads the live DB row,
#    never these constants directly, once trade_risk_config exists) ────────
# 2026-09-21 fix (session79 cold-start audit): was 1.0. At this account's
# equity (~₹10,962 after the two other services' capital split), 1% capped
# max_trade_risk at ₹109.62 — below the per-share risk of almost every
# NSE stock above ~₹100, so gate 5 (per_trade_risk_cap) rejected "even 1
# share" on nearly every candidate. Raised to 5.0 (max_trade_risk ≈ ₹548)
# so a normal ATR-based stop distance can actually size a trade. Existing
# DB rows already seeded at the old 1.0 default are corrected on startup —
# see main.py's _migrate_risk_defaults().
# E46 (2026-10-23): 5.0 -> 2.0. group322 already caps one trade's risk at the daily-loss % (3.0), so 5.0 never applied in full; the Rs 3,000
# MAX_TRADE_VALUE cap decides the real size. 2.0 matches position-stocks and still leaves room (Rs ~219 at ~Rs 11k equity, where 1.0 starved
# entries). Rows still at 5.0 that no admin edited are moved once by _migrate_risk_default_e46().
DEFAULT_RISK_PER_TRADE_PCT = env_float_safe("DEFAULT_RISK_PER_TRADE_PCT", 2.0, lo=0, hi=100)
# ── Market Weather (market-state layer, 2026-10-23) ──────────────────────────────────────────────────────────────────────────────────
# MARKET_STATE_MODE: off | live (ships live; a stale "shadow" value now reads as live). The calibration-runner may only TIGHTEN, for one day, through control/kit.py overlays,
# and only while the mode is `live`. The two multipliers below are 1.0 / 0 by default, so with no overlay trading is byte-for-byte as before.
#   MARKET_STATE_RISK_MULT      0.1 .. 1.0  multiplies the per-trade risk % (risk_engine/engine.py); 1.0 = no change
#   MARKET_STATE_CONVICTION_ADD 0 .. 20     added to the minimum conviction score (candidate_engine/candidates.py _min_conviction()); 0 = no change
# Read at call time everywhere (scripts/check_control_catalog.py proves it).
def _ms_float(name, default, lo, hi):
    try:
        v = float(((os.getenv(name) or "").strip() or str(default)))
    except (TypeError, ValueError):
        return float(default)
    if v != v:                       # NaN
        return float(default)
    return min(hi, max(lo, v))


def _ms_mode(name="MARKET_STATE_MODE", default="live"):
    v = ((os.getenv(name) or "").strip().lower()) or default
    return v if v in ("off", "live") else default


MARKET_STATE_MODE = _ms_mode()
MARKET_STATE_RISK_MULT = _ms_float("MARKET_STATE_RISK_MULT", 1.0, 0.1, 1.0)
MARKET_STATE_CONVICTION_ADD = _ms_float("MARKET_STATE_CONVICTION_ADD", 0.0, 0.0, 20.0)
DEFAULT_MAX_DAILY_LOSS_PCT = env_float_safe("DEFAULT_MAX_DAILY_LOSS_PCT", 3.0, lo=0, hi=100)
# E273 round 22: 5 open positions (was 3). The TOTAL open-risk cap below (DEFAULT_MAX_PORTFOLIO_RISK_PCT, 5 %) still binds, so five positions share it: each full-size
# trade risks up to the per-trade %, and a new BUY that would take total open risk over the cap is refused (risk_engine rule 6). Applies at once while the stored row
# was not saved by an admin (risk_engine/effective_risk.effective_max_positions); a value saved through PUT /risk-config overrides it.
DEFAULT_MAX_CONCURRENT_POSITIONS = env_int_safe("DEFAULT_MAX_CONCURRENT_POSITIONS", 5, lo=0)
# E276 round 61 (decision): this 5 % stage 0 base stays (not 6 to 8 %); see position-stocks HEAT_LIMIT_PCT. The ladder raises it one point per stage with evidence.
DEFAULT_MAX_PORTFOLIO_RISK_PCT = env_float_safe("DEFAULT_MAX_PORTFOLIO_RISK_PCT", 5.0, lo=0, hi=100)
# E276 round 50: the cap above now also counts position-stocks-service's published open risk and a gap allowance on carried positions, against the COMBINED pool
# (risk_engine/portfolio_heat.py). A missing / stale / earlier-day peer row reads as none, which is the old own-pool-only cap (fail-open).
PORTFOLIO_HEAT_SHARED_ENABLED = (os.getenv("PORTFOLIO_HEAT_SHARED_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
HEAT_GAP_DEFAULT_PCT = env_float_safe("HEAT_GAP_DEFAULT_PCT", 1.5, lo=0)   # allowance for a carried stock with no cached p95 gap
HEAT_PEER_MAX_AGE_S = env_float_safe("HEAT_PEER_MAX_AGE_S", 900, lo=0)     # peer row older than this reads as none (fail-open)
# E285 round 87: every Dhan order call this service makes (entry, cancel, resting stop, resting stop cancel) is appended to the account-wide one-second window (a file on the shared-runtime volume, execution/shared_rate_window.py) so
# position-stocks-service can hold its stop / target modifies back while the account is near Dhan's 10 requests a second. This service only RECORDS: it never waits, and a file that cannot be used changes nothing here.
ORDER_RATE_SHARED_ENABLED = (os.getenv("ORDER_RATE_SHARED_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
# E276 round 53: a carried stock's allowance uses its OWN 95th-percentile overnight gap (daily bars, cached 12 h, fetched in the background), never below
# HEAT_GAP_MIN_PCT; until it is known, or when it cannot be fetched, the flat HEAT_GAP_DEFAULT_PCT applies. HEAT_GAP_P95_ENABLED off = always the flat default.
# E276 round 59: the Real Trade risk ladder. A setup with 100+ closed REAL trades (setup stamp readable) and a positive 90 % lower bound of its average R (stage 1), or 300+ and a bound above
# +0.05R (stage 2), has the total open-risk limit raised by RISK_LADDER_HEAT_STEP_PCT per stage; the last 20 closed trades net negative drops it one stage. Stage 0 = DEFAULT_MAX_PORTFOLIO_RISK_PCT.
# Off = the base limit only. Any error = stage 0. Cached RISK_LADDER_CACHE_S seconds.
RISK_LADDER_ENABLED = (os.getenv("RISK_LADDER_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
RISK_LADDER_HEAT_STEP_PCT = env_float_safe("RISK_LADDER_HEAT_STEP_PCT", 1.0, lo=0)
RISK_LADDER_CACHE_S = env_float_safe("RISK_LADDER_CACHE_S", 300, lo=0)
# E285 round 95: the other two halves of the ladder (the Position Stocks twin has had them since E276 rounds 55 / 56).
# RISK_LADDER_LOSS_DAYS_ENABLED: a stage above 0 drops one more stage when the daily loss limit (the REAL risk row's max_daily_loss_pct of the equity) was hit on 2 or more of the last 5 trading days
# (net P&L per day from trade_pnl_daily). RISK_LADDER_RISK_ENABLED: per-trade risk rises with the stage, risk % x (1 + stage x RISK_LADDER_RISK_STEP) = 2 % -> 2.5 % (stage 1) -> 3 % (stage 2; stage 3 stays at 3 %).
# The 3 % daily-loss cap on per-trade risk, the per-trade value cap, the heat limit and free cash still bound it. Stage 0 = today's size. Any error = no change.
RISK_LADDER_LOSS_DAYS_ENABLED = (os.getenv("RISK_LADDER_LOSS_DAYS_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
RISK_LADDER_RISK_ENABLED = (os.getenv("RISK_LADDER_RISK_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
RISK_LADDER_RISK_STEP = env_float_safe("RISK_LADDER_RISK_STEP", 0.25, lo=0)
HEAT_GAP_MIN_PCT = env_float_safe("HEAT_GAP_MIN_PCT", 0.5, lo=0)   # floor on the cached p95 gap
HEAT_MISSING_STOP_PCT = max(0.0, env_float_safe("HEAT_MISSING_STOP_PCT", 6.0))   # E360: portfolio heat counts a position with no usable stop and no initial_stop_distance as risking this % of its entry (0 = old behaviour, counts 0)
HEAT_GAP_P95_ENABLED = (os.getenv("HEAT_GAP_P95_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
# E276 round 60: same-sector rule. A new BUY in a sector that already holds an open long (this service or position-stocks-service, from its published split)
# counts SECTOR_HEAT_MULT x its own risk plus that sector's open risk. Unlisted ("Other") names are not a sector. Off = no surcharge. risk_engine/engine.py reads these two env vars itself.
SECTOR_HEAT_ENABLED = (os.getenv("SECTOR_HEAT_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
SECTOR_HEAT_MULT = env_float_safe("SECTOR_HEAT_MULT", 1.5, lo=0)
DEFAULT_STALE_DATA_SECONDS = env_int_safe("DEFAULT_STALE_DATA_SECONDS", 30, positive=True)
DEFAULT_MAX_TICK_VOLATILITY_MULT = env_float_safe("DEFAULT_MAX_TICK_VOLATILITY_MULT", 2.0, lo=0)

# ── Decision 3: same Oracle DB, new schema — see oracle_compat.py / db.py.
#    No separate DATABASE_URL default here on purpose: this service must be
#    pointed at the SAME instance as the rest of Stockky via the same
#    ORACLE_DSN / ORACLE_WALLET_DIR / ORACLE_WALLET_PASSWORD env vars, or
#    (on Render/Neon for local dev) the same DATABASE_URL. ─────────────────
DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()

# ── Paper-mode default capital (DEMO account seed, admin-editable) ─────────
DEFAULT_DEMO_CAPITAL = env_float_safe("DEFAULT_DEMO_CAPITAL", 100000, lo=0)

# ── Auto-Pilot (2026-08-27) — runs /cycle/run/{mode} on a server-side timer
#    so armed trading keeps working with the dashboard closed. Off by
#    default per mode (see models.TradeGateState.auto_pilot_enabled) —
#    this only controls HOW OFTEN it ticks once an admin turns it on for
#    a given mode; it never arms anything by itself. ──────────────────────
AUTO_PILOT_INTERVAL_SECONDS = max(30, env_int_safe("AUTO_PILOT_INTERVAL_SECONDS", 180))
# If true, sends a Telegram message on every tick even when nothing
# happened (useful to confirm the loop is alive); default is quiet —
# only notify when a cycle actually entered/filled/exited something.
AUTO_PILOT_NOTIFY_HEARTBEAT = os.getenv("AUTO_PILOT_NOTIFY_HEARTBEAT", "false").lower() == "true"

# ── Scheduled automation (2026-08-31) — three OPTIONAL, time-of-day features
#    layered on top of auto-pilot. ALL DEFAULT OFF. These are the process-level
#    kill-switches: a feature runs only when BOTH its env flag here is true AND
#    the per-mode UI toggle (models.TradeGateState.*_enabled) is on AND the mode
#    is armed. Leaving these false means the new loop is inert no matter what the
#    dashboard shows — the intended posture until the whole flow is proven in
#    DEMO. Times are IST 'HH:MM'.
#
#      PREPICK        ~09:00 pre-open: refresh candidates + pre-rank so the queue
#                     is warm the moment the market opens (no order placed;
#                     market is shut).
#      ENTER_AT_OPEN  ~09:20 just after open: run one full entry cycle so the
#                     pre-picked names get entered at the early/optimum price.
#      EOD_SQUAREOFF  ~15:00 before close: close all open positions for the mode
#                     so nothing is carried overnight (intraday square-off).
#      EOD_SIGNAL_SCAN ~15:05, right after square-off: a SEPARATE, later
#                     re-scan of the source feeds (catches results/board/
#                     bulk-block catalysts and volume-shock momentum that
#                     only showed up late in the day) — does NOT place any
#                     order today (never worth entering minutes before
#                     close), it queues the strongest names as an
#                     "overnight priority" list for tomorrow's PREPICK/
#                     ENTER_AT_OPEN so they're bought first thing at the
#                     next open instead of waiting to be rediscovered.
# 2026-09-01: the three *_ENABLED env kill-switches (PREPICK_ENABLED,
# ENTER_AT_OPEN_ENABLED, EOD_SQUAREOFF_ENABLED) were removed at the admin's
# request — the per-mode dashboard toggle (TradeGateState.prepick_enabled
# etc.) is now the SOLE on/off authority for these features. Only the
# time-of-day vars remain here.
PREPICK_TIME_IST = os.getenv("PREPICK_TIME_IST", "09:00")
ENTER_AT_OPEN_TIME_IST = os.getenv("ENTER_AT_OPEN_TIME_IST", "09:15")   # group 390: was 09:20

# ── Opening entry guard (2026-10-07, group 220) ───────────────────────────────
# Review item 6. In the September trade file the five entries opened between 09:19 and 09:24 IST (3 trading days) all
# lost (-Rs 274 together) while the other 17 made +Rs 301, nearly all of it one trade. Tiny and old, so a hypothesis, but
# the first minutes after the 09:15 open are conventionally the most volatile (auction-driven prices, wide spreads) and
# nothing in this service stopped an automatic entry then: two of those five fired at 09:19, BEFORE ENTER_AT_OPEN's
# 09:20, so the regular auto-pilot cycle enters at the open too. entry_engine/opening_guard.py makes evaluate_mode()
# leave candidates queued (not consumed, not rejected) until OPENING_ENTRY_NOT_BEFORE_IST while the market is open; they
# are evaluated normally, with live ticks, once the guard lifts. The ENTER_AT_OPEN schedule moves to the guard time when
# the guard is later than ENTER_AT_OPEN_TIME_IST (otherwise its once-a-day run would fire into the guard and be wasted).
#   OPENING_ENTRY_GUARD_ENABLED   false turns the guard off
#   OPENING_ENTRY_NOT_BEFORE_IST  'HH:MM' IST, default 09:15 since group 268 (was 09:30; blank/bad value falls back to 09:15)
#   OPENING_ENTRY_GUARD_MODES     comma list of modes it applies to, default REAL,DEMO (set REAL to keep DEMO as a control)
OPENING_ENTRY_GUARD_ENABLED = ((os.getenv("OPENING_ENTRY_GUARD_ENABLED") or "").strip() or "true").lower() == "true"
OPENING_ENTRY_NOT_BEFORE_IST = (os.getenv("OPENING_ENTRY_NOT_BEFORE_IST") or "").strip() or "09:15"
OPENING_ENTRY_GUARD_MODES = tuple(
    m.strip().upper()
    for m in ((os.getenv("OPENING_ENTRY_GUARD_MODES") or "").strip() or "REAL,DEMO").split(",")
    if m.strip()
)

# ── Opening-quality gate (group 268, 2026-10-09) ─────────────────────────────
# The entry window now opens at 09:15 (OPENING_ENTRY_NOT_BEFORE_IST above). The scalp service's 14-day breakdown showed
# entries before 10:30 won 1 of 10, so from the open until OPENING_GATE_SETTLE_IST every automatic entry must pass
# entry_engine/opening_gate.py: at least OPENING_GATE_MIN_MINUTES_AFTER_OPEN minutes after the open, price vs the previous
# close inside [OPENING_GATE_MIN_CHANGE_PCT, OPENING_GATE_MAX_CHANGE_PCT], and not in the top of the exchange day range
# (OPENING_GATE_MAX_RANGE_POS). The tick carries no day-open price, so "change vs previous close" is the gap proxy here.
# Candidates that fail stay QUEUED (not consumed, not rejected) and are re-checked next cycle; after the settle time the
# normal rules apply unchanged. Missing previous close / day range before the settle time FAILS CLOSED (stays queued).
# Applies to the modes in OPENING_ENTRY_GUARD_MODES. OPENING_GATE_ENABLED=false turns it off.
def _og_float(name, default):
    try:
        return float(((os.getenv(name) or "").strip() or str(default)))
    except (TypeError, ValueError):
        return default


OPENING_GATE_ENABLED = ((os.getenv("OPENING_GATE_ENABLED") or "").strip() or "true").lower() == "true"
OPENING_GATE_SETTLE_IST = (os.getenv("OPENING_GATE_SETTLE_IST") or "").strip() or "10:00"
OPENING_GATE_MIN_MINUTES_AFTER_OPEN = _og_float("OPENING_GATE_MIN_MINUTES_AFTER_OPEN", 15.0)   # E285 round 154 (plan item 8): 15 = first Real Trade entry at 09:30 (09:xx entries lost 280 net on 9 trades). 0 = entries from 09:15:00 (group 399 default), 45 = nothing before 10:00. Candidates stay queued and are re-checked.
OPENING_GATE_RANGE_AFTER_MIN = _og_float("OPENING_GATE_RANGE_AFTER_MIN", 15.0)   # group 390: the day-range-position check applies only once the range has built up
OPENING_GATE_MIN_CHANGE_PCT = _og_float("OPENING_GATE_MIN_CHANGE_PCT", -0.5)   # price vs previous close, lower bound
OPENING_GATE_MAX_CHANGE_PCT = _og_float("OPENING_GATE_MAX_CHANGE_PCT", 3.0)    # upper bound; chasing a bigger move at the open is skipped
OPENING_GATE_MAX_RANGE_POS = _og_float("OPENING_GATE_MAX_RANGE_POS", 0.88)     # 0 disables
# (group 269 shadow mode for this gate was removed in group370: the opening gate is always live; OPENING_GATE_ENABLED=false is the only off switch.)
# group 270: previous-day candle checks (entry_engine/prev_day.py: background fetch of market-data /history, never on the
# entry path; a cache miss holds the candidate back for that cycle). Previous day must have closed in the upper half of its
# range; the stop must be at least FRAC x the daily ATR % (0 disables either check).
OPENING_GATE_PREVDAY_TIMEOUT_S = _og_float("OPENING_GATE_PREVDAY_TIMEOUT_S", 8.0)
OPENING_GATE_MIN_PREVDAY_CLOSE_POS = _og_float("OPENING_GATE_MIN_PREVDAY_CLOSE_POS", 0.5)
OPENING_GATE_MIN_STOP_ATR_FRAC = _og_float("OPENING_GATE_MIN_STOP_ATR_FRAC", 0.3)
# E273 round 17: the day-high position and the weak previous-day close become SIZE PENALTIES (true) instead of refusals; they refuse only past the hard ceilings below.
# false = the old behaviour (both refuse at OPENING_GATE_MAX_RANGE_POS / OPENING_GATE_MIN_PREVDAY_CLOSE_POS).
# E273 round 19: the setup walk for Real Trade (entry_engine/setup_engine.py, setup_live.py). S1_CATALYST_UP only: a fresh typed positive event, the price holds above the
# pre-open price, a closed bar above the opening-range high, plus two confirmations. A match is stamped S1 and sized by the engine (0.25 in the 09:20 slot, 0.5 later).
# No match keeps the legacy shortlist stamp and full size (no NO_SETUP refusal until S2 / S3 can fire here).
SETUP_ENGINE_ENABLED = ((os.getenv("SETUP_ENGINE_ENABLED") or "").strip() or "true").lower() == "true"
# E273 round 20: event-aware gap-up rule (entry_engine/gap_event.py). A gap up past its limit with a fresh typed positive event of at least GAP_EVENT_MIN_STRENGTH is waived if S1 matches.
GAP_EVENT_RULE_ENABLED = ((os.getenv("GAP_EVENT_RULE_ENABLED") or "").strip() or "true").lower() == "true"
GAP_EVENT_MIN_STRENGTH = max(0.0, min(1.0, _og_float("GAP_EVENT_MIN_STRENGTH", 0.3)))
SETUP_S1_ENABLED = ((os.getenv("SETUP_S1_ENABLED") or "").strip() or "true").lower() == "true"
# E276 round 68: S2 (relative-strength breakout) and S3-long (exhaustion reversal) in Real Trade, fed by entry_engine/setup_inputs.py. A missing fact is never true, so a source
# that is down only stops that setup. S3 needs a liquid name: normal daily turnover of at least SETUP_S3_LIQUID_MIN_TURNOVER_CR crore Rs (starting value, tune it from the stamps).
SETUP_S2_ENABLED = ((os.getenv("SETUP_S2_ENABLED") or "").strip() or "true").lower() == "true"
SETUP_S3_ENABLED = ((os.getenv("SETUP_S3_ENABLED") or "").strip() or "true").lower() == "true"
SETUP_S3_LIQUID_MIN_TURNOVER_CR = max(0.0, _og_float("SETUP_S3_LIQUID_MIN_TURNOVER_CR", 100.0))
# E276 round 70: "no setup, no trade" for Real Trade longs. off | live; read at call time by setup_live.no_setup_refusal (anything but "live" = off). Ships OFF; the rule for turning it on
# (10 sessions, 30 stamped entries, matched entries at least as good as unmatched) is in the plan. Only applies from the S3 start (09:45), when S1, S2 and S3 can all fire.
NO_SETUP_MODE = ((os.getenv("NO_SETUP_MODE") or "").strip() or "off").lower()
# round 591: 16 Nov Real Trade had 7 `Failed entry exit` trades (-Rs 126), all `BUY NOW (no setup)` shortlist entries. Between 09:20 and OPENING_NO_SETUP_UNTIL_IST (now 15:30, was 09:45 when S3 starts and
# all three setups can fire) a long that matched no setup is WAITed (gate tag no_setup_window); it is looked at again next cycle, and from 09:45 it is as before (NO_SETUP_MODE decides).
# Never for a pullback re-arm entry; an engine error or a missing walk lets the entry go on. false = old behaviour. The 09:45 end is a starting value: check the entry times of the 16 Nov failures.
OPENING_NO_SETUP_REFUSE = ((os.getenv("OPENING_NO_SETUP_REFUSE") or "").strip() or "true").lower() == "true"
# round 711 (E733): default back to 09:45 (30 Nov: no_setup_window was the largest single blocker, 77 names). 09:20-09:45 is where the 16 Nov failed entries were (all 09:31-09:35); from 09:45 a plain
# shortlist long is judged by the other hard gates and the round 709 OR group instead of waiting for a setup. Set 15:30 in .env to restore the all-day rule.
OPENING_NO_SETUP_UNTIL_IST = (os.getenv("OPENING_NO_SETUP_UNTIL_IST") or "").strip() or "09:45"
# widened the same day (owner decision): wait until OPENING_NO_SETUP_SINCE_IST (09:20, no entry at all before it), then only a setup that matched (S1 / S2 / S3) may enter, until
# OPENING_NO_SETUP_UNTIL_IST (15:30). A plain shortlist entry is a WAIT (gate tag no_setup_window) and is looked at again next cycle, so a name that matches later is not lost.
OPENING_NO_SETUP_SINCE_IST = (os.getenv("OPENING_NO_SETUP_SINCE_IST") or "").strip() or "09:20"
# round 599: SHADOW only. Records what two looser "OR" entry rules would have done (A: matched setup at a soft_stack refusal; B: fresh typed positive event + above VWAP + sector top third
# at a no_setup_window refusal). log (default) = one OR_SHADOW log line + flow_json["or_shadow"], never changes an entry; off = nothing. No live mode exists until the evidence says so.
OR_SHADOW_MODE = ((os.getenv("OR_SHADOW_MODE") or "").strip() or "log").lower()
OR_SHADOW_MIN_EVENT_STRENGTH = _og_float("OR_SHADOW_MIN_EVENT_STRENGTH", 0.5)      # rule B: the typed positive event's strength must be at least this (0..1)
# round 612: LIVE "OR" rescue (entry_engine/or_live.py). live (default) = rule A (matched setup at a soft_stack refusal) and rule B (VWAP + 2 of event / sector top third / order flow at a
# no_setup_window refusal) let the entry on to the hard gates; off = the old refusals. Only from OR_LIVE_SINCE_IST, at most OR_LIVE_MAX_PER_DAY per IST day (0 = none).
OR_LIVE_MODE = ((os.getenv("OR_LIVE_MODE") or "").strip() or "live").lower()
OR_LIVE_SINCE_IST = (os.getenv("OR_LIVE_SINCE_IST") or "").strip() or "09:45"
OR_LIVE_MAX_PER_DAY = int(_og_float("OR_LIVE_MAX_PER_DAY", 4))
OR_LIVE_MIN_CONFIRMS = int(_og_float("OR_LIVE_MIN_CONFIRMS", 2))                   # rule B: of event / sector_top / order_flow (VWAP is always required)
OR_LIVE_MIN_IMBALANCE = _og_float("OR_LIVE_MIN_IMBALANCE", 0.1)                    # rule B: order-flow imbalance (5 levels) at or above this counts as positive
OPENING_GATE_PENALTY_ENABLED = ((os.getenv("OPENING_GATE_PENALTY_ENABLED") or "").strip() or "true").lower() == "true"
OPENING_GATE_HARD_RANGE_POS = _og_float("OPENING_GATE_HARD_RANGE_POS", 0.98)               # at or above this day-range position the candidate is still refused (buying the very high)
OPENING_GATE_HARD_PREVDAY_CLOSE_POS = _og_float("OPENING_GATE_HARD_PREVDAY_CLOSE_POS", 0.10)   # a previous-day close in the bottom 10 % of its range is still refused
OPENING_GATE_PENALTY_FLOOR = _og_float("OPENING_GATE_PENALTY_FLOOR", 0.25)                 # the combined size multiplier never goes below this
# E273 round 27: with the penalty switch on, a price BELOW the previous close (OPENING_GATE_MIN_CHANGE_PCT, -0.5 %) down to this ceiling is a SIZE PENALTY (x0.85 falling to x0.40) instead of
# a refusal; below the ceiling it is still refused (BELOW_PREV_CLOSE). The VM scorecard (31 Oct) found the BELOW_OPEN gate blocked winners (target first 41 % vs stop first 37 %, net +0.36).
OPENING_GATE_HARD_CHANGE_PCT = min(-0.01, _og_float("OPENING_GATE_HARD_CHANGE_PCT", -2.0))

# ── Opening protection (group 394, 2026-10-16) ───────────────────────────────
# Real-trade counterpart of position-stocks group 392 (entry_engine/opening_protect.py). From 09:15 until OPENING_PROTECT_UNTIL_IST an automatic
# entry is cut to OPENING_SIZE_MULT of the risk-sized quantity (nearest share, a 1-share quantity is left alone), and once OPENING_PAUSE_STOPOUTS
# losing stop-outs (stop_hit / broker_stop / emergency_gap_down) have closed since the bell, evaluate_mode() leaves the candidates queued until the
# window ends (0 = no pause). Manual orders are never touched. 0.5 and 2 are judgement values, not backtested (scripts/opening_replay.py can check
# them against your own ledger). OPENING_PROTECT_MODES: comma list, default REAL,DEMO (set REAL to keep DEMO as an unprotected control).
# OPENING_PROTECT_ENABLED=false turns both off.
def _op_int(name, default):
    try:
        return int(((os.getenv(name) or "").strip() or str(default)))
    except (TypeError, ValueError):
        return default


OPENING_PROTECT_ENABLED = ((os.getenv("OPENING_PROTECT_ENABLED") or "").strip() or "true").lower() == "true"
OPENING_PROTECT_UNTIL_IST = (os.getenv("OPENING_PROTECT_UNTIL_IST") or "").strip() or "09:45"
OPENING_SIZE_MULT = _og_float("OPENING_SIZE_MULT", 0.5)
OPENING_PAUSE_STOPOUTS = _op_int("OPENING_PAUSE_STOPOUTS", 2)
OPENING_PROTECT_MODES = tuple(
    m.strip().upper()
    for m in ((os.getenv("OPENING_PROTECT_MODES") or "").strip() or "REAL,DEMO").split(",")
    if m.strip()
)
OPENING_GATE_PREVDAY_MAX_AGE_DAYS = int(_og_float("OPENING_GATE_PREVDAY_MAX_AGE_DAYS", 6.0))   # group 273: a last daily candle older than this is treated as no data (stale history); 6 covers a long weekend + holiday
# group 329 (2026-10-12): two pre-buy checks a market professional makes before any entry. Both FAIL OPEN (missing data never blocks).
#  * circuit band: no BUY within CIRCUIT_UPPER_BUFFER_PCT of the exchange upper circuit (a locked stock cannot be filled and
#    has no room left) or within CIRCUIT_LOWER_BUFFER_PCT of the lower circuit (a falling stock that may lock and cannot be
#    sold). Buffers are % of price; 0 disables that side. Needs upper_circuit / lower_circuit on the /quote row.
#  * results day: no BUY on a stock whose results / earnings are dated today (EARNINGS_DAY_BLOCK); a stock that would be CARRIED
#    overnight is also not carried when results fall on the next trading day (EARNINGS_CARRY_BLOCK). Date comes from
#    analysis-intelligence-service GET /events/{symbol}/categorized -> upcoming[type=earnings_date].
CIRCUIT_GATE_ENABLED = ((os.getenv("CIRCUIT_GATE_ENABLED") or "").strip() or "true").lower() == "true"
# E264: no REAL BUY decision for a symbol Dhan will not give an NSE_EQ security id for (listed only in series BE / not in the list).
# Off = the old behaviour: the order is created, then refused by Dhan. See execution/dhan_client.untradable_reason.
ENTRY_TRADABLE_GATE_ENABLED = ((os.getenv("ENTRY_TRADABLE_GATE_ENABLED") or "").strip() or "true").lower() == "true"
CIRCUIT_UPPER_BUFFER_PCT = _og_float("CIRCUIT_UPPER_BUFFER_PCT", 1.0)
CIRCUIT_LOWER_BUFFER_PCT = _og_float("CIRCUIT_LOWER_BUFFER_PCT", 2.0)
EARNINGS_DAY_BLOCK = ((os.getenv("EARNINGS_DAY_BLOCK") or "").strip() or "true").lower() == "true"
EARNINGS_CARRY_BLOCK = ((os.getenv("EARNINGS_CARRY_BLOCK") or "").strip() or "true").lower() == "true"
EARNINGS_FETCH_TIMEOUT_S = _og_float("EARNINGS_FETCH_TIMEOUT_S", 6.0)
# E285 round 101: results-day split for the ENTRY check (the same rule Position Stocks has had since E272). A stock whose results are dated today is blocked only while the
# timing is unknown or too fresh: results published before EARNINGS_KNOWN_BEFORE_IST (09:00) are a KNOWN event (the open already prices them) and no longer block; results
# published later in the session block until EARNINGS_REACTION_WAIT_MIN minutes after publication (the first reaction bar); no publication time found = blocked, as before.
# The overnight-carry check is not split. false = every results day blocked (the old rule).
EARNINGS_SPLIT_ENABLED = ((os.getenv("EARNINGS_SPLIT_ENABLED") or "").strip() or "true").lower() == "true"
EARNINGS_KNOWN_BEFORE_IST = ((os.getenv("EARNINGS_KNOWN_BEFORE_IST") or "").strip() or "09:00")
EARNINGS_REACTION_WAIT_MIN = max(0.0, min(60.0, _og_float("EARNINGS_REACTION_WAIT_MIN", 5.0)))
# group 329: re-check the bid-ask spread / best-5 book on the FRESH tick at the moment of the BUY (the watchlist path only checked it when
# the row was queued, which can be minutes earlier). Same limits as the queue-time check: WATCHLIST_MAX_SPREAD_PCT (0.5), WATCHLIST_MIN_BOOK_VALUE.
ENTRY_DEPTH_RECHECK = ((os.getenv("ENTRY_DEPTH_RECHECK") or "").strip() or "true").lower() == "true"
# group 329: carrying over a closed market (weekend / holiday) is exposed to more than one overnight gap, so the carry bar
# (OVERNIGHT_HOLD_MIN_GAIN_PCT) is raised by this many % for EACH extra closed day before the next session (Fri->Mon = 2 extra days).
# 0 turns it off. A normal overnight (next session is tomorrow) is unchanged.
OVERNIGHT_HOLD_EXTRA_GAIN_PER_CLOSED_DAY_PCT = _og_float("OVERNIGHT_HOLD_EXTRA_GAIN_PER_CLOSED_DAY_PCT", 0.5)

# group 351 (2026-10-13): DAILY MARKET-STRUCTURE GATE (entry_engine/structure_gate.py). Reads the technical service's market_structure
# summary (ms_*) for the candidate and answers "good stock, bad entry?" - chasing above the nearest demand/imbalance zone, a stretched
# price, no room to the next resistance, structure R:R too low, broken/bearish structure. Every threshold below is a HYPOTHESIS until
# the backtest/observation data (scripts/structure_backtest.py) calibrates it. ALWAYS LIVE (group370: shadow mode removed) - the gate can
# only ever WAIT (it never creates an entry), a missing / stale structure is "no opinion", and every verdict is stored on the decision, so a
# wrong threshold costs a skipped trade, never a bad one (which is why the backtest still has to be run: skips are silent).
#   STRUCTURE_GATE_MODE       REAL mode:  enforce (default since E73: WAIT with gate_tag=structure) | log (evaluate + record, never blocks) | off (kill switch). Any other non-empty value (incl. a stale "shadow") = enforce.
#   STRUCTURE_GATE_DEMO_MODE  DEMO mode:  same values; defaults to STRUCTURE_GATE_MODE
# Missing / stale / insufficient structure data is NEVER bullish and NEVER a reason to block (no opinion), unless STRUCTURE_REQUIRE_DATA=true (the default since group377).
# A9 (2026-10-22): "log" added and was the shipped default until E73 (2026-10-23), which ships `enforce` again (everything live). log = the gate is evaluated and the verdict stored on the decision
# (structure_json + observation rows keep accumulating evidence) but it never makes an entry WAIT. Raise to "enforce" once the
# gate has proven benefit out-of-sample (gate_check G2); autocalib still moves it to enforce on a G2 PASS.
def _sg_mode(name, default):
    v = (os.getenv(name) or "").strip().lower()
    if v in ("off", "enforce"):
        return v
    if not v:
        return default if default in ("off", "enforce") else "enforce"
    return "enforce"   # E285 round 88: no log value; a stale "shadow" or "log" in an old .env is enforce (live)
STRUCTURE_GATE_MODE = _sg_mode("STRUCTURE_GATE_MODE", "enforce")
STRUCTURE_GATE_DEMO_MODE = _sg_mode("STRUCTURE_GATE_DEMO_MODE", STRUCTURE_GATE_MODE)
# B15 (2026-10-22): enforce needs evidence. While fewer than this many structure_observations rows with a measured outcome (ret_5d) exist for
# the mode, an "enforce" setting runs as "log" (evaluate + record, never blocks) until the evidence is there. 0 disables the guard.
STRUCTURE_ENFORCE_MIN_OOS = int(_og_float("STRUCTURE_ENFORCE_MIN_OOS", 15.0))
# group377: default TRUE (was false): no usable daily structure = WAIT (structure_nodata), never a silent pass. STRUCTURE_REQUIRE_DATA=false restores "no opinion".
STRUCTURE_REQUIRE_DATA = ((os.getenv("STRUCTURE_REQUIRE_DATA") or "").strip() or "true").lower() == "true"
STRUCTURE_MAX_CHASE_ATR = _og_float("STRUCTURE_MAX_CHASE_ATR", 1.5)       # live price above the nearest zone top, in ATR (0 disables)
STRUCTURE_MAX_STRETCH_ATR = _og_float("STRUCTURE_MAX_STRETCH_ATR", 3.0)   # live price above EMA20, in ATR (0 disables)
STRUCTURE_MIN_ROOM_ATR = _og_float("STRUCTURE_MIN_ROOM_ATR", 0.5)         # live price to the next resistance, in ATR (0 disables)
STRUCTURE_MIN_RR = _og_float("STRUCTURE_MIN_RR", 0.0)                      # structure R:R floor at the live entry (0 disables). group424: OFF by default - the replay edge of this rule flipped sign between seeds (+0.39 / -0.19), so it is not proven to help; 1.2 restores the old floor
STRUCTURE_REJECT_STOP_WIDE = ((os.getenv("STRUCTURE_REJECT_STOP_WIDE") or "").strip() or "true").lower() == "true"
STRUCTURE_BEARISH_BLOCK = ((os.getenv("STRUCTURE_BEARISH_BLOCK") or "").strip() or "true").lower() == "true"   # bearish daily trend / fresh bearish BOS
# D-vol (2026-10-23): a breakout (a bullish daily break of structure, not failed, within STRUCTURE_BREAKOUT_BARS bars) should come on volume. The engine records
# the breakout bar's volume / its 20-bar mean as ms_bos_vol_ratio; below STRUCTURE_BREAKOUT_MIN_VOL_RATIO it is a "breakout without volume".
#   STRUCTURE_BREAKOUT_VOLUME_MODE  enforce (default since E73: counts as a gate reason, so the entry WAITs) | log (record it as an observation on the decision, never blocks) | off.
# 0 for the ratio switches the test off. A summary without ms_bos_vol_ratio (older engine copy / no volume) is no opinion on this test, never a block.
STRUCTURE_BREAKOUT_VOLUME_MODE = (lambda v: v if v in ("off", "enforce") else "enforce")((os.getenv("STRUCTURE_BREAKOUT_VOLUME_MODE") or "enforce").strip().lower())      # E285 round 88: no log value
STRUCTURE_BREAKOUT_MIN_VOL_RATIO = _og_float("STRUCTURE_BREAKOUT_MIN_VOL_RATIO", 1.2)    # same 1.2 x average as the candle `volume_confirmed` flag
STRUCTURE_BREAKOUT_BARS = int(_og_float("STRUCTURE_BREAKOUT_BARS", 5.0))
# E286 round 216: a live price already ABOVE the cached resistance (raw room < 0: a breakout or a gap through it) is not "no room" (4 Nov: 11 of 25 WAITs were refused as
# "0.0 ATR of room"). With STRUCTURE_ROOM_BEYOND_MULT between 0 and 1 the entry goes on at that size multiplier (0.6 = 60 % size) instead of a refusal. The chase / stretch ceilings, the thin-volume breakout
# refusal, a bearish structure and SOFT_GATES_MODE=veto still refuse; a price still UNDER the resistance by less than a quarter of the room floor is refused as before. 0 = the old refusal.
STRUCTURE_ROOM_BEYOND_MULT = min(1.0, max(0.0, _og_float("STRUCTURE_ROOM_BEYOND_MULT", 0.6)))
STRUCTURE_BEARISH_BOS_BARS = int(_og_float("STRUCTURE_BEARISH_BOS_BARS", 5.0))                                 # a bearish BOS this recent (and not failed) counts
STRUCTURE_MAX_AGE_DAYS = _og_float("STRUCTURE_MAX_AGE_DAYS", 5.0)         # last structure bar older than this = stale = no opinion (group415: was 7)
STRUCTURE_MAX_PRICE_DEV_PCT = _og_float("STRUCTURE_MAX_PRICE_DEV_PCT", 15.0)  # live entry vs structure close further apart = split/bad data = no opinion
# STRUCTURE_STOP_MODE: off (default since group415: the ATR stop is used and no structural levels are computed) |
# on (use the structural stop when it is sane - below entry and within [MIN, MAX] x the ATR-stop risk). "enforce" is an alias of "on";
# any other value (incl. a stale "shadow") = off. Gate G3 of the execution plan (stability) is not started, so it is opt-in.
_ssm = (os.getenv("STRUCTURE_STOP_MODE") or "").strip().lower()
STRUCTURE_STOP_MODE = "on" if _ssm in ("on", "enforce") else "off"
STRUCTURE_STOP_MAX_RISK_MULT = _og_float("STRUCTURE_STOP_MAX_RISK_MULT", 1.6)   # structural risk may be at most this x the ATR-stop risk
STRUCTURE_STOP_MIN_RISK_MULT = _og_float("STRUCTURE_STOP_MIN_RISK_MULT", 0.5)   # ... and at least this x (a hair-thin stop is noise)
# Where the live summary comes from when the candidate payload has none: api-gateway GET /stock/{symbol}/structure (cached, fail-open).
STRUCTURE_FETCH_ENABLED = ((os.getenv("STRUCTURE_FETCH_ENABLED") or "").strip() or "true").lower() == "true"
STRUCTURE_FETCH_TIMEOUT_S = _og_float("STRUCTURE_FETCH_TIMEOUT_S", 3.0)
STRUCTURE_CACHE_TTL_S = _og_float("STRUCTURE_CACHE_TTL_S", 600.0)
STRUCTURE_FAIL_TTL_S = _og_float("STRUCTURE_FAIL_TTL_S", 60.0)
# group356/365 (WS-6 + structure exit): every one of these is LIVE by default.
#   STRUCTURE_OBS_*   what the gate saw per symbol/day and what the stock did next (structure_observations table, background evaluator)
#   STRUCTURE_EDGE_MIN_N  finished rows per side before the edge / calibration report draws a conclusion
#   STRUCTURE_EXIT_*  daily structure while a position is OPEN (exit_engine/structure_exit.py): off | log | tighten | exit (default log since group 415)
STRUCTURE_OBS_ENABLED = ((os.getenv("STRUCTURE_OBS_ENABLED") or "").strip() or "true").lower() in ("1", "true", "yes", "on")
# E-structure-obs (29 Oct 2026): true = the observation row is written by the write-behind worker, never inside the entry cycle's transaction.
STRUCTURE_OBS_WRITE_BEHIND = ((os.getenv("STRUCTURE_OBS_WRITE_BEHIND") or "").strip() or "true").lower() in ("1", "true", "yes", "on")
# E285 round 131 (2 Nov 2026): true = the per-cycle summary audit rows (ENTRY_CYCLE, ORDERS_EXPIRED, EXIT_ORDERS_EXPIRED) and the adaptive-metric history rows are written by the
# write-behind worker, never by a commit inside the entry / exit tick. false = the old in-cycle write.
CYCLE_AUDIT_WRITE_BEHIND = ((os.getenv("CYCLE_AUDIT_WRITE_BEHIND") or "").strip() or "true").lower() in ("1", "true", "yes", "on")
# E285 round 132 (2 Nov 2026): the stack of long-entry size penalties (VIX, calendar, regime rules, opening gate, soft gates, overseas lead, setup, opening window) may not take the
# size under this fraction of the base risk (entry_engine/size_floor.py). 0 = off (the old unlimited stacking).
SIZE_STACK_FLOOR = max(0.0, min(1.0, _og_float("SIZE_STACK_FLOOR", 0.35)))
# E285 round 152 (plan item 7): when this many soft size penalties (structure, VWAP, drift, spike, gain room, liquidity ...) are stacked on one entry AND the stack
# would take the size under SIZE_STACK_FLOOR, the entry is a WAIT instead of a lift to the floor (about 20 entries hit the floor in 30 minutes on 2 Nov). 0 = off (always lift).
SIZE_STACK_SKIP_MIN_PENALTIES = max(0, int(_og_float("SIZE_STACK_SKIP_MIN_PENALTIES", 3)))
# Round 709 (E731): OR group over the three market-read gates (order_flow, structure, time_machine). Before: ONE refusal blocked the entry (AND of all three).
# Now (ENTRY_GATE_OR_MODE=live): the entry is blocked only when fewer than ENTRY_GATE_OR_MIN_PASS of the gates in ENTRY_GATE_OR_GROUP pass; a gate that is off or has
# no opinion counts as a pass. A refusal that was out-voted shrinks the size (x ENTRY_GATE_OR_PEN_PER_REFUSAL per refused gate, as one soft size penalty "or_gate").
# Hard gates (cash, risk cap, cost model, stop, VIX, calendar, setup window) are untouched. off = the old AND behaviour. See entry_engine/gate_or.py.
ENTRY_GATE_OR_MODE = ((os.getenv("ENTRY_GATE_OR_MODE") or "").strip() or "live").lower()
# Round 714 (E736): a Real-Trade-only switch. RT_ENTRY_GATE_OR_MODE=live|off decides the OR group for Real Trade alone; empty / unset / junk = follow ENTRY_GATE_OR_MODE (so nothing changes
# until you set it). Position Stocks keeps reading ENTRY_GATE_OR_MODE only, so "off" here stops the OR group in Real Trade while Position Stocks keeps it.
_rtm = (os.getenv("RT_ENTRY_GATE_OR_MODE") or "").strip().lower()
RT_ENTRY_GATE_OR_MODE = _rtm if _rtm in ("live", "off") else ""
ENTRY_GATE_OR_GROUP = (os.getenv("ENTRY_GATE_OR_GROUP") or "").strip() or "order_flow,structure,time_machine"
ENTRY_GATE_OR_MIN_PASS = max(1, int(_og_float("ENTRY_GATE_OR_MIN_PASS", 1)))
ENTRY_GATE_OR_PEN_PER_REFUSAL = max(0.3, min(1.0, _og_float("ENTRY_GATE_OR_PEN_PER_REFUSAL", 0.80)))
STRUCTURE_OBS_EVAL_INTERVAL_S =max(60.0, _og_float("STRUCTURE_OBS_EVAL_INTERVAL_S", 3600.0))
STRUCTURE_OBS_BATCH = max(1, int(_og_float("STRUCTURE_OBS_BATCH", 25)))
STRUCTURE_OBS_HISTORY_TIMEOUT_S = max(1.0, _og_float("STRUCTURE_OBS_HISTORY_TIMEOUT_S", 8.0))
STRUCTURE_OBS_GIVE_UP_DAYS = max(5.0, _og_float("STRUCTURE_OBS_GIVE_UP_DAYS", 45.0))
STRUCTURE_OBS_BENCH_SYMBOL = (os.getenv("STRUCTURE_OBS_BENCH_SYMBOL") or "NIFTY").strip()   # group402: market benchmark for the edge report (market-data /history name); empty = no benchmark
STRUCTURE_EDGE_MIN_N = max(1, int(_og_float("STRUCTURE_EDGE_MIN_N", 100)))
_sxm = (os.getenv("STRUCTURE_EXIT_MODE") or "").strip().lower()
STRUCTURE_EXIT_MODE = _sxm if _sxm in ("off", "tighten", "exit") else "tighten"   # E273 round 16: off | tighten | exit; an old "log" (record only) now reads as tighten. E273: default tighten (was log from group 415). A bearish daily-structure break on a trade in profit raises its stop (ratchet only, never sells); `exit` waits for a positive lower bound on structure-exit trades
STRUCTURE_EXIT_TIGHT_ATR = max(0.0, _og_float("STRUCTURE_EXIT_TIGHT_ATR", 0.75))
STRUCTURE_EXIT_CHOCH_BARS = max(1, int(_og_float("STRUCTURE_EXIT_CHOCH_BARS", 3)))
STRUCTURE_EXIT_BOS_BARS = max(1, int(_og_float("STRUCTURE_EXIT_BOS_BARS", 3)))
STRUCTURE_TRAIL_ENABLED = ((os.getenv("STRUCTURE_TRAIL_ENABLED") or "").strip() or "true").lower() in ("1", "true", "yes", "on")
STRUCTURE_TRAIL_MIN_ATR = max(0.0, _og_float("STRUCTURE_TRAIL_MIN_ATR", 1.0))

# group 425: KRONOS FORECAST GATE (entry_engine/kronos_gate.py, Gate 4f). Asks the kronos-forecast-service worker for N sampled 5-day price paths
# for the candidate and compares the forecast edge with the round-trip cost. UNPROVEN: every threshold is a hypothesis until
# scripts/kronos_backtest.py shows that vetoed candidates do worse than passed ones, net of charges. So it ships OFF.
#   KRONOS_GATE_MODE       REAL mode:  off (default) | log (call the worker, store/count the verdict, NEVER block or change a target) | enforce (WAIT with gate_tag=kronos,
#                          and Gate 5.6 uses min(fixed target, forecast EV) as its edge). Any other value = off (a typo must not switch a gate on).
#   KRONOS_GATE_DEMO_MODE  DEMO mode:  same values; defaults to KRONOS_GATE_MODE
# The worker being down / slow / unsure is "no opinion": it never blocks, whatever the mode.
def _kg_mode(name, default):
    v = (os.getenv(name) or "").strip().lower()
    if not v:
        v = default
    return v if v in ("off", "log", "enforce") else "off"
KRONOS_GATE_MODE = _kg_mode("KRONOS_GATE_MODE", "off")
KRONOS_GATE_DEMO_MODE = _kg_mode("KRONOS_GATE_DEMO_MODE", KRONOS_GATE_MODE)
KRONOS_URL = (os.getenv("KRONOS_URL") or "").strip().rstrip("/") or "http://kronos-forecast-service:8010"
KRONOS_TIMEOUT_S = max(0.5, _og_float("KRONOS_TIMEOUT_S", 8.0))             # one forecast takes a few seconds on 1 CPU; slower than this = no opinion
KRONOS_CACHE_TTL_S = max(0.0, _og_float("KRONOS_CACHE_TTL_S", 900.0))       # per symbol; the forecast only changes when a new daily bar arrives
KRONOS_FAIL_TTL_S = max(0.0, _og_float("KRONOS_FAIL_TTL_S", 120.0))         # a failed fetch is not retried for this long (a dead worker is not hammered)

# E115: Time Machine evidence + LIVE stock picking (timemachine/, entry_engine/tm_gate.py, Gate 4h). Same switches as position-stocks.
#   TM_GATE_MODE live (default): an entry whose own stop % / target % at this time of day shows AGAINST (simulation and real history both negative after charges and
#   slippage) becomes a WAIT (gate_tag time_machine); the shortlist ranking gets +/- TM_PICK_NUDGE_PTS. log = compute and record, never block. off = nothing runs.
#   Missing or slow data is no opinion and never blocks. It can only say NO. Rollback: TM_GATE_MODE=log.
def _tm_float(name, default, lo, hi):
    return min(hi, max(lo, _og_float(name, default)))
def _tm_bool(name, default):
    v = (os.getenv(name) or "").strip().lower()
    return default if not v else v in ("1", "true", "yes", "on")
def _tm_str(name, default):
    return ((os.getenv(name) or "").strip() or default)
TIME_MACHINE_ENABLED = _tm_bool("TIME_MACHINE_ENABLED", True)
TIME_MACHINE_SLIPPAGE_PCT = _tm_float("TIME_MACHINE_SLIPPAGE_PCT", 0.05, 0.0, 1.0)
TIME_MACHINE_LOOKBACK = _tm_str("TIME_MACHINE_LOOKBACK", "1mo").lower()
if TIME_MACHINE_LOOKBACK not in ("1mo", "2mo"):
    TIME_MACHINE_LOOKBACK = "1mo"
TIME_MACHINE_DEFAULT_VALUE_RS = max(1000.0, _og_float("TIME_MACHINE_DEFAULT_VALUE_RS", 20000.0))
TIME_MACHINE_FETCH_TIMEOUT_S = max(5.0, _og_float("TIME_MACHINE_FETCH_TIMEOUT_S", 25.0))
TIME_MACHINE_SIMS = int(_tm_float("TIME_MACHINE_SIMS", 10000, 1000, 50000))
TM_GATE_MODE = _tm_str("TM_GATE_MODE", "live").lower()
if TM_GATE_MODE not in ("live", "log", "off"):
    TM_GATE_MODE = "off"                                                     # a typo must not switch a gate on
TM_GATE_BLOCK = _tm_str("TM_GATE_BLOCK", "against").lower()
if TM_GATE_BLOCK not in ("against", "against_or_near"):
    TM_GATE_BLOCK = "against"
TM_GATE_SIMS = int(_tm_float("TM_GATE_SIMS", 3000, 1000, 20000))
TM_GATE_INLINE_BUDGET_S = _tm_float("TM_GATE_INLINE_BUDGET_S", 2.5, 0.0, 15.0)
TM_GATE_WINDOW_BUDGET_S = _tm_float("TM_GATE_WINDOW_BUDGET_S", 8.0, 0.0, 120.0)
TM_GATE_TTL_S = _tm_float("TM_GATE_TTL_S", 300.0, 30.0, 3600.0)
TM_GATE_FAIL_TTL_S = _tm_float("TM_GATE_FAIL_TTL_S", 120.0, 10.0, 1800.0)
TM_PICK_NUDGE_PTS = _tm_float("TM_PICK_NUDGE_PTS", 6.0, 0.0, 30.0)
TM_AUTO_ENABLED = _tm_bool("TM_AUTO_ENABLED", True)
TM_AUTO_PREFETCH_IST = _tm_str("TM_AUTO_PREFETCH_IST", "09:05")
TM_AUTO_FIRST_IST = _tm_str("TM_AUTO_FIRST_IST", "09:16")
TM_AUTO_LAST_IST = _tm_str("TM_AUTO_LAST_IST", "14:30")
TM_AUTO_INTERVAL_MIN = int(_tm_float("TM_AUTO_INTERVAL_MIN", 15, 5, 120))
TM_AUTO_MAX_SYMBOLS = int(_tm_float("TM_AUTO_MAX_SYMBOLS", 12, 1, 40))
TM_AUTO_ACTIVE_MIN = _tm_float("TM_AUTO_ACTIVE_MIN", 60.0, 5.0, 600.0)
KRONOS_HORIZON_BARS = max(1, int(_og_float("KRONOS_HORIZON_BARS", 5)))
KRONOS_PATHS = max(2, int(_og_float("KRONOS_PATHS", 10)))
KRONOS_MIN_EDGE_X_COST = _og_float("KRONOS_MIN_EDGE_X_COST", 1.0)           # reject when forecast EV % is below this x the round-trip cost % (0 disables)
KRONOS_MIN_P_TARGET = _og_float("KRONOS_MIN_P_TARGET", 0.10)                # reject when fewer than this share of paths reach the target before the stop (0 disables)
KRONOS_COST_NOTIONAL = max(1000.0, _og_float("KRONOS_COST_NOTIONAL", 50000.0))  # trade value used to turn the cost model into a % (the gate runs before sizing)

# group 434: TIMESFM PARAMETER RECORD (entry_engine/timesfm_gate.py, Gate 4g). LOG ONLY: it records what the nightly timesfm-forecast-service says about a
# candidate's range / volatility / volume / stop-touch probability and what it WOULD have rejected, and never blocks. There is no enforce mode: the plan
# allows a blocking rule only after the offline probe (scripts/tsfm_probe.py, Gate A) and the replay (Gate B) pass. Unproven; ships OFF.
#   TIMESFM_GATE_MODE       REAL mode:  off (default) | log. Any other value, enforce included, is off (TIMESFM_GATE_REQUESTED shows what was asked for).
#   TIMESFM_GATE_DEMO_MODE  DEMO mode:  same values; defaults to TIMESFM_GATE_MODE
# The hot path reads the service's CACHE only (cached_only=true); a missing / stale / slow answer is "no opinion".
def _tg_mode(name, default):
    v = (os.getenv(name) or "").strip().lower() or default
    return "log" if v == "log" else "off"
TIMESFM_GATE_REQUESTED = (os.getenv("TIMESFM_GATE_MODE") or "").strip().lower() or "off"
TIMESFM_GATE_MODE = _tg_mode("TIMESFM_GATE_MODE", "off")
TIMESFM_GATE_DEMO_MODE = _tg_mode("TIMESFM_GATE_DEMO_MODE", TIMESFM_GATE_MODE)
TIMESFM_URL = (os.getenv("TIMESFM_URL") or "").strip().rstrip("/") or "http://timesfm-forecast-service:8011"
TIMESFM_TIMEOUT_S = max(0.2, _og_float("TIMESFM_TIMEOUT_S", 1.5))           # a cache read: slower than this = no opinion
TIMESFM_CACHE_TTL_S = max(0.0, _og_float("TIMESFM_CACHE_TTL_S", 600.0))
TIMESFM_FAIL_TTL_S = max(0.0, _og_float("TIMESFM_FAIL_TTL_S", 120.0))
TIMESFM_MAX_VOL_RATIO = _og_float("TIMESFM_MAX_VOL_RATIO", 1.6)              # hypothetical reject: forecast volatility >= this x trailing (0 disables)
TIMESFM_MAX_P_STOP = _og_float("TIMESFM_MAX_P_STOP", 0.35)                   # hypothetical reject: P(close <= stop within the horizon) >= this (0 disables)
TIMESFM_MIN_VOLUME_PACE = _og_float("TIMESFM_MIN_VOLUME_PACE", 0.6)          # hypothetical reject: forecast volume < this x trailing average (0 disables)

# ── group427: order-flow record on every entry decision (RECORD ONLY - nothing here blocks, sizes or orders anything) ─────────────────────
#   ORDER_FLOW_RECORD       1 (default) | 0   write trade_decisions.flow_json: spread, best-5 bid/ask quantity and imbalance, book value, price vs
#                           VWAP / open / day range, volume. Free: it reads the tick the entry already holds.
#   ORDER_FLOW_DEPTH20      1 (default) | 0   for an approved (staged) entry also ask market-data /depth/{symbol} once for the 20-level book
#                           (imbalance_20, what buying the planned size would cost). Needs DHAN_DEPTH20_ENABLED=1 on market-data; unknown = left out.
#   ORDER_FLOW_DEPTH20_TIMEOUT_S   longest wait for that one call (default 1.5 s; slower = left out, the entry goes ahead unchanged)
# Read the result with GET /records expectancy (by_imbalance_5 / by_imbalance_20 / by_spread groups) after about two weeks of trades.
def _of_on(name, default="1"):
    return (os.getenv(name) or default).strip().lower() not in ("0", "false", "no", "off")
ORDER_FLOW_RECORD = _of_on("ORDER_FLOW_RECORD")
ORDER_FLOW_DEPTH20 = _of_on("ORDER_FLOW_DEPTH20")
ORDER_FLOW_DEPTH20_TIMEOUT_S = max(0.2, _og_float("ORDER_FLOW_DEPTH20_TIMEOUT_S", 1.5))

# ── E268: order-flow tape gate (market-data GET /flow/{symbol}?side=LONG) ─────
#   FLOW_GATE_MODE         live (default) | log | off   live = a LONG entry is refused (WAIT, gate_tag "order_flow") when the tape is RELIABLE and at
#                          least FLOW_GATE_MIN_AGAINST independent checks of the six-point order-flow checklist are against it (value area, HVN wall,
#                          aggressor / stacked imbalance, absorption / exhaustion / book lean, delta, big prints). log = record the verdict, never
#                          block. An unreliable tape, market-data down or a slow call = no opinion, the entry goes on.
#   FLOW_GATE_MIN_AGAINST  adverse checks needed to refuse (default 2, 1..6)
#   FLOW_GATE_TIMEOUT_S    longest wait for the one call (default 1.0 s)
#   FLOW_RECORD            1 (default) | 0   store the verdict on decision.flow_json["tape"] for every entry that reaches the gate
FLOW_GATE_MODE = (os.getenv("FLOW_GATE_MODE") or "live").strip().lower()
if FLOW_GATE_MODE not in ("live", "log", "off"):
    FLOW_GATE_MODE = "off"                                                   # a typo must not switch a gate on
FLOW_GATE_MIN_AGAINST = int(min(6, max(1, _og_float("FLOW_GATE_MIN_AGAINST", 2))))
FLOW_GATE_TIMEOUT_S = max(0.2, _og_float("FLOW_GATE_TIMEOUT_S", 1.0))

# ── E270: order-flow tape on EXITS (tape_exit.py; same tape as the entry gate) ──────────────────────────────────────────────────────────────
#   FLOW_EXIT_MODE           live (default) | log | off   live = a RELIABLE adverse tape pulls an open trade's stop in and trims its target to the next
#                            HVN wall; log = decide and log only; off = nothing runs. Only ever tightens (stop never loosened, target never raised).
#   FLOW_EXIT_MIN_AGAINST    adverse checks needed (default 3, 1..6); at least one must be delta or imbalance
#   FLOW_EXIT_MIN_PROFIT_PCT stop is tightened when the trade is at least this % in profit (default 0.3) ...
#   FLOW_EXIT_NEAR_STOP_FRAC ... or the price has used this fraction of the way from entry to the stop (default 0.5)
#   FLOW_EXIT_STOP_GAP_PCT   new stop sits this % behind the live price (default 0.25)
#   FLOW_EXIT_MIN_TARGET_PCT a trimmed target must still pay this % from entry (default 0.5)
#   FLOW_EXIT_MIN_INTERVAL_S per-position minimum seconds between tape moves (default 20)
#   FLOW_EXIT_MIN_STOP_ATR   E285 batch 2: a tape tighten never puts the stop closer than this x ATR to the live price (default 0.5; 0 = off, no ATR = no stop move)
#   FLOW_EXIT_CONSEC         E285 batch 2: the tighten must be decided on this many consecutive checks (default 3; 1 = off)
#   FLOW_EXIT_MIN_PROFIT_R   E285 batch 2: tighten the stop only once the trade is at least this many R in profit (default 0.5; 0 = off, old near-stop zone back)
#   FLOW_EXIT_TIMEOUT_S      longest wait for the one market-data call (default 0.6 s; slower = no opinion)
#   FLOW_EXIT_SAME_DAY_ONLY  1 (default) | 0   real-trade only: the tape is today's session, so a position bought on an earlier day is left alone
FLOW_EXIT_MODE = (os.getenv("FLOW_EXIT_MODE") or "live").strip().lower()
if FLOW_EXIT_MODE not in ("live", "log", "off"):
    FLOW_EXIT_MODE = "off"                                                   # a typo must not switch it on
FLOW_EXIT_MIN_AGAINST = int(min(6, max(1, _og_float("FLOW_EXIT_MIN_AGAINST", 3))))
FLOW_EXIT_MIN_PROFIT_PCT = max(0.0, _og_float("FLOW_EXIT_MIN_PROFIT_PCT", 0.3))
FLOW_EXIT_NEAR_STOP_FRAC = min(1.0, max(0.05, _og_float("FLOW_EXIT_NEAR_STOP_FRAC", 0.5)))
FLOW_EXIT_STOP_GAP_PCT = max(0.05, _og_float("FLOW_EXIT_STOP_GAP_PCT", 0.25))
FLOW_EXIT_MIN_TARGET_PCT = max(0.0, _og_float("FLOW_EXIT_MIN_TARGET_PCT", 0.5))
FLOW_EXIT_MIN_INTERVAL_S = max(0.0, _og_float("FLOW_EXIT_MIN_INTERVAL_S", 300.0))
FLOW_EXIT_MIN_STOP_ATR = max(0.0, _og_float("FLOW_EXIT_MIN_STOP_ATR", 0.5))
FLOW_EXIT_CONSEC = int(min(10, max(1, _og_float("FLOW_EXIT_CONSEC", 3))))
FLOW_EXIT_MIN_PROFIT_R = max(0.0, _og_float("FLOW_EXIT_MIN_PROFIT_R", 0.5))
FLOW_EXIT_TIMEOUT_S = max(0.2, _og_float("FLOW_EXIT_TIMEOUT_S", 0.6))
FLOW_EXIT_SAME_DAY_ONLY = _og_float("FLOW_EXIT_SAME_DAY_ONLY", 1.0) != 0.0
FLOW_RECORD = _of_on("FLOW_RECORD")

# ── E286 round 214: two intraday exit rules for a LONG bought TODAY (exit_engine/intraday_guard.py; real-trade only; a carried / swing position is left alone) ──
#   FAILED_ENTRY_EXIT_MODE     live (default) | log | off   sell early a trade that never worked and has lost a fraction of its stop distance (COFORGE / CARERATING)
#   FAILED_ENTRY_MIN_AGE_MIN   the trade must be at least this many minutes old (default 20)
#   FAILED_ENTRY_LOSS_FRAC     ... and be at least this fraction of its initial stop distance (R) below entry (default 0.35)
#   FAILED_ENTRY_FOLLOW_FRAC   "never worked" = best price gained no more than this many R above entry (default 0.15)
#   PROFIT_LOCK_MODE           live (default) | log | off   trail a winner's stop behind its BEST price by the stock's own 1-minute range (MRPL stayed at breakeven at +3.3 %)
#   PROFIT_LOCK_RANGE_MULT     trail gap = this x the average 1-minute range % (default 3.0), at least PROFIT_LOCK_MIN_GAP_PCT (0.35) and at most PROFIT_LOCK_MAX_GAP_PCT (1.5)
#   PROFIT_LOCK_FALLBACK_GAP_PCT gap used when there are no 1-minute bars (default 0.6)
#   PROFIT_LOCK_MIN_GAIN_PCT   starts once the best gain reaches this % (default 0.8); the stop never goes below entry + PROFIT_LOCK_MIN_LOCK_PCT (0.1 %)
FAILED_ENTRY_EXIT_MODE = (os.getenv("FAILED_ENTRY_EXIT_MODE") or "live").strip().lower()
if FAILED_ENTRY_EXIT_MODE not in ("live", "log", "off"):
    FAILED_ENTRY_EXIT_MODE = "off"                                           # a typo must not switch it on
FAILED_ENTRY_MIN_AGE_MIN = max(1.0, _og_float("FAILED_ENTRY_MIN_AGE_MIN", 20.0))
FAILED_ENTRY_LOSS_FRAC = min(1.0, max(0.1, _og_float("FAILED_ENTRY_LOSS_FRAC", 0.35)))
FAILED_ENTRY_FOLLOW_FRAC = min(1.0, max(0.0, _og_float("FAILED_ENTRY_FOLLOW_FRAC", 0.15)))
PROFIT_LOCK_MODE = (os.getenv("PROFIT_LOCK_MODE") or "live").strip().lower()
if PROFIT_LOCK_MODE not in ("live", "log", "off"):
    PROFIT_LOCK_MODE = "off"
PROFIT_LOCK_RANGE_MULT = max(0.5, _og_float("PROFIT_LOCK_RANGE_MULT", 3.0))
PROFIT_LOCK_MIN_GAP_PCT = max(0.05, _og_float("PROFIT_LOCK_MIN_GAP_PCT", 0.35))
PROFIT_LOCK_MAX_GAP_PCT = max(PROFIT_LOCK_MIN_GAP_PCT, _og_float("PROFIT_LOCK_MAX_GAP_PCT", 1.5))
PROFIT_LOCK_FALLBACK_GAP_PCT = max(0.1, _og_float("PROFIT_LOCK_FALLBACK_GAP_PCT", 0.6))
PROFIT_LOCK_MIN_GAIN_PCT = max(0.1, _og_float("PROFIT_LOCK_MIN_GAIN_PCT", 0.8))
PROFIT_LOCK_MIN_LOCK_PCT = max(0.0, _og_float("PROFIT_LOCK_MIN_LOCK_PCT", 0.1))

# ── E286 round 214: stop / target width of an old-rule shortlist entry sold the same day (entry_engine/intraday_width.py; REAL only) ──
#   INTRADAY_WIDTH_MODE        live (default) | log | off   live = the stop is capped at max(INTRADAY_WIDTH_FLOOR_PCT, INTRADAY_WIDTH_ATR_FRAC x the daily ATR %) and the target keeps
#                              the same reward:risk ratio; log = say what it would do; off = the old 1.5 x ATR (2-6 %) stop and 3 x ATR target
#   INTRADAY_WIDTH_ATR_FRAC    share of the daily ATR % a same-day trade may risk (default 0.6)
#   INTRADAY_WIDTH_FLOOR_PCT   the cap is never tighter than this % of the price (default 1.2)
#   INTRADAY_WIDTH_LABELS      comma list of candidate decision labels the cap applies to (default "BUY NOW,PREPARE TO BUY" = the shortlist). A label that may be held overnight is left alone.
INTRADAY_WIDTH_MODE = (os.getenv("INTRADAY_WIDTH_MODE") or "live").strip().lower()
if INTRADAY_WIDTH_MODE not in ("live", "log", "off"):
    INTRADAY_WIDTH_MODE = "off"                                              # a typo must not switch it on
INTRADAY_WIDTH_ATR_FRAC = min(2.0, max(0.2, _og_float("INTRADAY_WIDTH_ATR_FRAC", 0.6)))
INTRADAY_WIDTH_FLOOR_PCT = min(6.0, max(0.5, _og_float("INTRADAY_WIDTH_FLOOR_PCT", 1.2)))
INTRADAY_WIDTH_LABELS = frozenset(x.strip().upper() for x in ((os.getenv("INTRADAY_WIDTH_LABELS") or "").strip() or "BUY NOW,PREPARE TO BUY").split(",") if x.strip())

# group 330 (2026-10-12): six more pre-buy / pre-carry checks. ALL fail open (no reading = no opinion) and every one has its own off switch.
#  * India VIX (market fear), read from market-data GET /quote/INDIAVIX:
#      VIX_GATE_ENABLED         master switch for the VIX checks
#      VIX_BLOCK_ABOVE          no NEW entries while VIX is at / above this level (0 = off)
#      VIX_CAUTION_ABOVE        at / above this level, or VIX up VIX_SPIKE_PCT % on the day: position risk x VIX_CAUTION_SIZE_MULT
#      VIX_CARRY_BLOCK_ABOVE    no overnight carry at / above this level, or VIX up VIX_CARRY_SPIKE_PCT % on the day (0 = off)
VIX_GATE_ENABLED = ((os.getenv("VIX_GATE_ENABLED") or "").strip() or "true").lower() == "true"
# group 332: default 0 = off. A weak / fearful market no longer stops BUYs (some stocks do well on down days); VIX_CAUTION_* still
# shrinks size. Set VIX_BLOCK_ABOVE=24 to bring the block back.
VIX_BLOCK_ABOVE = _og_float("VIX_BLOCK_ABOVE", 0.0)
VIX_CAUTION_ABOVE = _og_float("VIX_CAUTION_ABOVE", 18.0)
VIX_CAUTION_SIZE_MULT = _og_float("VIX_CAUTION_SIZE_MULT", 0.7)
VIX_SPIKE_PCT = _og_float("VIX_SPIKE_PCT", 10.0)
VIX_CARRY_BLOCK_ABOVE = _og_float("VIX_CARRY_BLOCK_ABOVE", 0.0)   # group 332: 0 = off (was 20); a fearful market must not force a sale
VIX_CARRY_SPIKE_PCT = _og_float("VIX_CARRY_SPIKE_PCT", 0.0)   # group 332: 0 = off (was 6)
VIX_CACHE_TTL_S = _og_float("VIX_CACHE_TTL_S", 120.0)
VIX_FETCH_TIMEOUT_S = _og_float("VIX_FETCH_TIMEOUT_S", 3.0)
#  * VWAP confirmation: a long entry must not sit BELOW the day's volume-weighted average price (sellers in control). Tolerance in % of
#    VWAP. Needs avg_price on the market-data row (Dhan average_price); unknown never blocks.
ENTRY_VWAP_GATE_ENABLED = ((os.getenv("ENTRY_VWAP_GATE_ENABLED") or "").strip() or "true").lower() == "true"
ENTRY_VWAP_TOLERANCE_PCT = _og_float("ENTRY_VWAP_TOLERANCE_PCT", 0.15)
#  * E252 (2026-10-28), ported from position-stocks E251 (entry_engine/day_spike_gate.py): no BUY at the top of a day spike (SPIKE_GUARD_MODE) and no BUY when the
#    stock has used up its normal day range (GAIN_ROOM_MODE). live (WAIT) | log (record only) | off. Both fail open on missing data.
def _og_mode(name, default="live"):
    v = ((os.getenv(name) or "").strip() or default).lower()
    return v if v in ("live", "log", "off") else default
SPIKE_GUARD_MODE = _og_mode("SPIKE_GUARD_MODE")
GAIN_ROOM_MODE = _og_mode("GAIN_ROOM_MODE")
SPIKE_DAY_PCT = _og_float("SPIKE_DAY_PCT", 4.0)               # fixed day-gain limit used when the stock's daily ATR is unknown; 0 = spike test off
SPIKE_DAY_ATR_MULT = _og_float("SPIKE_DAY_ATR_MULT", 2.0)     # adaptive limit = this x the stock's daily ATR %, clamped to the two values below
SPIKE_DAY_MIN_PCT = _og_float("SPIKE_DAY_MIN_PCT", 2.5)
SPIKE_DAY_MAX_PCT = _og_float("SPIKE_DAY_MAX_PCT", 6.0)
SPIKE_RANGE_POS = _og_float("SPIKE_RANGE_POS", 0.85)          # and the price must be at / above this position in today's range
GAIN_ROOM_RANGE_MULT = _og_float("GAIN_ROOM_RANGE_MULT", 2.0)
GAIN_ROOM_MIN_TARGET_FRAC = _og_float("GAIN_ROOM_MIN_TARGET_FRAC", 0.5)   # 0 = range test off
#  * Pre-open snapshot (entry_engine/preopen.py): at PREOPEN_SNAPSHOT_TIME_IST (default 09:10 since group 399, before the 09:15 bell) the indicative gap of the
#    queued candidates is recorded and the caches (previous-day candles, results dates / news, VIX) are warmed. A candidate that gapped up
#    PREOPEN_GAP_UP_BLOCK_PCT or more (chasing) or down PREOPEN_GAP_DOWN_BLOCK_PCT or more (falling) is not bought until PREOPEN_GAP_GATE_UNTIL_IST.
#    A price that is not fresh (older than PREOPEN_MAX_PRICE_AGE_S) is not a pre-open price and is ignored. 0 disables a side.
PREOPEN_SNAPSHOT_ENABLED = ((os.getenv("PREOPEN_SNAPSHOT_ENABLED") or "").strip() or "true").lower() == "true"
PREOPEN_SNAPSHOT_TIME_IST = (os.getenv("PREOPEN_SNAPSHOT_TIME_IST") or "").strip() or "09:10"   # group 399: was 09:08
PREOPEN_SNAPSHOT_PASSES_IST = (os.getenv("PREOPEN_SNAPSHOT_PASSES_IST") or "").strip()    # "" = PREOPEN_SNAPSHOT_TIME_IST, 09:12, 09:14
PREOPEN_GAP_GATE_UNTIL_IST = (os.getenv("PREOPEN_GAP_GATE_UNTIL_IST") or "").strip() or "11:00"
# E285 round 103: the stock's own gap rank (entry_engine/gap_rank.py). A gap above the 95th percentile of the stock's own last GAP_RANK_SESSIONS overnight gaps halves the
# setup size (setup_engine GAP_HALF_PCTILE). Needs GAP_RANK_MIN_SESSIONS gaps; unknown = the old size. false = the rule stays off.
GAP_RANK_ENABLED = ((os.getenv("GAP_RANK_ENABLED") or "").strip() or "true").lower() == "true"
GAP_RANK_SESSIONS = max(10, int(_og_float("GAP_RANK_SESSIONS", 60.0)))
GAP_RANK_MIN_SESSIONS = max(5, int(_og_float("GAP_RANK_MIN_SESSIONS", 30.0)))
# E285 round 102: overseas cues read at 08:30 IST (entry_engine/open_cues.py). A weak overnight lead (live Asia + US index futures) shrinks every long entry until OPEN_CUES_UNTIL_IST;
# it never refuses an entry and never sizes up. Weak = the average day move <= OPEN_CUES_WEAK_AVG_PCT or a US-futures cue <= OPEN_CUES_WEAK_US_FUT_PCT (size x OPEN_CUES_WEAK_MUL);
# OPEN_CUES_VERY_WEAK_FACTOR times those limits = very weak (size x OPEN_CUES_VERY_WEAK_MUL). Needs GLOBAL_CUE_MIN_READINGS readings. 0 disables a limit.
OPEN_CUES_ENABLED = ((os.getenv("OPEN_CUES_ENABLED") or "").strip() or "true").lower() == "true"
OPEN_CUES_SYMBOLS = (os.getenv("OPEN_CUES_SYMBOLS") or "").strip() or "^N225,^HSI,ES=F,NQ=F"
OPEN_CUES_TIME_IST = (os.getenv("OPEN_CUES_TIME_IST") or "").strip() or "08:30"
OPEN_CUES_UNTIL_IST = (os.getenv("OPEN_CUES_UNTIL_IST") or "").strip() or "10:30"
OPEN_CUES_RETRY_S = max(30.0, _og_float("OPEN_CUES_RETRY_S", 300.0))
OPEN_CUES_MAX_AGE_S = _og_float("OPEN_CUES_MAX_AGE_S", 7200.0)
OPEN_CUES_WEAK_AVG_PCT = _og_float("OPEN_CUES_WEAK_AVG_PCT", -0.9)
OPEN_CUES_WEAK_US_FUT_PCT = _og_float("OPEN_CUES_WEAK_US_FUT_PCT", -1.2)
OPEN_CUES_VERY_WEAK_FACTOR = max(1.0, _og_float("OPEN_CUES_VERY_WEAK_FACTOR", 2.0))
OPEN_CUES_WEAK_MUL = max(0.05, min(1.0, _og_float("OPEN_CUES_WEAK_MUL", 0.7)))
OPEN_CUES_VERY_WEAK_MUL = max(0.05, min(1.0, _og_float("OPEN_CUES_VERY_WEAK_MUL", 0.5)))
PREOPEN_GAP_UP_BLOCK_PCT = _og_float("PREOPEN_GAP_UP_BLOCK_PCT", 6.0)
PREOPEN_GAP_DOWN_BLOCK_PCT = _og_float("PREOPEN_GAP_DOWN_BLOCK_PCT", 3.0)
PREOPEN_MAX_PRICE_AGE_S = _og_float("PREOPEN_MAX_PRICE_AGE_S", 420.0)   # group 399: was 180; the 09:08-09:15 buffer sends no order updates, so a 09:14 pass sees a ~6 min old price
PREOPEN_WARM_MAX_SYMBOLS = int(_og_float("PREOPEN_WARM_MAX_SYMBOLS", 40.0))
# group344 (13 Oct log: "event fetch failed for RAMRAT (ReadTimeout)" while this warm-up ran 216 s over 60 symbols, one blocking call
# after the other, against the same event service): the warm-up now stops after PREOPEN_WARM_BUDGET_S seconds (default 45; 0 = no limit) and
# never runs once the market is open (PREOPEN_WARM_STOP_AT_OPEN=true) - a live entry check must not queue behind a cache warm-up.
PREOPEN_WARM_BUDGET_S = _og_float("PREOPEN_WARM_BUDGET_S", 45.0)
PREOPEN_WARM_STOP_AT_OPEN = ((os.getenv("PREOPEN_WARM_STOP_AT_OPEN") or "").strip() or "true").lower() == "true"

# group 333 (2026-10-12): liquidity floor (entry_engine/liquidity_gate.py): normal daily turnover (20-session mean of volume x close, crore Rs), today's
# turnover so far, and relative volume vs the normal pace of the session. A floor of 0 turns that test off; unknown inputs never block.
ENTRY_LIQUIDITY_GATE_ENABLED = ((os.getenv("ENTRY_LIQUIDITY_GATE_ENABLED") or "").strip() or "true").lower() == "true"
ENTRY_MIN_AVG_TURNOVER_CR = _og_float("ENTRY_MIN_AVG_TURNOVER_CR", 3.0)
ENTRY_MIN_DAY_TURNOVER_CR = _og_float("ENTRY_MIN_DAY_TURNOVER_CR", 1.0)
ENTRY_LIQ_MIN_TIME_IST = (os.getenv("ENTRY_LIQ_MIN_TIME_IST") or "").strip() or "10:00"
ENTRY_RVOL_MIN_TIME_IST = (os.getenv("ENTRY_RVOL_MIN_TIME_IST") or "").strip() or "09:45"
ENTRY_MIN_RVOL = _og_float("ENTRY_MIN_RVOL", 0.35)

# group 336 (2026-10-12): expiry / Friday / pre-holiday rules (entry_engine/calendar_gate.py): an entry cut-off, a smaller size and a lower overnight-carry
# cap on those sessions. Fail open; CALENDAR_RULES_ENABLED=false turns all of it off, a blank cut-off turns that cut-off off.
def _cal_str(name, default):
    raw = os.getenv(name)
    return default if raw is None else raw.strip()          # an explicitly blank variable means "no cut-off"

CALENDAR_RULES_ENABLED = ((os.getenv("CALENDAR_RULES_ENABLED") or "").strip() or "true").lower() not in ("0", "false", "no", "off")
CALENDAR_EXPIRY_WEEKDAY = int(_og_float("CALENDAR_EXPIRY_WEEKDAY", 1))      # 0=Mon..4=Fri; 1 = Tuesday (NSE index weekly expiry since Sept 2025 - verify)
CALENDAR_EXPIRY_ENTRY_CUTOFF_IST = _cal_str("CALENDAR_EXPIRY_ENTRY_CUTOFF_IST", "14:30")
CALENDAR_PRE_HOLIDAY_ENTRY_CUTOFF_IST = _cal_str("CALENDAR_PRE_HOLIDAY_ENTRY_CUTOFF_IST", "14:30")
CALENDAR_FRIDAY_ENTRY_CUTOFF_IST = _cal_str("CALENDAR_FRIDAY_ENTRY_CUTOFF_IST", "")

# group 470 (2026-10-20): ONE entry cut-off for every session (the CALENDAR_* cut-offs above only apply on expiry / pre-holiday days).
# No new BUY from ENTRY_LAST_TIME_IST on, so a position is not opened in the thin last hour and then forced out by the 15:00 square-off.
# Blank = no general cut-off. Independent of CALENDAR_RULES_ENABLED.
ENTRY_LAST_TIME_IST = _cal_str("ENTRY_LAST_TIME_IST", "14:00")

# group 470: stop-overshoot allowance used in SIZING. 17 of 24 stop-hit exits filled beyond the stop (3.1% on average, worst 17.6%), so a
# trade sized to lose exactly (entry - stop) x qty really lost more. Size is now worked out on (entry - stop) + entry x this % per share.
# 0 = old sizing. A 1-share trade that fits the plain cap still goes through.
STOP_OVERSHOOT_ALLOWANCE_PCT = max(0.0, _og_float("STOP_OVERSHOOT_ALLOWANCE_PCT", 1.0))
# E285 round 152 (3 Nov, plan item 9): since 19 Oct 1 of 10 same-day stops filled beyond the stop (by 0.24 points; exits within 0.06%), because the
# broker stop is live. When OVERNIGHT_HOLD_ENABLED is false every position is same-day, so sizing uses this smaller allowance instead of the 1% one
# (about 20% fewer shares were being cut). 0 = same-day sizing uses no allowance. Set it equal to STOP_OVERSHOOT_ALLOWANCE_PCT for the old behaviour.
STOP_OVERSHOOT_SAMEDAY_PCT = max(0.0, _og_float("STOP_OVERSHOOT_SAMEDAY_PCT", 0.25))

# group 470 / E273 round 15: the opening range (entry_engine/orb_shadow.py + orb_bars.py). ORB_MODE is live (default) | off. Live = the range and the closed-bar
# trigger are written onto flow_json["orb"] AND the swing entry reads the first 5 minutes of the 1-minute bars (SWING_OPEN_CONFIRM_ENABLED). off = nothing
# is recorded and the swing open check is skipped. There is no shadow / record-only mode: shadow, blank and junk all read as live.
ORB_MODE = (lambda v: "off" if v == "off" else "live")((os.getenv("ORB_MODE") or "").strip().lower() or "live")
ORB_RANGE_END_IST = (os.getenv("ORB_RANGE_END_IST") or "").strip() or "09:20"
ORB_CAPTURE_UNTIL_IST = (os.getenv("ORB_CAPTURE_UNTIL_IST") or "").strip() or "09:26"
ORB_LATEST_ENTRY_IST = (os.getenv("ORB_LATEST_ENTRY_IST") or "").strip() or "10:30"
ORB_LIMIT_BUFFER_PCT = max(0.0, _og_float("ORB_LIMIT_BUFFER_PCT", 0.10))
ORB_MAX_SPREAD_PCT = max(0.0, _og_float("ORB_MAX_SPREAD_PCT", 0.30))
ORB_MIN_RANGE_PCT = max(0.0, _og_float("ORB_MIN_RANGE_PCT", 0.30))
ORB_MAX_RANGE_PCT = max(0.0, _og_float("ORB_MAX_RANGE_PCT", 3.0))

# group 471: whole-day stop-out guard (entry_engine/stopout_guard.py). After STOPOUT_DAY_PAUSE_N losing stop-outs today no new automatic entry
# until the next session (0 = no pause); a symbol stopped out today is not re-bought today (STOPOUT_SYMBOL_BLOCK). Fails open.
STOPOUT_GUARD_ENABLED = ((os.getenv("STOPOUT_GUARD_ENABLED") or "").strip() or "true").lower() not in ("0", "false", "no", "off")
STOPOUT_GUARD_MODES = {m.strip().upper() for m in ((os.getenv("STOPOUT_GUARD_MODES") or "").strip() or "REAL,DEMO").split(",") if m.strip()}
STOPOUT_DAY_PAUSE_N = int(_og_float("STOPOUT_DAY_PAUSE_N", 3))
STOPOUT_SYMBOL_BLOCK = ((os.getenv("STOPOUT_SYMBOL_BLOCK") or "").strip() or "true").lower() not in ("0", "false", "no", "off")

# group 472: minimum shares per REAL entry. 1-2 share trades cannot take a partial profit or trail (SUZLON, BLUESTONE in the 20 Oct review) and
# pay the same fixed costs for less edge. A candidate whose risk-sized quantity is below this is WAITed (gate_tag min_qty). 0 = off. REAL only.
ENTRY_MIN_QTY = max(0, int(_og_float("ENTRY_MIN_QTY", 3)))
# E273 round 23: ENTRY_MIN_QTY_MODE cost (default) = the floor is the smallest quantity (up to ENTRY_MIN_QTY) at which the cost gate passes, so a mid or high priced
# name is not skipped MIN_QTY on a small trade cap when its own target pays its costs (same rule as position-stocks round 6). fixed = the flat ENTRY_MIN_QTY. Anything else = cost.
# Read at call time by cost_model.min_qty_mode(), which also turns any other value into cost (the Calibration page changes this attribute live).
ENTRY_MIN_QTY_MODE = ((os.getenv("ENTRY_MIN_QTY_MODE") or "").strip().lower() or "cost")
# E273 round 24: VWAP-below, spike chase and gain room are size penalties (entry_engine/soft_gates.py). SOFT_GATES_MODE penalty (default) | veto (the old refusals); the floor is the
# smallest total multiplier; the three ceilings are where a gate still refuses: this many % under the VWAP, this many times the day-gain limit, this fraction of the room the target needs.
SOFT_GATES_MODE = ((os.getenv("SOFT_GATES_MODE") or "").strip().lower() or "penalty")
SOFT_GATE_FLOOR = _og_float("SOFT_GATE_FLOOR", 0.25)
VWAP_HARD_UNDER_PCT = _og_float("VWAP_HARD_UNDER_PCT", 1.5)
SPIKE_HARD_MULT = _og_float("SPIKE_HARD_MULT", 1.75)
GAIN_ROOM_HARD_FRAC = _og_float("GAIN_ROOM_HARD_FRAC", 0.25)
PREOPEN_GAP_HARD_MULT = _og_float("PREOPEN_GAP_HARD_MULT", 2.0)      # E273 round 25: an unexplained pre-open gap this many times its limit is still refused
STRUCTURE_HARD_MULT = _og_float("STRUCTURE_HARD_MULT", 1.75)      # E273 round 26: a structure chase / stretch this many times its limit is still refused
DRIFT_HARD_MULT = _og_float("DRIFT_HARD_MULT", 1.75)      # E273 round 28: a price this many times ENTRY_MAX_DRIFT_ATR x ATR above the signal price is still refused as a chase; below it the entry is only sized down
LIQUIDITY_RVOL_HARD_FRAC = _og_float("LIQUIDITY_RVOL_HARD_FRAC", 0.5)   # E273 round 29: relative volume between this fraction of ENTRY_MIN_RVOL and the floor is sized down; under it the entry is still refused
CALENDAR_EXPIRY_SIZE_MULT = _og_float("CALENDAR_EXPIRY_SIZE_MULT", 0.8)
CALENDAR_PRE_HOLIDAY_SIZE_MULT = _og_float("CALENDAR_PRE_HOLIDAY_SIZE_MULT", 0.8)
CALENDAR_FRIDAY_SIZE_MULT = _og_float("CALENDAR_FRIDAY_SIZE_MULT", 0.9)
CALENDAR_EXPIRY_CARRY_MAX = int(_og_float("CALENDAR_EXPIRY_CARRY_MAX", 2))
CALENDAR_PRE_HOLIDAY_CARRY_MAX = int(_og_float("CALENDAR_PRE_HOLIDAY_CARRY_MAX", 1))
CALENDAR_FRIDAY_CARRY_MAX = int(_og_float("CALENDAR_FRIDAY_CARRY_MAX", 2))
#  * Negative news / events: no BUY (and no carry) on a stock whose event score (0-100, 50 = neutral, analysis-intelligence-service) is at / below
#    NEWS_NEGATIVE_BLOCK_SCORE, or that carries a regulatory action / delisting risk / a fresh earnings miss. 0 disables the score test.
NEWS_NEGATIVE_BLOCK_ENABLED = ((os.getenv("NEWS_NEGATIVE_BLOCK_ENABLED") or "").strip() or "true").lower() == "true"
NEWS_NEGATIVE_BLOCK_SCORE = _og_float("NEWS_NEGATIVE_BLOCK_SCORE", 35.0)
#  * Carry context (hold-or-sell at the close): on top of the existing carry rules, a position is NOT carried overnight when the market is selling
#    into the close (Nifty down CARRY_MIN_NIFTY_CHANGE_PCT or more vs the previous close), VIX is high / spiking (above), or the stock has negative news.
CARRY_CONTEXT_GATE_ENABLED = ((os.getenv("CARRY_CONTEXT_GATE_ENABLED") or "").strip() or "true").lower() == "true"
CARRY_MIN_NIFTY_CHANGE_PCT = _og_float("CARRY_MIN_NIFTY_CHANGE_PCT", 0.0)   # group 332: 0 = off (was -0.8); a weak Nifty no longer forces a sale. Negative value = old rule
CARRY_BLOCK_NEGATIVE_NEWS = ((os.getenv("CARRY_BLOCK_NEGATIVE_NEWS") or "").strip() or "true").lower() == "true"
CARRY_INDICES_TIMEOUT_S = _og_float("CARRY_INDICES_TIMEOUT_S", 4.0)
#  * Global cues at the close (entry_engine/global_cues.py): live day moves of GLOBAL_CUE_SYMBOLS (Yahoo symbols read through market-data GET /global-cues:
#    Europe is open at 15:00 IST, Asia has just closed, US index futures trade nearly 24 h). A position is NOT carried when at least GLOBAL_CUE_MIN_READINGS
#    cues read and their average is at / below CARRY_GLOBAL_MIN_AVG_PCT, or any US-futures cue is at / below CARRY_GLOBAL_US_FUT_MIN_PCT. 0 disables a test.
GLOBAL_CUES_ENABLED = ((os.getenv("GLOBAL_CUES_ENABLED") or "").strip() or "true").lower() == "true"
GLOBAL_CUE_SYMBOLS = (os.getenv("GLOBAL_CUE_SYMBOLS") or "").strip() or "^GDAXI,^FTSE,^N225,^HSI,ES=F,NQ=F"
GLOBAL_CUE_US_FUTURES = (os.getenv("GLOBAL_CUE_US_FUTURES") or "").strip() or "ES=F,NQ=F"
GLOBAL_CUE_MIN_READINGS = int(_og_float("GLOBAL_CUE_MIN_READINGS", 2.0))
GLOBAL_CUE_MAX_AGE_S = _og_float("GLOBAL_CUE_MAX_AGE_S", 21600.0)
GLOBAL_CUE_CACHE_TTL_S = _og_float("GLOBAL_CUE_CACHE_TTL_S", 300.0)
GLOBAL_CUE_TIMEOUT_S = _og_float("GLOBAL_CUE_TIMEOUT_S", 12.0)
CARRY_GLOBAL_MIN_AVG_PCT = _og_float("CARRY_GLOBAL_MIN_AVG_PCT", -0.9)
CARRY_GLOBAL_US_FUT_MIN_PCT = _og_float("CARRY_GLOBAL_US_FUT_MIN_PCT", -1.2)
# 2026-09-10 (session22, user request): moved from 15:15 to 15:00. Two
# reasons: (1) decision #33 (session21e, live Dhan order-book evidence)
# found that SELLs placed close to Dhan's intraday cutoff generated a large
# retry-storm of failed orders (205 failed vs 12 success) — firing
# square-off 15 minutes earlier gives materially more buffer before that
# cutoff for slow fills/partial retries to complete cleanly instead of
# racing the clock. (2) it leaves a clean ~15-25 minute window before the
# 15:30 close for EOD_SIGNAL_SCAN below to run against still-live prices
# without any risk of re-entering something square-off just flattened.
EOD_SQUAREOFF_TIME_IST = os.getenv("EOD_SQUAREOFF_TIME_IST", "15:00")
EOD_SIGNAL_SCAN_TIME_IST = os.getenv("EOD_SIGNAL_SCAN_TIME_IST", "15:05")
# E285 round 170 (C1): the 15:00 square-off runs once; a MARKET sell that Dhan cancels or rejects (28 and 29 Oct) used to be left alone, so a position could stay open
# past 15:30. A retry pass (execution/eod_retry.py, auto_pilot._eod_squareoff_retry) sends the sell again every EOD_RETRY_INTERVAL_SEC until EOD_RETRY_UNTIL_IST, at most
# EOD_RETRY_MAX_TRIES times, then ONE Telegram alert names what is still open. REAL only, and only the positions the 15:00 run itself meant to sell (never an overnight hold).
# Real Money Calibration page switches, read at call time; EOD_RETRY_ENABLED=false turns the pass off.
EOD_RETRY_ENABLED = ((os.getenv("EOD_RETRY_ENABLED") or "").strip() or "true").lower() == "true"
try:
    EOD_RETRY_INTERVAL_SEC = min(600, max(30, int(((os.getenv("EOD_RETRY_INTERVAL_SEC") or "").strip() or "120"))))
except ValueError:
    EOD_RETRY_INTERVAL_SEC = 120
try:
    EOD_RETRY_MAX_TRIES = min(10, max(1, int(((os.getenv("EOD_RETRY_MAX_TRIES") or "").strip() or "5"))))
except ValueError:
    EOD_RETRY_MAX_TRIES = 5
EOD_RETRY_UNTIL_IST = ((os.getenv("EOD_RETRY_UNTIL_IST") or "").strip() or "15:20")
# group292: once per IST trading day, from this time on, store today's per-trade expectancy report (trade_records.py) as a
# snapshot and push a short summary to Telegram. After the EOD square-off and the 15:30 close; sells that fill later still
# have their charges estimated until the ledger books them. DAILY_REPORT_ENABLED=0 turns the step off.
DAILY_REPORT_ENABLED = (os.getenv("DAILY_REPORT_ENABLED") or "1").strip().lower() not in ("0", "false", "no", "off")
DAILY_REPORT_TIME_IST = os.getenv("DAILY_REPORT_TIME_IST", "15:45")
# group293: while a stored snapshot still has ESTIMATED charges (the ledger has not booked every order yet), rebuild it every
# DAILY_REPORT_REFRESH_MINUTES (default 15, 0 = off) until DAILY_REPORT_REFRESH_UNTIL_IST (default 18:00). The stored
# snapshot is overwritten; one "updated" Telegram message is sent only when trades, charges or net P&L changed.
def _daily_report_refresh_minutes() -> float:
    try:
        v = float(((os.getenv("DAILY_REPORT_REFRESH_MINUTES") or "").strip() or "15"))
    except ValueError:
        return 15.0
    return v if v == v and v >= 0 else 15.0


DAILY_REPORT_REFRESH_MINUTES = _daily_report_refresh_minutes()
DAILY_REPORT_REFRESH_UNTIL_IST = ((os.getenv("DAILY_REPORT_REFRESH_UNTIL_IST") or "").strip() or "18:00")

# How often the time-trigger loop wakes to check the clock (seconds).
SCHEDULE_CHECK_INTERVAL_SECONDS = max(20, env_int_safe("SCHEDULE_CHECK_INTERVAL_SECONDS", 60))

# group 390: opening fast window. From OPENING_FAST_START_IST (HH:MM) to OPENING_FAST_END_IST on a weekday the schedule loop wakes
# every OPENING_FAST_SCHEDULE_SECONDS and the full entry cycle every OPENING_FAST_CYCLE_SECONDS, so a 09:15 entry does not wait
# for the next 60 s / 180 s tick. Outside the window the normal intervals apply. OPENING_FAST_CYCLE_SECONDS=0 turns the fast
# cadence off for both loops.
OPENING_FAST_START_IST = (os.getenv("OPENING_FAST_START_IST") or "").strip() or "09:10"
OPENING_FAST_END_IST = (os.getenv("OPENING_FAST_END_IST") or "").strip() or "09:30"
OPENING_FAST_SCHEDULE_SECONDS = max(5, env_int_safe("OPENING_FAST_SCHEDULE_SECONDS", 5))
OPENING_FAST_CYCLE_SECONDS = max(0, env_int_safe("OPENING_FAST_CYCLE_SECONDS", 10))

# ── EOD signal scan (2026-09-10, session22 — user request) ─────────────────
# "When market closes for the day, pick some stocks based on end-of-day
# signals (positive news/results/events, momentum into the close) so they
# can be bought first thing next morning instead of waiting to be
# rediscovered" — this is the config for that feature. It is entirely
# additive: it runs candidate_engine.candidates.refresh_candidates() one
# more time near the close (a normal, already-existing scan — nothing new
# is fetched here that today's earlier cycles didn't already know how to
# fetch), then keeps only the top few by conviction as an "overnight
# priority" list consumed by tomorrow's pre-pick. See auto_pilot.py's
# _eod_signal_scan / _prepick and models.py's TradeCandidate.overnight_priority.
EOD_SIGNAL_SCAN_MAX_CANDIDATES = env_int_safe("EOD_SIGNAL_SCAN_MAX_CANDIDATES", 5, lo=0)
# Below this conviction score, a late-day candidate isn't strong enough to
# carry as an overnight priority pick — matches the same conviction scale
# (0-100) the rest of entry_engine/candidate_engine already use.
EOD_SIGNAL_SCAN_MIN_CONVICTION = env_float_safe("EOD_SIGNAL_SCAN_MIN_CONVICTION", 60.0)

# 2026-09-11 (session23, user request): "if the system stock looks good it
# can place an order that day too — better than next day's open, which is
# more volatile and we might miss the move." Adds a SECOND, stricter tier
# on top of the queue-only behaviour above: among the picks that already
# cleared EOD_SIGNAL_SCAN_MIN_CONVICTION, the ones at/above this bar are
# handed to the normal entry pipeline (entry_engine.entry.evaluate_mode)
# for evaluation RIGHT NOW at ~15:05, instead of only being snapshotted for
# tomorrow. This does NOT bypass any gate — extension/drift caps,
# risk_engine, regime gate, and cash checks all still apply exactly as they
# do to any other candidate; it only decides which candidates get a same-day
# shot at all. Deliberately set well above EOD_SIGNAL_SCAN_MIN_CONVICTION
# (75 vs 60) because a same-day fill has ~20-25 minutes of live trading left
# and becomes an overnight position once taken (square-off for the day has
# already run) — both real risks that a next-morning entry doesn't carry.
# Anything picked for this tier that doesn't actually fill today (gate
# rejection, disarmed mode, insufficient cash) automatically falls back
# into the normal overnight-priority queue for tomorrow rather than being
# lost — see auto_pilot._eod_signal_scan.
EOD_SIGNAL_SCAN_ENTRY_MIN_CONVICTION = env_float_safe("EOD_SIGNAL_SCAN_ENTRY_MIN_CONVICTION", 75.0)
EOD_SIGNAL_SCAN_ENTRY_MAX_CANDIDATES = env_int_safe("EOD_SIGNAL_SCAN_ENTRY_MAX_CANDIDATES", 2, lo=0)
# 2026-10-20: master switch for the same-day tier above. Default OFF: 15:05 entries are overnight CNC positions and the
# REAL closed-trade records show them losing (hold_bucket: 1 day -2.98% vs same day -0.65%; charges dominate the loss).
EOD_SIGNAL_SCAN_SAME_DAY_ENTRY_ENABLED = ((os.getenv("EOD_SIGNAL_SCAN_SAME_DAY_ENTRY_ENABLED") or "").strip() or "false").lower() in ("1", "true", "yes", "on")

# ── After-hours news scan (2026-09-17, session56 — user request) ────────────
# After market close, poll Moneycontrol/LiveMint/ET RSS feeds hourly, classify
# headlines by catalyst type, score and deduplicate by symbol, and persist into
# NextDayWatchlistEntry for the next trading day's _prepick to consume as
# high-priority candidates. All features controlled by the single DB toggle
# gate.afterhours_news_scan_enabled (DEFAULT OFF — same pattern as every other
# scheduled feature). No order placement — only pre-seeds the candidate queue.
#
# Active window: AFTERHOURS_SCAN_START_IST (default 15:45) to
#   AFTERHOURS_SCAN_END_IST (default 08:45 next day). The loop fires every 6 h off-market
#   and every 30 min 08:00-09:00 IST (see the 2026-10-04 block below). A final
#   "finalize" pass runs at AFTERHOURS_FINALIZE_TIME_IST (default 08:45) to
#   trim to the top-N shortlist before the open.
AFTERHOURS_SCAN_START_IST     = os.getenv("AFTERHOURS_SCAN_START_IST", "15:45")
AFTERHOURS_SCAN_END_IST       = os.getenv("AFTERHOURS_SCAN_END_IST", "08:45")
AFTERHOURS_FINALIZE_TIME_IST  = os.getenv("AFTERHOURS_FINALIZE_TIME_IST", "08:45")
AFTERHOURS_SCAN_INTERVAL_SECONDS = max(
    300, env_int_safe("AFTERHOURS_SCAN_INTERVAL_SECONDS", 3600)
)  # floor 5 min — RSS feeds are NOT rate-limited like quote APIs, but no point scanning faster than 5 min
# 2026-10-04 (user request): TIME-OF-DAY scan cadence instead of one fixed interval.
#   * off-market hours (15:45 -> 08:00 IST): one scan every AFTERHOURS_SCAN_OFFHOURS_INTERVAL_SECONDS
#     (default 21600 = 6 h) - RSS news barely moves overnight, no point polling every 30 min
#   * pre-open ramp (08:00 -> 09:00 IST): one scan every AFTERHOURS_SCAN_RAMP_INTERVAL_SECONDS
#     (default 1800 = 30 min) so the shortlist is fresh when the 08:45 finalize pass runs
# AFTERHOURS_SCAN_INTERVAL_SECONDS is kept (status endpoint / old env files) but the loop no longer sleeps on it.
AFTERHOURS_SCAN_RAMP_START_IST = os.getenv("AFTERHOURS_SCAN_RAMP_START_IST", "08:00")
AFTERHOURS_SCAN_RAMP_END_IST   = os.getenv("AFTERHOURS_SCAN_RAMP_END_IST", "09:00")
AFTERHOURS_SCAN_RAMP_INTERVAL_SECONDS = max(
    300, env_int_safe("AFTERHOURS_SCAN_RAMP_INTERVAL_SECONDS", 1800)
)
# 2026-10-08 (group 238): an RSS feed whose every URL answered with a bot-gate status (HTTP 403/429/...)
# is skipped for this long (floor 60 s) instead of being retried on every scan / 15-min intraday tick.
AFTERHOURS_RSS_BLOCKED_COOLDOWN_SECONDS = max(
    60, env_int_safe("AFTERHOURS_RSS_BLOCKED_COOLDOWN_SECONDS", 1800)
)
AFTERHOURS_SCAN_OFFHOURS_INTERVAL_SECONDS = max(
    300, env_int_safe("AFTERHOURS_SCAN_OFFHOURS_INTERVAL_SECONDS", 21600)
)
# 2026-10-04 (user request): LIGHTWEIGHT MARKET-HOURS NEWS CHECK. The after-hours loop sleeps through
# 09:00-15:45; news still breaks during the session, so a second, much lighter loop polls the same RSS
# feeds every INTRADAY_NEWS_INTERVAL_SECONDS (default 900 = 15 min) inside INTRADAY_NEWS_START_IST ..
# INTRADAY_NEWS_END_IST (default 09:00-15:45 IST, trading days only). It only looks at NEW headlines
# published in the last INTRADAY_NEWS_MAX_AGE_MINUTES, never calls the quote APIs, never places or
# injects anything - it stores a small CAPPED score nudge per symbol that Gate 6 ranking adds to a
# candidate that is ALREADY in the queue (+ for fresh positive news, - for fresh negative news).
# Runs only while gate.afterhours_news_scan_enabled is on for at least one mode (same single toggle).
INTRADAY_NEWS_START_IST = os.getenv("INTRADAY_NEWS_START_IST", "09:00")
INTRADAY_NEWS_END_IST   = os.getenv("INTRADAY_NEWS_END_IST", "15:45")
INTRADAY_NEWS_INTERVAL_SECONDS = max(
    300, env_int_safe("INTRADAY_NEWS_INTERVAL_SECONDS", 900)
)  # floor 5 min - RSS is cheap, but there is no value polling faster than feeds publish
INTRADAY_NEWS_MAX_AGE_MINUTES = max(
    15, env_int_safe("INTRADAY_NEWS_MAX_AGE_MINUTES", 180)
)  # a headline older than this is ignored and an old nudge expires after it
INTRADAY_NEWS_MIN_SCORE = env_float_safe("INTRADAY_NEWS_MIN_SCORE", 20.0)  # positive headlines scoring below this (see afterhours_scan._score_headline) give no nudge
INTRADAY_NEWS_BONUS_CAP = env_float_safe("INTRADAY_NEWS_BONUS_CAP", 8.0)  # max points ADDED to a candidate's Gate 6 ranking score for fresh positive news
INTRADAY_NEWS_PENALTY_CAP = env_float_safe("INTRADAY_NEWS_PENALTY_CAP", 10.0)  # points SUBTRACTED for fresh negative news (probe, downgrade, fraud...) - can push a marginal candidate under the Gate 6 floor
INTRADAY_NEWS_ALERT_MIN_SCORE = env_float_safe("INTRADAY_NEWS_ALERT_MIN_SCORE", 45.0)  # Telegram alert for strong positive hits at/above this score (set 101 to turn positive-only alerts off); any hit on a queued candidate always alerts

# E272 round 6: the after-hours scan reads the typed event feed (analysis-intelligence-service GET {EVENT_URL}/events/active, the same feed Position Stocks
# reads) instead of only scoring keywords here. Mode: both (default: typed hits go over the keyword hits, the old RSS scan still runs, so nothing is lost
# while the feed's sources are unproven) | feed (the feed alone; the old RSS scan runs only when the feed is down) | legacy (the old keyword scan only).
# A negative event is kept as a veto row (score 0, event tag in catalyst_source) instead of being thrown away.
AFTERHOURS_EVENT_FEED_MODE = (os.getenv("AFTERHOURS_EVENT_FEED_MODE") or "both").strip().lower()
if AFTERHOURS_EVENT_FEED_MODE not in ("both", "feed", "legacy"):
    AFTERHOURS_EVENT_FEED_MODE = "both"
AFTERHOURS_EVENT_FEED_TIMEOUT_S = max(0.5, env_float_safe("AFTERHOURS_EVENT_FEED_TIMEOUT_S", 4.0))
# E272 round 6: new polling cadence (IST). Evening 15:30-20:00 every 30 min (results and filings season), night 20:00-08:00 every 2 h, pre-open ramp
# 08:00-09:00 every 10 min. false = the old cadence above (15:45 start, 6 h off-market, 30 min ramp). All polls stay inside the RSS block cooldown.
AFTERHOURS_CADENCE_V2 = (os.getenv("AFTERHOURS_CADENCE_V2") or "true").strip().lower() in ("1", "true", "yes", "on")
AFTERHOURS_V2_START_IST = os.getenv("AFTERHOURS_V2_START_IST", "15:30")

# E272 round 7: market-hours news is a reader over the same typed event feed (analysis-intelligence-service GET {EVENT_URL}/events/active).
# INTRADAY_EVENT_SOURCE: feed (default; the old RSS keyword pass runs only when the feed is down, so an outage changes nothing) | legacy (the RSS keyword pass only).
# The ranking nudge is gone for typed events: a fresh NEGATIVE event is a hard veto on a long (Gate 5.9), a fresh strong POSITIVE event of a trigger type
# queues a candidate from 09:20 (every normal gate, hard veto and the risk engine still apply to it). Unknown polarity never does either.
INTRADAY_EVENT_SOURCE = (os.getenv("INTRADAY_EVENT_SOURCE") or "feed").strip().lower()
if INTRADAY_EVENT_SOURCE not in ("feed", "legacy"):
    INTRADAY_EVENT_SOURCE = "feed"
INTRADAY_EVENT_VETO = (os.getenv("INTRADAY_EVENT_VETO") or "true").strip().lower() in ("1", "true", "yes", "on")
INTRADAY_EVENT_VETO_MIN_STRENGTH = env_float_safe("INTRADAY_EVENT_VETO_MIN_STRENGTH", 0.40, lo=0, hi=1)      # announce-time strength (type weight)
INTRADAY_EVENT_VETO_MAX_AGE_MINUTES = max(30, env_int_safe("INTRADAY_EVENT_VETO_MAX_AGE_MINUTES", 360))  # a veto outlives the 3 h news window
# E274 round 45: a NEGATIVE typed event on a stock we HOLD (exit_engine/event_exit.py; S4 is the exit trigger here, never an entry). off | tighten | exit. Strong (>= STRONG) = sell, weak (>= MIN) = stop
# to just under the price; never before EVENT_EXIT_START_IST (the opening print); a market-hours event only counts when announced after the entry, an after-hours one only for a position opened on an earlier day.
_eem = (os.getenv("EVENT_EXIT_MODE") or "").strip().lower()
EVENT_EXIT_MODE = _eem if _eem in ("off", "tighten", "exit") else "exit"
EVENT_EXIT_MIN_STRENGTH = env_float_safe("EVENT_EXIT_MIN_STRENGTH", 0.40, lo=0, hi=1)
EVENT_EXIT_STRONG_STRENGTH = env_float_safe("EVENT_EXIT_STRONG_STRENGTH", 0.60, lo=0, hi=1)
EVENT_EXIT_TIGHT_ATR = env_float_safe("EVENT_EXIT_TIGHT_ATR", 0.25, lo=0)
EVENT_EXIT_START_IST = (os.getenv("EVENT_EXIT_START_IST") or "").strip() or "09:20"
EVENT_EXIT_MAX_AGE_MINUTES = max(30, env_int_safe("EVENT_EXIT_MAX_AGE_MINUTES", 360))
# E274 round 46: an event exit for AFTER-HOURS news (known before the open) is sent as a marketable LIMIT sell (last price minus the buffer, rounded down to the tick) instead of MARKET, so the
# 09:20 open is not sold into a thin book; if it does not fill within EXIT_LIMIT_VALIDITY_MINUTES the existing expiry pass cancels it and resends the rest as MARKET. A market-hours event stays MARKET.
EVENT_EXIT_LIMIT_ENABLED = (os.getenv("EVENT_EXIT_LIMIT_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")
EVENT_EXIT_LIMIT_BUFFER_PCT = max(0.05, min(3.0, env_float_safe("EVENT_EXIT_LIMIT_BUFFER_PCT", 0.5)))
# E274 round 48: momentum health for a SWING position on 5-minute bars (exit_engine/swing_momentum.py). off | tighten | exit. A BOOK needs SWING_MOMENTUM_BOOK_N signals and a gain of SWING_MOMENTUM_MIN_PROFIT_PCT; 2 signals tighten the stop.
_smm = (os.getenv("SWING_MOMENTUM_EXIT_MODE") or "").strip().lower()
SWING_MOMENTUM_EXIT_MODE = _smm if _smm in ("off", "tighten", "exit") else "exit"
SWING_MOMENTUM_BOOK_N = max(2, env_int_safe("SWING_MOMENTUM_BOOK_N", 3))
SWING_MOMENTUM_MIN_PROFIT_PCT = env_float_safe("SWING_MOMENTUM_MIN_PROFIT_PCT", 1.0, lo=0)
SWING_MOMENTUM_MIN_BARS = max(3, env_int_safe("SWING_MOMENTUM_MIN_BARS", 6))          # complete 5-minute bars needed (30 minutes) before any opinion
SWING_MOMENTUM_NO_NEW_BEST_MIN = env_float_safe("SWING_MOMENTUM_NO_NEW_BEST_MIN", 90, lo=0)   # minutes without a new high of the day before "no_new_best" is on (setup history replaces it later)
SWING_MOMENTUM_GAP_MIN_PCT = env_float_safe("SWING_MOMENTUM_GAP_MIN_PCT", 0.5, lo=0)          # smallest stop distance behind the price when tightening
INTRADAY_EVENT_TRIGGER = (os.getenv("INTRADAY_EVENT_TRIGGER") or "true").strip().lower() in ("1", "true", "yes", "on")
INTRADAY_EVENT_TRIGGER_MIN_STRENGTH = env_float_safe("INTRADAY_EVENT_TRIGGER_MIN_STRENGTH", 0.60, lo=0, hi=1)
INTRADAY_EVENT_TRIGGER_MAX_AGE_MINUTES = max(5, env_int_safe("INTRADAY_EVENT_TRIGGER_MAX_AGE_MINUTES", 30))  # older than this = priced in
INTRADAY_EVENT_TRIGGER_MAX_PER_DAY = max(0, env_int_safe("INTRADAY_EVENT_TRIGGER_MAX_PER_DAY", 3))      # per mode
INTRADAY_EVENT_TRIGGER_TYPES = tuple(t.strip() for t in ((os.getenv("INTRADAY_EVENT_TRIGGER_TYPES") or "").strip() or "results,order,deal").split(",") if t.strip())
INTRADAY_EVENT_TRIGGER_START_IST = os.getenv("INTRADAY_EVENT_TRIGGER_START_IST", "09:20")   # no trigger before the open settles; pre-open events go through the 09:05 list
INTRADAY_PREOPEN_REBUILD_IST = os.getenv("INTRADAY_PREOPEN_REBUILD_IST", "09:05")
# E272 round 7: market-hours cadence (follows AFTERHOURS_CADENCE_V2): every minute 09:00-09:20, every 3 minutes 09:20-15:30. OFF = the old 15-minute loop to 15:45.
INTRADAY_V2_FAST_END_IST = os.getenv("INTRADAY_V2_FAST_END_IST", "09:20")
INTRADAY_V2_END_IST = os.getenv("INTRADAY_V2_END_IST", "15:30")
INTRADAY_V2_FAST_INTERVAL_SECONDS = max(30, env_int_safe("INTRADAY_V2_FAST_INTERVAL_SECONDS", 60))
INTRADAY_V2_SLOW_INTERVAL_SECONDS = max(60, env_int_safe("INTRADAY_V2_SLOW_INTERVAL_SECONDS", 180))
AFTERHOURS_V2_EVENING_END_IST = os.getenv("AFTERHOURS_V2_EVENING_END_IST", "20:00")
AFTERHOURS_V2_EVENING_INTERVAL_SECONDS = max(300, env_int_safe("AFTERHOURS_V2_EVENING_INTERVAL_SECONDS", 1800))
AFTERHOURS_V2_NIGHT_INTERVAL_SECONDS = max(300, env_int_safe("AFTERHOURS_V2_NIGHT_INTERVAL_SECONDS", 7200))
AFTERHOURS_V2_RAMP_INTERVAL_SECONDS = max(60, env_int_safe("AFTERHOURS_V2_RAMP_INTERVAL_SECONDS", 600))

AFTERHOURS_SCAN_MAX_NEXTDAY_CANDIDATES = env_int_safe("AFTERHOURS_SCAN_MAX_NEXTDAY_CANDIDATES", 8, lo=0)  # top-N kept after finalize pass; rest are marked consumed (discarded)
# Minimum priority_score a NextDayWatchlistEntry must have to be injected as
# a TradeCandidate by _prepick. Set conservatively — the score formula tops
# at 100; 30 means at least a weak-news hit on a decent source, 50 means a
# real catalyst (results/bulk/insider) on a trusted feed.
AFTERHOURS_SCAN_MIN_INJECT_SCORE = env_float_safe("AFTERHOURS_SCAN_MIN_INJECT_SCORE", 30.0)
# 2026-09-17 fix (session58, user request): both the RSS headlines and the
# bulk/block-deal hits pulled into the after-hours scan need to actually be
# RECENT news — an RSS feed occasionally re-serves an older item near the
# top (feed re-publish, cache hiccup), and api-gateway's /stockky-hot bulk-
# deal bucket carries whatever the most recent underlying deal/insider
# filing was, which isn't always today's. Without an age check, a stale
# item could get pre-seeded into tomorrow's watchlist as if it were fresh
# after-hours news. Round 600 (user rule: news older than 3 days is never recorded or acted on): bounded to 1-3 days, default 3 (it was 3-7,
# default 5). 3 days still holds a Friday-afternoon story scanned on Monday morning (about 65 h). NEWS_MAX_AGE_DAYS (the same setting the event
# and news services read) sets the default; AFTERHOURS_SCAN_MAX_NEWS_AGE_DAYS can only lower it.
AFTERHOURS_SCAN_MAX_NEWS_AGE_DAYS = min(3, max(1, env_int_safe("AFTERHOURS_SCAN_MAX_NEWS_AGE_DAYS", env_int_safe("NEWS_MAX_AGE_DAYS", 3))))

# ── US sector overnight signal (2026-09-11, session23 — user request) ──────
# "We can take some idea from the US stock market sector-wise, or on some
# point based on that, predict something early" — used ONLY at PREPICK
# (~09:00 IST), which is safely after the US session has closed for the
# night (NYSE/NASDAQ close ~02:00-02:30 IST during EDT, ~03:00-03:30 IST
# during EST). Fetches a handful of US sector ETFs (see
# market_context/sector_signal.py) via the yfinance dependency this service
# already uses elsewhere (surprise_premarket.py), maps each candidate's
# NSE sector to the closest US sector ETF via a static table (only covers
# the major NSE sectoral-index constituents — an unmapped symbol simply
# gets no bonus, never a penalty for being unmapped), and adds a small,
# CAPPED bonus/penalty to that candidate's ranking score at Gate 6 — same
# "ranking nudge, not a gate bypass" posture as ENTRY_OVERNIGHT_PRIORITY_BONUS
# above. Off by default until proven in DEMO.
US_SECTOR_SIGNAL_ENABLED = os.getenv("US_SECTOR_SIGNAL_ENABLED", "false").lower() == "true"
# Max points added/subtracted at the extreme (a sector ETF at
# +/-US_SECTOR_BONUS_FULL_SCALE_PCT% or beyond gets the full +/-cap;
# scaled linearly in between, capped both ends).
US_SECTOR_BONUS_CAP = env_float_safe("US_SECTOR_BONUS_CAP", 6.0)
US_SECTOR_BONUS_FULL_SCALE_PCT = env_float_safe("US_SECTOR_BONUS_FULL_SCALE_PCT", 1.5)

# ── Telegram — direct bot notifications for fills/exits/auto-pilot ticks.
#    Separate from notification-scheduler-service's own Telegram config on
#    purpose: that service notifies about SCAN opportunities (candidates
#    found), this one notifies about actual REAL-money order/position
#    events, so a token/chat can be shared or split independently.
#    Create a bot via @BotFather, then message it once and open
#    https://api.telegram.org/bot<token>/getUpdates to read your chat_id.
TELEGRAM_BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
TELEGRAM_CHAT_ID = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()


def startup_config_errors() -> list[str]:
    """Real, blocking config problems — checked once at boot (main.py) so a
    misconfigured deploy fails loudly instead of booting into a state that
    LOOKS armed-capable but can't actually protect anything."""
    errors = []
    if not ADMIN_PASSWORD_HASH:
        errors.append("ADMIN_PASSWORD_HASH is not set — service cannot authenticate an admin.")
    if not (SESSION_SECRET or (os.getenv("SESSION_SECRET_REAL_TRADE") or "").strip()):
        errors.append("SESSION_SECRET_REAL_TRADE (or the legacy SESSION_SECRET) is not set — admin sessions cannot be signed.")
    if not DHAN_CREDENTIAL_ENC_KEY:
        errors.append("DHAN_CREDENTIAL_ENC_KEY is not set — Dhan credentials cannot be stored safely.")
    if DHAN_TOTP_ENABLED and not DHAN_TOTP_SECRET:
        errors.append("DHAN_TOTP_ENABLED=true but DHAN_TOTP_SECRET is not set.")
    return errors

# ── Trading thresholds — two categories (STRUCTURAL and REGIME-DEPENDENT) ────
#
# STRUCTURAL (permanent hygiene — never change based on market conditions):
#   These are mathematical safety caps, not market-regime judgments. They
#   should stay constant regardless of bull/bear market.
#
RISK_MAX_POSITION_CONCENTRATION_PCT = env_float_safe("RISK_MAX_POSITION_CONCENTRATION_PCT", 25.0, lo=0, hi=100)
RISK_MIN_STOCK_PRICE                = env_float_safe("RISK_MIN_STOCK_PRICE", 10.0, lo=0)
CANDIDATE_MIN_STOCK_PRICE           = env_float_safe("CANDIDATE_MIN_STOCK_PRICE", 10.0, lo=0)
# How long a symbol that already has a candidate row (this mode, any source
# track) is skipped from being re-fetched/re-inserted. Without this, a
# symbol that keeps qualifying every cycle (e.g. still sitting in the
# volume-shock universe) got a brand-new TradeCandidate row every cycle,
# which is what produced repeated duplicate cards on the Watchlist tab.
CANDIDATE_DEDUPE_COOLDOWN_HOURS     = env_float_safe("CANDIDATE_DEDUPE_COOLDOWN_HOURS", 6.0, lo=0)
CANDIDATE_MAX_ATR_PCT               = env_float_safe("CANDIDATE_MAX_ATR_PCT", 7.0, lo=0)
CANDIDATE_VOLUME_HEALTH_RATIO       = env_float_safe("CANDIDATE_VOLUME_HEALTH_RATIO", 0.80, lo=0)
CANDIDATE_BULLISH_THRESHOLD_PCT     = env_float_safe("CANDIDATE_BULLISH_THRESHOLD_PCT", 0.5, lo=0)
ENTRY_MAX_DRIFT_ATR                 = env_float_safe("ENTRY_MAX_DRIFT_ATR", 0.75, lo=0)
ENTRY_CONVICTION_MIDPOINT           = env_float_safe("ENTRY_CONVICTION_MIDPOINT", 65.0)
ENTRY_CONVICTION_MAX_SCALE          = env_float_safe("ENTRY_CONVICTION_MAX_SCALE", 0.25, lo=0)
EXIT_BREAKEVEN_ATR_TRIGGER          = env_float_safe("EXIT_BREAKEVEN_ATR_TRIGGER", 1.0, lo=0)
# E285 round 156 (plan item 11): the breakeven stop sat at the exact entry price, which is a NET loss once charges are paid (one breakeven fired at +1.28% and
# exited at +0.10%). The stop now goes to entry + the estimated round-trip charges per share + BREAKEVEN_BUFFER_PCT of entry (default 0.05 %), so a stop-out at
# "breakeven" is about zero net. BREAKEVEN_COVER_CHARGES=false = the old exact-entry stop. Never placed at or above the current price (then the old entry level is used).
BREAKEVEN_COVER_CHARGES = ((os.getenv("BREAKEVEN_COVER_CHARGES") or "").strip() or "true").lower() == "true"
BREAKEVEN_BUFFER_PCT = max(0.0, _og_float("BREAKEVEN_BUFFER_PCT", 0.05))
EXIT_EMERGENCY_LOSS_MULT            = env_float_safe("EXIT_EMERGENCY_LOSS_MULT", 1.5, lo=0)
EXIT_PARTIAL_FRACTION               = env_float_safe("EXIT_PARTIAL_FRACTION", 0.60, lo=0, hi=1)
EXIT_MAX_HOLD_DAYS                  = env_int_safe("EXIT_MAX_HOLD_DAYS", 10, positive=True)
EXIT_EARLY_WARN_DAYS                = env_int_safe("EXIT_EARLY_WARN_DAYS", 6, lo=0)

# 2026-09-15 fix (session40 — DATAMATICS position 81, 89 consecutive
# REJECTED zero-fill exit-SELL attempts over ~4.5h, see
# models.py TradePosition.consecutive_exit_failures docstring for the full
# incident). A SELL that dies with zero fill at the broker used to be
# retried again on the very next cycle, forever, with no backoff and no
# alert — indistinguishable in the logs from a healthy retry loop even
# after dozens of identical rejections. These three settings back that
# off: cooldown doubles (capped at the max) with each consecutive
# rejection for the SAME position, and an operator alert fires once the
# streak crosses the threshold (and again every additional multiple of it,
# so a very long stuck streak doesn't go silent after the first alert).
EXIT_RETRY_BASE_COOLDOWN_SECONDS    = env_int_safe("EXIT_RETRY_BASE_COOLDOWN_SECONDS", 60, lo=0)
EXIT_RETRY_MAX_COOLDOWN_SECONDS     = env_int_safe("EXIT_RETRY_MAX_COOLDOWN_SECONDS", 900, lo=0)
EXIT_RETRY_URGENT_MAX_COOLDOWN_SECONDS = env_int_safe("EXIT_RETRY_URGENT_MAX_COOLDOWN_SECONDS", 120, lo=0)   # E364: cap for stop_hit / emergency_gap_down
EXIT_RETRY_ALERT_THRESHOLD          = env_int_safe("EXIT_RETRY_ALERT_THRESHOLD", 5, lo=0)

#
# REGIME-DEPENDENT (review monthly or on material market-regime shift):
#   These are tactical thresholds tied to current market conditions. They were
#   set on 2026-08-28 based on Nifty correction (−7% in 6m), FII net-short.
#   adaptive_thresholds.py auto-adjusts ENTRY_REGIME_MIN_SCORE from DB history;
#   the others below are static-with-staleness-warning until the next review.
#
#   LAST REVIEWED: 2026-08-28 (Nifty 24,090, FII net-short, Midcap outperforming)
#   RE-REVIEWED 2026-10-04: owner kept all six values unchanged (dates below moved to match).
#   Next review: trigger on Nifty crossing 25,500 OR monthly on the 1st.
#
ENTRY_REGIME_MIN_SCORE              = env_int_safe("ENTRY_REGIME_MIN_SCORE", 25)   # ADAPTIVE: auto-computed from history. 2026-09-03: lowered 38→25. Rationale: Nifty flat (+0.05%) but individual stocks making 7-17% moves (Hikal, Raymond, GOCL etc). Broad market regime score should not block individual volume-shock movers. REGIME_OVERRIDE still lets top-1 high-conviction candidate through even below this gate.
# 2026-08-31: the adaptive regime gate (see adaptive_thresholds.py) is a
# TRAILING 90-day p20 — after a sharp, recent regime break it can sit far
# above today's actual score for weeks (e.g. gate=65 vs today's score=19),
# during which the fully-strict gate blocks every single REAL entry with no
# way for even the strongest setup to get through. REGIME_OVERRIDE_TOP_N lets
# the N highest-conviction candidates per cycle bypass ONLY this gate — they
# still have to clear every other gate (drift, R:R floor, risk sizing, risk
# engine) unchanged, and get sized at REGIME_OVERRIDE_RISK_SCALE of normal
# risk as an extra margin for trading against a still-weak market read. Set
# to 0 to fully restore the old "regime weak = nothing enters" behavior.
# group 332: the market-regime gate (Gate 3: "regime WEAK -> no BUY") is REMOVED by default. A weak Nifty no longer blocks or
# down-sizes any entry; stock-level checks (R:R, drift, VWAP, risk engine, cash) still apply. The regime score is still recorded
# for the dashboard. ENTRY_REGIME_GATE_ENABLED=true restores the old gate (with the override below).
ENTRY_REGIME_GATE_ENABLED           = ((os.getenv("ENTRY_REGIME_GATE_ENABLED") or "").strip() or "false").lower() == "true"
# 2026-10-23 / E273 round 7: rules that switch by market regime (entry_engine/regime_rules.py). live (default) | off. LIVE = a SOFT PENALTY: a candidate that passes the
# live floors but misses the stricter weak-market floors is sized down in proportion to the miss (REGIME_RULES_FULL_DEPTH = the miss, as a fraction of the floor, that
# takes the full cut) and is refused only when it misses by REGIME_RULES_SKIP_DEPTH or more. There is no log or record-only mode; any other value reads as live.
REGIME_RULES_MODE = (lambda v: "off" if v == "off" else "live")((os.getenv("REGIME_RULES_MODE") or "live").strip().lower())
REGIME_RULES_FULL_DEPTH = env_float_safe("REGIME_RULES_FULL_DEPTH", 0.20, lo=0, hi=1)
REGIME_RULES_SKIP_DEPTH = env_float_safe("REGIME_RULES_SKIP_DEPTH", 0.60, lo=0, hi=1)
REGIME_RULES_STRONG_SCORE = env_float_safe("REGIME_RULES_STRONG_SCORE", 60)   # market score at / above which the regime reads "strong"
REGIME_RULES_TABLE_JSON = (os.getenv("REGIME_RULES_TABLE_JSON") or "").strip()                       # optional override, e.g. {"weak":{"min_rr":3,"min_conviction":70}}
ENTRY_REGIME_OVERRIDE_TOP_N         = env_int_safe("ENTRY_REGIME_OVERRIDE_TOP_N", 1, lo=0)
ENTRY_REGIME_OVERRIDE_RISK_SCALE    = env_float_safe("ENTRY_REGIME_OVERRIDE_RISK_SCALE", 0.5, lo=0, hi=1)
ENTRY_MIN_REWARD_RISK               = env_float_safe("ENTRY_MIN_REWARD_RISK", 2.0, lo=0)  # LAST_REVIEWED: 2026-10-04
CANDIDATE_MIN_CONVICTION            = env_float_safe("CANDIDATE_MIN_CONVICTION", 55) # LAST_REVIEWED: 2026-10-04
CANDIDATE_MIN_BULLISH_TF            = env_int_safe("CANDIDATE_MIN_BULLISH_TF", 4, lo=0)   # LAST_REVIEWED: 2026-10-04
CANDIDATE_DOWNTREND_6M_PCT          = env_float_safe("CANDIDATE_DOWNTREND_6M_PCT", -10.0) # LAST_REVIEWED: 2026-10-04
CANDIDATE_OVEREXTENDED_52W_TOP_PCT  = env_float_safe("CANDIDATE_OVEREXTENDED_52W_TOP_PCT", 12.0, lo=0) # LAST_REVIEWED: 2026-10-04

# ── Volume-shock quality gate (2026-09-11 fix) ─────────────────────────────
# User-reported bug: the volume-shock track (candidate_engine._refresh_
# volume_shock_candidates) added EVERY symbol that cleared the pure price/
# volume breakout check (_volume_shock_analysis) straight onto the
# watchlist — no fundamental or technical quality check at all, so a stock
# with terrible fundamentals or a broken technical picture got the same
# watchlist slot as a genuinely tradeable one, and the watchlist ended up
# both noisy and full of low-quality names.
#
# See candidate_engine/candidates.py's _quality_gate_fund_tech() for the
# actual gate logic. Two parts:
#   1. Absolute "not bad" floor on fundamental_score/technical_score (each
#      0-100, from analysis-intelligence-service) — deliberately low, this
#      is a "not bad" bar, not a "great stock" bar.
#   2. Sector-relative floor: a stock must not sit at the bottom of ITS
#      OWN sector's candidates this cycle (not the whole market) — see
#      VOLUME_SHOCK_SECTOR_MIN_PEERS/PCTL_FLOOR below. Skipped when a
#      sector doesn't have enough same-cycle peers to make "adaptive"
#      meaningful; the absolute floors still apply either way.
VOLUME_SHOCK_QUALITY_GATE_ENABLED   = ((os.getenv("VOLUME_SHOCK_QUALITY_GATE_ENABLED") or "").strip() or "true").lower() == "true"
VOLUME_SHOCK_FUND_ABS_FLOOR         = env_float_safe("VOLUME_SHOCK_FUND_ABS_FLOOR", 25, lo=0)
VOLUME_SHOCK_TECH_ABS_FLOOR         = env_float_safe("VOLUME_SHOCK_TECH_ABS_FLOOR", 25, lo=0)
VOLUME_SHOCK_SECTOR_MIN_PEERS       = env_int_safe("VOLUME_SHOCK_SECTOR_MIN_PEERS", 3, lo=0)
VOLUME_SHOCK_SECTOR_PCTL_FLOOR      = env_float_safe("VOLUME_SHOCK_SECTOR_PCTL_FLOOR", 30, lo=0)
# 2026-09-18 audit fix #3: the sector-relative check above compares a
# candidate only against THIS CYCLE's other same-sector candidates — often
# just 1-3 names — so the same stock can pass or fail purely because of
# which other names happened to be candidates that specific cycle, not
# because anything about the stock itself changed. This does NOT replace
# the cycle-scoped comparison (a historical-peer version was deliberately
# rejected before as too strict for this "not bad" gate — see
# _quality_gate_fund_tech's docstring); it widens the sample by also
# remembering recent cycles' peer quality scores per sector (in-memory,
# process-local — see candidate_engine/candidates.py's
# _sector_peer_history) and merging them in alongside this cycle's peers
# before the percentile check, so the comparison window is less sensitive
# to which handful of names happened to show up this one cycle.
VOLUME_SHOCK_SECTOR_HISTORY_MAX_AGE_MINUTES = env_int_safe("VOLUME_SHOCK_SECTOR_HISTORY_MAX_AGE_MINUTES", 180, lo=0)
VOLUME_SHOCK_SECTOR_HISTORY_MAX_SAMPLES     = env_int_safe("VOLUME_SHOCK_SECTOR_HISTORY_MAX_SAMPLES", 40, lo=0)
# Bound on how many symbols get fund/technical HTTP lookups per cycle —
# analysis-intelligence-service calls are the most expensive step in this
# gate; cap so a huge volume-shock universe day can't turn one cycle into
# hundreds of extra outbound calls. Candidates beyond this cap are still
# subject to the underlying price/volume checks, just not the quality gate
# — same "don't silently guess" spirit as the rest of this module, applied
# to cost control rather than a trading decision.
# group 214 (A6): VOLUME_SHOCK_QUALITY_FAIL_CLOSED (read in candidate_engine/candidates.py, default on; 0/false/no/off = old
# behaviour). A candidate inside the scored batch whose fundamental AND technical lookups both failed is skipped this
# cycle instead of passing unchecked. Candidates beyond the cap above stay ungated, as documented.
VOLUME_SHOCK_QUALITY_GATE_MAX_SYMBOLS = env_int_safe("VOLUME_SHOCK_QUALITY_GATE_MAX_SYMBOLS", 40, lo=0)

# ── Market-cap filter (2026-09-11 addition) ────────────────────────────────
# User request: "on volume stock pick... add only those which is fundamental
# and technically ok" was missing a market-cap floor entirely — a stock
# could clear the fund/tech quality gate above on pure score despite being
# a micro/nano-cap with essentially no institutional participation, wide
# spreads, and easy price manipulation on light volume.
#
# Tier bands below are approximate INR-crore buckets in common retail/
# analyst use, NOT SEBI's exact rank-based percentile cutoffs (SEBI defines
# large-cap as NSE/BSE rank 1-100 by full market cap, mid-cap 101-250,
# small-cap 251+ — cumulative full-universe ranking, re-set every 6 months,
# which this service doesn't compute). Good enough for a practical filter;
# override via env if your own scan universe skews differently.
MARKET_CAP_LARGE_CR = env_float_safe("MARKET_CAP_LARGE_CR", 20000, lo=0)
MARKET_CAP_MID_CR   = env_float_safe("MARKET_CAP_MID_CR", 5000, lo=0)
MARKET_CAP_SMALL_CR = env_float_safe("MARKET_CAP_SMALL_CR", 500, lo=0)
# Absolute floor — enforced regardless of regime/adaptive tilt (see
# adaptive_market_params.adaptive_min_market_cap_cr). This is a structural
# liquidity/manipulation-risk floor, same category as RISK_MIN_STOCK_PRICE
# in risk_engine/engine.py, not a tactical call — sub-₹500cr names have the
# thinnest institutional coverage and are most exposed to pump-and-dump/
# operator activity on NSE.
MIN_MARKET_CAP_CR_ABSOLUTE_FLOOR = env_float_safe("CANDIDATE_MIN_MARKET_CAP_CR_ABSOLUTE_FLOOR", 200, lo=0)
# Static fallback (used until adaptive_market_params has 30 distinct days
# of self-recorded history, or if it errors) and base value the regime tilt
# is applied around.
#
# 2026-09-11 CALIBRATION NOTE: this sandbox has no access to NSE/Dhan
# historical data APIs to run an actual 6-month backtest (network egress
# here is restricted to pypi/npm/github, confirmed while building this) —
# so this starting value is grounded in verified CURRENT published market
# data, not a from-scratch backtest:
#   - Nifty 50 ~23,200-23,300 (11-Sep-2026), a 3-month low, -13.67% YTD
#     price return through 9-Sep-2026 (independent tracker estimate) —
#     WORSE than the -7% 6m figure this file's own Aug-28 header used, i.e.
#     the correction that was already being defended against has deepened.
#   - India VIX ~11.5-11.9 (11-Sep-2026) vs its own 52-week range of
#     8.72-28.91 — LOW/calm, far from its own high. Options-market fear is
#     NOT elevated despite the index being weak: a grinding decline, not a
#     panic/capitulation event.
#   - NSE 500 breadth: 274/500 stocks above their 200-day SMA (early-Sep
#     reading), down from 301 the prior month — deteriorating but still a
#     majority-positive breadth, not a collapse.
# Net read: a real but orderly correction, not a volatility spike. That
# combination argues for a MODERATE tilt toward higher-quality/larger names
# (raise the floor somewhat from the absolute ₹500cr minimum) rather than
# either ignoring the correction or applying full panic-regime defensiveness
# a VIX spike would call for. ₹1,500cr as the static base reflects that
# middle ground — comfortably past micro-cap risk, still well below
# large-cap, leaving room for the midcap/smallcap outperformance this
# file's own Aug-28 header already documented (Midcap100 +12.88% 1Y vs
# Nifty -1.08% at the time) once the adaptive tilt below loosens it back
# down in a stronger reading.
MIN_MARKET_CAP_CR_STATIC = env_float_safe("CANDIDATE_MIN_MARKET_CAP_CR", 600, lo=0)

# ── Adaptive threshold engine configuration ───────────────────────────────────
# Controls how adaptive_thresholds.py computes the live regime gate.
ADAPTIVE_HISTORY_DAYS      = env_int_safe("ADAPTIVE_HISTORY_DAYS", 90, lo=0)
ADAPTIVE_MIN_HISTORY_DAYS  = env_int_safe("ADAPTIVE_MIN_HISTORY_DAYS", 30, lo=0)
ADAPTIVE_PERCENTILE        = env_float_safe("ADAPTIVE_PERCENTILE", 20.0, lo=0, hi=100)
ADAPTIVE_STALE_THRESHOLD_DAYS = env_int_safe("ADAPTIVE_STALE_THRESHOLD_DAYS", 30, lo=0)

# ── Shared Dhan account-wide order-rate budget (session 7 audit finding —
# shared with position-stocks-service via the same Dhan account and the
# same physical DB; see execution/shared_order_budget.py) ────────────────────
SHARED_DAILY_ORDER_BUDGET = env_int_safe("SHARED_DAILY_ORDER_BUDGET", 5000, lo=0)
# group 448: when the shared order budget / symbol lock cannot reach the DB, refuse the new BUY (true, default) instead of allowing it (false = old behaviour).
SHARED_GATES_FAIL_CLOSED = ((os.getenv("SHARED_GATES_FAIL_CLOSED") or "true").strip().lower() not in ("0", "false", "no", "off"))

# ── Cross-service capital split (session52 fix) ───────────────────────────────
# This service and position-stocks-service share ONE real Dhan account.
# position-stocks-service has always enforced its own half in software
# (capital/ledger.py: SCALP_POOL_CAPITAL_SHARE_PCT, default 50.0) — but until
# now nothing on THIS side ever reserved the matching half, so equity_sync.py
# sized every REAL trade off the account's FULL, uncapped Dhan balance.
# Confirmed live (2026-09-16): this service held ~93.5% of total shared
# account equity across 9 open positions, leaving position-stocks-service's
# ledger starved down to a ₹52 allocation (it only ever gets 50% of whatever
# cash THIS service hasn't already grabbed).
#
# CAPITAL_SHARE_PCT is this service's own half of the shared account. It is
# a separate env var from position-stocks-service's SCALP_POOL_CAPITAL_
# SHARE_PCT (the two services don't share Python config) — if you change
# one, change the other to match so they keep summing to (at most) 100.
# See execution/equity_sync.py (caps cash_available/current_equity) and
# risk_engine/engine.py's new "capital_share_cap" check (caps this
# service's TOTAL exposure — cash + open positions — not just new cash).
CAPITAL_SHARE_PCT = env_float_safe("REAL_TRADE_CAPITAL_SHARE_PCT", 50.0, lo=0, hi=100)
# E286 round 217: Real Trade may use the part of Position Stocks' half that is idle (execution/capital_lend.py). CAPITAL_LEND_MODE live (default) | off (the fixed 50 % cash and exposure caps).
# CAPITAL_LEND_RESERVE_FRAC = the share of the peer's idle allowance that stays free for it (default 0.5; 1 = all of it stays reserved, 0 = none; CAPITAL_LEND_MODE=off is the exact old fixed split). The peer's exposure must have been
# published within CAPITAL_LEND_PEER_MAX_AGE_S (default 900 s), otherwise the fixed share applies.
CAPITAL_LEND_MODE = (os.getenv("CAPITAL_LEND_MODE") or "live").strip().lower()
if CAPITAL_LEND_MODE not in ("live", "off"):
    CAPITAL_LEND_MODE = "off"                                                # a typo must not switch it on
CAPITAL_LEND_RESERVE_FRAC = min(1.0, max(0.0, _og_float("CAPITAL_LEND_RESERVE_FRAC", 0.5)))
CAPITAL_LEND_PEER_MAX_AGE_S = max(60.0, _og_float("CAPITAL_LEND_PEER_MAX_AGE_S", 900.0))
# Round 242: the one Dhan account is split between THREE services (Real Trade, Position Stocks, F&O): 25 % each fixed, the last 25 % to the one with the best net return (capital_board.py).
# CAPITAL_ALLOC_MODE: off (nothing written or read) | shadow (default: the board is written and shown, nothing about sizing changes) | live (Real Trade and Position Stocks use their board
# percentage instead of the fixed 50 %). Real Trade DECIDES the board (it owns the Dhan balance); the other two services only publish their figures and read it back.
CAPITAL_ALLOC_MODE = (os.getenv("CAPITAL_ALLOC_MODE") or "shadow").strip().lower()
if CAPITAL_ALLOC_MODE not in ("off", "shadow", "live"):
    CAPITAL_ALLOC_MODE = "off"                                               # a typo must not switch it on
CAPITAL_ALLOC_DIR = (os.getenv("CAPITAL_ALLOC_DIR") or "/data/shared").strip()
CAPITAL_ALLOC_WINDOW_DAYS = int(max(5, min(180, _og_float("CAPITAL_ALLOC_WINDOW_DAYS", 30.0))))   # the days of net P&L that decide the bonus
CAPITAL_ALLOC_MIN_TRADES = int(max(1, _og_float("CAPITAL_ALLOC_MIN_TRADES", 20.0)))               # closed trades a service needs in the window to be eligible for the bonus
CAPITAL_ALLOC_BASE_PCT = min(33.3, max(0.0, _og_float("CAPITAL_ALLOC_BASE_PCT", 25.0)))            # fixed share per service (3 x this is fixed, the rest is the bonus)
CAPITAL_ALLOC_BONUS_MODE = (os.getenv("CAPITAL_ALLOC_BONUS_MODE") or "proportional").strip().lower()   # proportional (by score) | winner (all to the best)
if CAPITAL_ALLOC_BONUS_MODE not in ("proportional", "winner"):
    CAPITAL_ALLOC_BONUS_MODE = "proportional"
CAPITAL_ALLOC_MAX_PCT = min(100.0, max(34.0, _og_float("CAPITAL_ALLOC_MAX_PCT", 50.0)))            # one service never above this (unless it is the only active one)
CAPITAL_ALLOC_MAX_STEP_PCT = min(100.0, max(1.0, _og_float("CAPITAL_ALLOC_MAX_STEP_PCT", 10.0)))   # a share moves at most this many points per daily rebalance
CAPITAL_ALLOC_MAX_AGE_S = max(300.0, _og_float("CAPITAL_ALLOC_MAX_AGE_S", 21600.0))                # a board older than this is ignored (the fixed share applies)

# ── Transaction-cost model (2026-09-18 — user audit finding) ─────────────────
# Codebase audit found ZERO awareness of brokerage/STT/exchange charges/GST/
# stamp duty anywhere in entry_engine or risk_engine — a candidate's
# theoretical edge (target_pct * position_value) was never compared against
# what it actually costs to round-trip the position. Combined with 1%-of-
# equity risk sizing on ATR stops, this routinely produced 1-2 share
# positions on ₹800-1500 stocks, where fixed/percentage transaction costs are
# a much larger fraction of trade value than on a bigger position — very
# plausibly the real reason for "breakeven or small loss" outcomes despite a
# backtested edge. See cost_model.py for the actual estimate function.
#
# Rates below are standard NSE-equity levies as of 2026 for a discount
# broker (Dhan): STT/exchange-txn/SEBI/GST rates are fixed by law/exchange,
# not broker-specific, so these are accurate regardless of plan; BROKERAGE_*
# defaults assume Dhan's ₹0 discount-brokerage plans (both CNC delivery and
# intraday) — correct this env var if that ever changes. All estimates are
# deliberately conservative/approximate — verify against a real Dhan
# contract note periodically and adjust via env vars, no code change needed.
COST_MODEL_ENABLED = ((os.getenv("COST_MODEL_ENABLED") or "").strip() or "true").lower() == "true"

# Brokerage: flat ₹ per executed leg (BUY and SELL each count as one leg).
# Dhan's discount plans are ₹0 for both CNC and intraday as of 2026 — set
# BROKERAGE_PER_ORDER if that ever changes for this account.
BROKERAGE_PER_ORDER = env_float_safe("BROKERAGE_PER_ORDER", 0.0, lo=0)

# STT (Securities Transaction Tax) — statutory, not broker-specific.
# Delivery (CNC): charged on BOTH legs. Intraday: SELL leg only.
STT_DELIVERY_PCT_PER_LEG   = env_float_safe("STT_DELIVERY_PCT_PER_LEG", 0.10, lo=0)
STT_INTRADAY_SELL_PCT      = env_float_safe("STT_INTRADAY_SELL_PCT", 0.025, lo=0)

# Exchange transaction charges + IPFT levy + SEBI turnover fee — both legs, both product types.
# 2026-10-08 (group 262): Dhan's published rate card (dhan.co/pricing) bills NSE equity at 0.0030699 % = the 0.00297 %
# exchange transaction charge (since 1 Oct 2024) + 0.0001 % IPFT. This file used 0.00325 and the dashboards 0.00345.
EXCHANGE_TXN_PCT   = env_float_safe("EXCHANGE_TXN_PCT", 0.00297, lo=0)
IPFT_PCT           = env_float_safe("IPFT_PCT", 0.0001, lo=0)
SEBI_TURNOVER_PCT  = env_float_safe("SEBI_TURNOVER_PCT", 0.0001, lo=0)

# GST — 18 % on (brokerage + exchange txn + IPFT + SEBI fee), both legs. NOT on STT, stamp duty or the DP charge's base.
GST_PCT = env_float_safe("GST_PCT", 18.0, lo=0, hi=100)

# Stamp duty — BUY leg only. Delivery rate is higher than intraday.
STAMP_DUTY_BUY_PCT_DELIVERY = env_float_safe("STAMP_DUTY_BUY_PCT_DELIVERY", 0.015, lo=0)
STAMP_DUTY_BUY_PCT_INTRADAY = env_float_safe("STAMP_DUTY_BUY_PCT_INTRADAY", 0.003, lo=0)

# DP (Depository Participant) charge — flat ₹ + GST, per scrip per day, ONLY
# when actual T+1-settled demat holdings are sold (a genuine multi-day CNC
# hold, not a same-day round trip — see exit_engine's same-day INTRADAY
# product-type logic, which never touches real holdings). Applied by
# cost_model.py only when the caller explicitly says the sell is a real
# delivery sell of a previously-settled holding.
# group 262: Dhan's published DP charge is Rs 12.50 per instruction per ISIN + GST (= Rs 14.75). cost_model used 15.0 and
# the dashboards a hard-coded 13.5 with no GST; this is now the single source for the cost gate AND the charges report.
DP_CHARGE_FLAT = env_float_safe("DP_CHARGE_FLAT", 12.5, lo=0)

# ── Cumulative brokerage report (2026-10-08, group 258) ─────────────────────
# charges_ledger.py sums brokerage over every filled order in trade_orders/trade_fills (never purged) using the
# same rate card as the dashboard Charges tab: INTRADAY/MIS = lower of Rs 20 and 0.03% per executed order,
# CNC delivery = Rs 0. MEASUREMENT ONLY: it does not feed any gate (BROKERAGE_PER_ORDER above, default 0, still
# drives cost_model.py). Set both CHARGES_* to 0 if your Dhan contract note shows no intraday brokerage.
CHARGES_BROKERAGE_PCT = env_float_safe("CHARGES_BROKERAGE_PCT", 0.03, lo=0)
CHARGES_BROKERAGE_CAP_RS = env_float_safe("CHARGES_BROKERAGE_CAP_RS", 20.0, lo=0)
CHARGES_DELIVERY_BROKERAGE_RS = env_float_safe("CHARGES_DELIVERY_BROKERAGE_RS", 0.0, lo=0)

# Entry-time cost gate (see entry_engine/entry.py's Gate 5.6):
#   1. Position value must clear MIN_TRADE_VALUE — below this, fixed/
#      percentage costs dominate any realistic edge.
#   2. Expected edge in ₹ (qty * entry_price * target_pct) must clear the
#      estimated round-trip cost by at least MIN_EDGE_TO_COST_RATIO — a
#      trade whose entire theoretical profit is 1.2x its own transaction
#      cost is not a real edge once execution slippage is added.
# 2026-09-21 fix (session79): was 3000.0. On a ~₹11K account that floor
# forced every position to be 27%+ of equity, which then collided head-on
# with the 25% position-concentration cap (risk_engine/engine.py) — the
# two gates rejected almost everything between them. User explicitly asked
# for "no min trade value... if needed set one like 10 or 20 rs", so this
# is now just a sanity floor against near-zero, cost-dominated orders, not
# a sizing constraint.
MIN_TRADE_VALUE          = env_float_safe("MIN_TRADE_VALUE", 20.0, lo=0)
MIN_EDGE_TO_COST_RATIO   = env_float_safe("MIN_EDGE_TO_COST_RATIO", 3.0)
# E285 round 153 (plan item 6): Gate 5.6 compared the edge IF THE FULL TARGET IS HIT with the round-trip cost, but a target is hit in about 1 trade of 3
# (real win rate 33-41%, break-even at 1:2 is 33%). The edge is now weighted by this win chance before it is compared with MIN_EDGE_TO_COST_RATIO x cost
# (0.40 x full edge >= 3 x cost, i.e. the full target must clear 7.5x the charges). 1.0 = the old full-target comparison. Blank / junk / out of (0, 1] = 0.40.
def _cost_gate_win_prob() -> float:
    try:
        v = float(((os.getenv("COST_GATE_WIN_PROB") or "").strip() or "0.40"))
        return v if 0.0 < v <= 1.0 else 0.40
    except ValueError:
        return 0.40


COST_GATE_WIN_PROB = _cost_gate_win_prob()
# E285 round 153: charges scale with trade value, so the ratio above is nearly the same at every size (about 5.6x for a 1.5 % target) and cannot refuse a tiny order.
# This floor is in rupees: win-chance-weighted gain MINUS estimated charges must reach it (1 share of a Rs 300 stock at a 1.5 % target = Rs 1.5, refused;
# 2 shares of a Rs 500 stock = Rs 5, passes). 0 = off. Blank / junk / negative = 3.0.
def _min_net_edge_rs() -> float:
    try:
        v = float(((os.getenv("MIN_NET_EDGE_RS") or "").strip() or "3.0"))
        return v if v >= 0.0 else 3.0
    except ValueError:
        return 3.0


MIN_NET_EDGE_RS = _min_net_edge_rs()

# 2026-09-21 NEW (session79): flat rupee ceiling on a single trade's
# position value (entry_price × final_qty), separate from and in addition
# to risk_engine's existing MAX_POSITION_CONCENTRATION_PCT (a %-of-equity
# cap). User explicitly asked for a flat ₹3,000 max per trade. Admin-
# editable per-mode via TradeRiskConfig.max_trade_value (POST /risk-config,
# field "max_trade_value") — None on that row falls back to this default,
# same NULL-means-"use config default" pattern as MIN_TRADE_VALUE above.
# Enforced in risk_engine/engine.py (§5c-ii), which downsizes qty to fit
# under the cap the same way the concentration cap does, rather than
# rejecting outright.
# group 264 (2026-10-09): entry product routing + same-day re-entry guard (see entry_product.py). ENTRY_PRODUCT_MODE=cnc
# restores the old always-CNC behaviour without a code change.
# DEFAULT IS "cnc" (group 266): the Dhan contract note of 07-Oct-2026 showed a same-day CNC round trip is charged at
# intraday rates anyway, so routing to MIS saves nothing on STT / brokerage / stamp; it only helps when a CNC exit would
# otherwise be carried overnight (DP + delivery STT). Set "auto" to route same-day-exit entries to MIS.
ENTRY_PRODUCT_MODE       = ((os.getenv("ENTRY_PRODUCT_MODE") or "").strip() or "cnc").lower()
ENTRY_MIS_LAST_TIME_IST  = ((os.getenv("ENTRY_MIS_LAST_TIME_IST") or "").strip() or "14:45")
# After a position in a symbol was fully closed today, a fresh BUY of the same symbol the same day is blocked
# (churn pays a second round of STT/stamp + exchange charges). Stop-loss exits are unaffected. false = old behaviour.
# Exit-side DP guard: a profit-TARGET partial sale of a CARRIED CNC holding (bought on an earlier day, so the sale pays the
# flat DP fee) is skipped while its gross gain is under EXIT_DP_MIN_GAIN_RATIO x the sell-leg cost (STT + DP + ...).
# The stop is raised to breakeven instead so the winner is still protected. Stops / emergency / time exits are never held back.
EXIT_DP_GUARD_ENABLED    = ((os.getenv("EXIT_DP_GUARD_ENABLED") or "").strip() or "true").lower() == "true"
EXIT_DP_MIN_GAIN_RATIO   = env_float_safe("EXIT_DP_MIN_GAIN_RATIO", 3.0, lo=0)
# E214: a profit-TARGET partial sale is not sent on an old price. When the priority price lane cannot price a held symbol it serves the
# last good tick up to FEED_PRIORITY_STALE_FALLBACK_S (90 s) old, tagged source "stale_last_good(...)". Stops, emergency exits and the time
# stop still act on such a tick (a late stop beats none); only the optional target partial waits for a tick at most EXIT_TARGET_MAX_TICK_AGE_S
# old. false = old behaviour (any tick can fire the partial).
EXIT_TARGET_STALE_GUARD_ENABLED = ((os.getenv("EXIT_TARGET_STALE_GUARD_ENABLED") or "").strip() or "true").lower() == "true"
EXIT_TARGET_MAX_TICK_AGE_S      = env_float_safe("EXIT_TARGET_MAX_TICK_AGE_S", 30, lo=0)
REENTRY_SAME_DAY_BLOCK   = ((os.getenv("REENTRY_SAME_DAY_BLOCK") or "").strip() or "true").lower() == "true"
def _bs_float_early(name, default):
    """Blank-safe float env read usable before the later helpers of this file are defined (a bad value gives the default, never an import error)."""
    try:
        v = float(((os.getenv(name) or "").strip() or str(default)))
    except (TypeError, ValueError):
        return float(default)
    return float(default) if v != v else v


MAX_TRADE_VALUE          = env_float_safe("MAX_TRADE_VALUE", 3000.0, lo=0)

# ---- E266 (2026-10-30): conviction-based trade size (entry_engine/conviction_sizing.py, entry_engine/conviction_size.py, risk_engine/engine.py) -------------------
# Before: the two rupee caps of risk_engine (MAX_TRADE_VALUE Rs 3,000 and the 25 % single-position concentration cap, ~Rs 1,750 of a ~Rs 7,000 share) fixed the size of
# every entry whatever the setup, so a clean setup that hit its target paid a few rupees while most of the share sat idle. Now each entry gets an internal 0-100
# conviction score (the candidate's own conviction, Market Board conviction, reward:risk, regime strength vs its gate, entry freshness) and a size multiple that MOVES
# BOTH RUPEE CAPS: score <= CONVICTION_SCORE_LOW -> CONVICTION_MIN_MULT (a doubtful trade is small), CONVICTION_SCORE_MID -> 1.0 (the old caps; an all-unknown score is
# exactly 50), >= CONVICTION_SCORE_HIGH -> CONVICTION_MAX_MULT. An upsized position never takes more than CONVICTION_MAX_POSITION_PCT % of this service's equity, and
# the per-trade RISK cap (risk % x equity at the trade's own stop), the capital-share cap (50 % of the account), the cash check, the portfolio risk cap, the daily-loss
# caps and the loss-streak brake all still apply on top. An upsize is HELD at 1.0 on a losing day (CONVICTION_NO_UPSIZE_ON_LOSS_DAY), in a regime override, and while a
# VIX / calendar / opening-window size-down is in force (those scale the share count BEFORE the rupee caps, so they would not bite on an upsized cap).
# CONVICTION_SIZING_ENABLED=false = the old fixed caps exactly.
CONVICTION_SIZING_ENABLED = ((os.getenv("CONVICTION_SIZING_ENABLED") or "").strip() or "true").lower() in ("1", "true", "yes", "on")
CONVICTION_SCORE_LOW = _bs_float_early("CONVICTION_SCORE_LOW", 35.0)
CONVICTION_SCORE_MID = _bs_float_early("CONVICTION_SCORE_MID", 50.0)
CONVICTION_SCORE_HIGH = _bs_float_early("CONVICTION_SCORE_HIGH", 80.0)
CONVICTION_MIN_MULT = min(1.0, max(0.1, _bs_float_early("CONVICTION_MIN_MULT", 0.5)))
CONVICTION_MAX_MULT = min(5.0, max(1.0, _bs_float_early("CONVICTION_MAX_MULT", 3.0)))
CONVICTION_MAX_POSITION_PCT = min(100.0, max(0.0, _bs_float_early("CONVICTION_MAX_POSITION_PCT", 50.0)))
CONVICTION_NO_UPSIZE_ON_LOSS_DAY = ((os.getenv("CONVICTION_NO_UPSIZE_ON_LOSS_DAY") or "").strip() or "true").lower() in ("1", "true", "yes", "on")

# group 481 (2026-10-21): evidence-gated size ladder (entry_engine/size_ladder.py). The per-trade cap above grows by SIZE_LADDER_STEP_PCT per level, but
# only while the stored daily NET P&L (after charges) earns it: level 1 after SIZE_LADDER_MIN_DAYS captured trading days, level 2 after twice that, each with a
# positive total and at least SIZE_LADDER_MIN_POSITIVE_DAYS_PCT % positive days; the newest SIZE_LADDER_BRAKE_DAYS days summing below 0 drops it to level 0.
# With today's results it stays at level 0 (no change). REAL only. SIZE_LADDER_ENABLED=false (or SIZE_LADDER_MAX_LEVEL=0) = the plain cap.
SIZE_LADDER_ENABLED = ((os.getenv("SIZE_LADDER_ENABLED") or "").strip() or "true").lower() == "true"
SIZE_LADDER_STEP_PCT = env_float_safe("SIZE_LADDER_STEP_PCT", 25.0, lo=0)
SIZE_LADDER_MAX_LEVEL = env_int_safe("SIZE_LADDER_MAX_LEVEL", 2, lo=0)
SIZE_LADDER_MIN_DAYS = env_int_safe("SIZE_LADDER_MIN_DAYS", 10, lo=0)
SIZE_LADDER_MIN_POSITIVE_DAYS_PCT = env_float_safe("SIZE_LADDER_MIN_POSITIVE_DAYS_PCT", 60.0, lo=0, hi=100)
SIZE_LADDER_BRAKE_DAYS = env_int_safe("SIZE_LADDER_BRAKE_DAYS", 3, lo=0)

# ── Selective overnight hold (2026-09-18 — user audit finding) ───────────────
# _eod_squareoff (execution/auto_pilot.py) used to flatten EVERY open
# position at EOD_SQUAREOFF_TIME_IST, unconditionally — including positions
# candidate_engine had already tagged high_conviction/upper_circuit with a
# backtested Day+1 continuation edge (55.7%/69.7% win rate) and time_stop_
# hint="EOD+1". That field was computed every cycle and never read anywhere
# — the position got force-sold same-day regardless, before the edge it was
# scored on ever had a chance to play out. This lets a NARROW, capped subset
# of positions skip the square-off instead of the previous all-or-nothing
# behavior. Everything else (base VOLUME_SHOCK tier, anything not currently
# profitable, anything already extended near the day's high) still squares
# off exactly as before — this does not change behavior for the bulk of
# positions, only for the specific cases the pipeline already has strong
# evidence for.
# group 470 (2026-10-20): default is now FALSE. 20 Oct review of 196 REAL trades: the 85 one-day holds paid Rs16.8 charges each against Rs2.0 for
# same-day trades, and the hold test shows one-day holds 2.3 points worse than same-day. OVERNIGHT_HOLD_ENABLED=true (and the Real Money
# Calibration page switch) brings the selective carry back.
OVERNIGHT_HOLD_ENABLED = ((os.getenv("OVERNIGHT_HOLD_ENABLED") or "").strip() or "false").lower() == "true"

# Only these entry decision labels are eligible — deliberately excludes the
# base "VOLUME_SHOCK" tier (48.1% backtested win rate, +0.66% mean — too
# thin an edge to justify overnight gap risk) and plain "BUY NOW"/"PREPARE
# TO BUY" (no Day+1 continuation backtest attached at all).
OVERNIGHT_HOLD_ELIGIBLE_LABELS = {
    s.strip().upper() for s in os.getenv(
        "OVERNIGHT_HOLD_ELIGIBLE_LABELS",
        "VOLUME_SHOCK_UPPER_CIRCUIT,VOLUME_SHOCK_HIGH_CONVICTION",
    ).split(",") if s.strip()
}

# Must be at/above breakeven right now — never hold a currently-losing
# position overnight on the strength of a tier-level backtest statistic.
OVERNIGHT_HOLD_REQUIRE_PROFITABLE = ((os.getenv("OVERNIGHT_HOLD_REQUIRE_PROFITABLE") or "").strip() or "true").lower() == "true"

# Skip the hold if price is already this far into today's range (near the
# high) — mirrors entry_engine's own _range_adjusted_stop_target near_high
# logic (rpos >= 0.80): a position that's already run to the top of its
# day's range is more likely exhausted than mid-breakout.
OVERNIGHT_HOLD_MAX_RANGE_POS = env_float_safe("OVERNIGHT_HOLD_MAX_RANGE_POS", 0.80, lo=0, hi=1)

# Total value held overnight across ALL kept positions cannot exceed this %
# of equity, regardless of how many individually qualify — caps aggregate
# gap-risk exposure. When more positions qualify than the cap allows, the
# highest-conviction ones are kept first and the rest are squared off as
# usual (see execution/auto_pilot.py's _select_overnight_holds).
OVERNIGHT_HOLD_MAX_EXPOSURE_PCT = env_float_safe("OVERNIGHT_HOLD_MAX_EXPOSURE_PCT", 40.0, lo=0, hi=100)

# 2026-09-19 (audit finding, fixed): the exposure cap above bounds TOTAL
# overnight value but does nothing to stop that value concentrating into
# a handful of correlated names — positions are ranked purely by
# conviction, so 3-4 momentum names from the same sector could all be
# held overnight together, which is exactly when gap risk is correlated
# (a sector-wide open, not an idiosyncratic one, hits all of them at
# once). No sector data is reliably available on TradePosition without
# an extra live fundamental-service call at the worst possible time
# (15:00 IST, latency-sensitive), so this uses two cheaper, robust
# proxies instead: a hard cap on how many distinct symbols can be held
# overnight, and a cap on how much of equity any ONE symbol can occupy
# overnight — both enforced in execution/auto_pilot.py's
# _select_overnight_holds alongside the aggregate % cap above.
OVERNIGHT_HOLD_MAX_POSITIONS = env_int_safe("OVERNIGHT_HOLD_MAX_POSITIONS", 3, lo=0)
OVERNIGHT_HOLD_MAX_SINGLE_SYMBOL_PCT = env_float_safe("OVERNIGHT_HOLD_MAX_SINGLE_SYMBOL_PCT", 15.0, lo=0, hi=100)
# 2026-09-20 (audit fix — sector/correlation diversification): session72's
# MAX_POSITIONS/MAX_SINGLE_SYMBOL_PCT caps bound how MANY names and how much
# of ANY ONE name can be held overnight, but say nothing about whether those
# names are actually diversified — three of session72's own 3-position cap
# could still all be, say, IT names, concentrating gap risk in one overnight
# catalyst (a US tech selloff, a sector-wide regulatory headline) instead of
# spreading it. This caps how many overnight holds may share the same KNOWN
# NSE sector (market_context/sector_signal.py's NSE_SECTOR_MAP — the same
# map already used for the overnight US-sector signal, deliberately partial
# per that module's own documented caveat). A symbol with NO recognized
# sector is never compared against another for this specific check (there's
# nothing to compare — see _select_overnight_holds for how this degrades
# honestly rather than either blocking everything on missing data or
# silently skipping the check).
OVERNIGHT_HOLD_MAX_PER_SECTOR = env_int_safe("OVERNIGHT_HOLD_MAX_PER_SECTOR", 1, lo=0)

# 2026-09-19 (audit finding, fixed): OVERNIGHT_HOLD_REQUIRE_PROFITABLE
# above only checked raw LTP >= avg_entry_price — a position sitting at
# exact breakeven on price is still a NET LOSER once brokerage/STT/GST/
# stamp duty are included, which is inconsistent with cost_model.py's
# entry-time edge-vs-cost gate (entry_engine/entry.py Gate 5.6) elsewhere
# in this same pipeline. When true, the overnight-hold profitability
# check requires unrealized gross P&L to exceed the estimated round-trip
# cost of exiting now, not just to be >= 0. Kept togglable in case the
# stricter bar ever needs to be relaxed for testing.
OVERNIGHT_HOLD_PROFITABLE_NET_OF_COSTS = ((os.getenv("OVERNIGHT_HOLD_PROFITABLE_NET_OF_COSTS") or "").strip() or "true").lower() == "true"
# group322: a carried CNC position pays about 0.7% round trip (DP fee + delivery STT on a Rs 3,000 trade) against about 0.1% for a
# same-day exit, and takes the overnight gap risk. Require at least this % gain over entry before it may be carried; 0 = off
# (the net-of-costs check above still applies). Below the bar the position squares off at EOD as before.
def _og_min_gain() -> float:
    try:
        return max(0.0, float(((os.getenv("OVERNIGHT_HOLD_MIN_GAIN_PCT") or "").strip() or "1.5")))
    except Exception:
        return 1.5
OVERNIGHT_HOLD_MIN_GAIN_PCT = _og_min_gain()

# group322: BROKER-SIDE STOP (execution/broker_stop.py). OFF by default: it has never been exercised against a live Dhan account.
# When on, every REAL CNC position held since an earlier day (settled in demat) gets a resting Dhan stop-loss SELL at the
# software stop minus BROKER_STOP_BUFFER_PCT %, so the software stop (8 s poll) normally fires first and the broker order is
# only the safety net for when this service is down / blind. It is cancelled before any software SELL, never lowered, and
# moved up when the stop ratchets up by at least BROKER_STOP_MIN_MOVE_PCT %.
def _bs_bool(name: str, default: str) -> bool:
    return ((os.getenv(name) or "").strip() or default).lower() in ("1", "true", "yes", "on")


def _bs_float(name: str, default: float) -> float:
    try:
        return float(((os.getenv(name) or "").strip() or default))
    except Exception:
        return default


def _bs_int(name: str, default: int) -> int:
    try:
        return int(float(((os.getenv(name) or "").strip() or default)))
    except Exception:
        return default


# group 340 (2026-10-12): imported demat holdings (portfolio.py) got targets of +9.75% / +13.5% against ~1.8% stops, unreachable inside a
# 10-day time stop. The imported target is capped at this multiple of the stop distance (0 = no cap).
IMPORT_TARGET_MAX_STOP_MULT = max(0.0, _bs_float("IMPORT_TARGET_MAX_STOP_MULT", 2.5))
# group368: an unchanged HOLD audit row is written at most this often per position (0 = every 8 s cycle, the old behaviour)
EXIT_HOLD_AUDIT_SECONDS = max(0, _bs_int("EXIT_HOLD_AUDIT_SECONDS", 60))
# group377: ON by default (was off). A resting Dhan stop for CNC holdings from an earlier day; BROKER_STOP_ENABLED=false is the kill switch.
# Not exercised against a live Dhan account in tests: watch the first real position (/orders, Dhan order book; needs eDIS / TPIN on the holding).
BROKER_STOP_ENABLED = _bs_bool("BROKER_STOP_ENABLED", "true")
BROKER_STOP_BUFFER_PCT = max(0.0, _bs_float("BROKER_STOP_BUFFER_PCT", 0.5))
BROKER_STOP_MIN_MOVE_PCT = max(0.0, _bs_float("BROKER_STOP_MIN_MOVE_PCT", 0.25))
BROKER_STOP_SYNC_SECONDS = max(5, _bs_int("BROKER_STOP_SYNC_SECONDS", 60))
BROKER_STOP_CANCEL_MAX_FAILS = max(1, _bs_int("BROKER_STOP_CANCEL_MAX_FAILS", 3))
BROKER_STOP_ALERT_COOLDOWN_S = max(0, _bs_int("BROKER_STOP_ALERT_COOLDOWN_S", 900))
# After Dhan refuses a broker stop for a CDSL eDIS / TPIN reason, that symbol is not sent to Dhan again for this many seconds
# (a retry cannot succeed until the user completes 'Verify Holdings' in the Dhan app), then it is tried once more. 0 = no backoff.
BROKER_STOP_EDIS_BACKOFF_S = max(0, _bs_int("BROKER_STOP_EDIS_BACKOFF_S", 900))
# group 479 (2026-10-21): a resting Dhan stop for SAME-DAY INTRADAY (MIS) positions too. Until now only positions held from an earlier day got one, and with
# OVERNIGHT_HOLD_ENABLED=false (group 470) that is almost nothing, so a same-day stop was software-only (polled ~8 s: 17 of 41 stop hits filled beyond the
# stop in the 21 Oct review). Needs ENTRY_PRODUCT_MODE=auto (otherwise no position is INTRADAY). Ships OFF: NOT verified against a live Dhan account -
# turn it on with ONE small position and read Dhan's order book. The stop is cancelled before every software SELL exactly like the CNC one.
BROKER_STOP_INTRADAY = _bs_bool("BROKER_STOP_INTRADAY", "false")
BROKER_STOP_ORDER_TYPE = ((os.getenv("BROKER_STOP_ORDER_TYPE") or "").strip() or "STOP_LOSS_MARKET").upper()
if BROKER_STOP_ORDER_TYPE not in ("STOP_LOSS_MARKET", "STOP_LOSS"):
    BROKER_STOP_ORDER_TYPE = "STOP_LOSS_MARKET"

# ── Overnight-hold × CDSL eDIS morning check (2026-09-19, audit finding) ────
# Every same-day exit in this service sells product_type=INTRADAY, which
# never touches CDSL. A position carried overnight by OVERNIGHT_HOLD_ENABLED
# becomes a real T+1 CNC holding — see execution/dhan_client.py's
# eDIS/TPIN documentation — and selling it the next day (including a
# stop-loss or emergency-gap-down exit) needs the account holder to
# manually verify holdings in the Dhan app first, or the SELL is
# rejected. dhan_client.edis_verification_summary() already existed for
# a manual dashboard check but was never called proactively — so a
# forgotten morning verification could silently leave an overnight
# position's stop-loss unable to fire during exactly the highest-risk
# window (the open gap). When enabled, a scheduled pre-market check
# (execution/auto_pilot.py) calls it once per day and sends a loud
# reminder notification if any held-overnight symbol isn't yet verified.
EDIS_MORNING_CHECK_ENABLED = ((os.getenv("EDIS_MORNING_CHECK_ENABLED") or "").strip() or "true").lower() == "true"
EDIS_MORNING_CHECK_TIME_IST = os.getenv("EDIS_MORNING_CHECK_TIME_IST", "09:00")

# ── Limit orders for profit-target exits (2026-09-18 — user audit finding) ───
# Every automatic exit (stop/emergency/time_stop/eod_squareoff/target) was
# sent as a MARKET order. Correct for anything protecting capital, but a
# needless slippage cost on a profit-target hit, where there's no urgency.
# Only affects the target_hit_partial path in exit_engine/exit.py — stop_hit,
# emergency_gap_down, time_stop, and eod_squareoff are all unchanged and
# always MARKET, on purpose (must fill regardless of price).
EXIT_TARGET_USE_LIMIT = ((os.getenv("EXIT_TARGET_USE_LIMIT") or "").strip() or "true").lower() == "true"
EXIT_TARGET_LIMIT_BUFFER_PCT = env_float_safe("EXIT_TARGET_LIMIT_BUFFER_PCT", 0.1, lo=0)

# ── Exit-side LIMIT sell expiry (2026-09-18 audit fix #1) ────────────────────
# EXIT_TARGET_USE_LIMIT above fixed slippage on winners but opened a real gap:
# exit.py's _has_pending_real_sell() blocks EVERY exit check (stop-hit,
# target, time-stop, trail) for a position while any SELL for that symbol is
# still PLACED/PARTIAL at Dhan — a guard written back when all exits were
# MARKET orders that filled in under a second. A partial-target LIMIT sell
# that doesn't fill quickly (illiquid name, circuit-limit halt, a fast gap
# away from the 0.1%-buffered limit price) can now sit PLACED all day with
# nothing to cancel/replace it — and for as long as it sits there, the
# stop-loss for the remaining position is never checked. That's exactly the
# scenario (a violent, fast move) where the stop matters most.
# The entry side already has exactly this pattern (ENTRY_VALIDITY_MINUTES +
# expire_stale_orders()) but valid_until was only ever set on BUY orders.
# EXIT_LIMIT_VALIDITY_MINUTES gives exit-side LIMIT SELL orders their own
# short window; exit_engine/exit.py's expire_stale_exit_orders() cancels an
# unfilled one at that point and immediately resends the remaining qty as
# MARKET, so the position is never left with a dark stop for longer than
# this window.
EXIT_LIMIT_VALIDITY_MINUTES = env_int_safe("EXIT_LIMIT_VALIDITY_MINUTES", 3, lo=0)

# group438: import_broker_holdings leaves a symbol alone while this service's own BUY order for it is still PLACED / PARTIAL and younger than this many
# minutes, so a bot entry that just filled is booked by record_real_fill (decision stop, label, product type) instead of being imported as a broker
# holding. 0 = off (old behaviour).
IMPORT_SKIP_PENDING_BUY_MIN = env_float_safe("IMPORT_SKIP_PENDING_BUY_MIN", 45, lo=0)

# ── Pullback re-arm (2026-10-19, entry_engine/pullback_rearm.py) ─────────────────────────────────────────────────
# A candidate refused for chasing (drift gate / structure chase or stretch) is re-checked on a pullback + bounce instead of being
# forgotten: a fresh copy is queued and only the chase checks are waived; every other gate, risk and sizing stay normal.
PULLBACK_REARM_ENABLED = ((os.getenv("PULLBACK_REARM_ENABLED") or "").strip() or "true").lower() not in ("0", "false", "no", "off")
PULLBACK_REARM_MODES = (os.getenv("PULLBACK_REARM_MODES") or "").strip() or "REAL,DEMO"
REARM_MIN_DAY_PCT = _og_float("REARM_MIN_DAY_PCT", 1.0)                 # arm only a stock already up this much on the day
REARM_MIN_PULLBACK_PCT = _og_float("REARM_MIN_PULLBACK_PCT", 0.8)       # peak -> low, at least this deep ...
REARM_MAX_PULLBACK_PCT = _og_float("REARM_MAX_PULLBACK_PCT", 3.5)       # ... and no deeper (deeper = the move failed; dropped)
REARM_BOUNCE_PCT = _og_float("REARM_BOUNCE_PCT", 0.3)                   # price must be this far off the low
REARM_HOLD_S = _og_float("REARM_HOLD_S", 30.0)                          # the low must be at least this old (no falling knife)
REARM_MIN_BELOW_PEAK_PCT = _og_float("REARM_MIN_BELOW_PEAK_PCT", 0.3)  # not back at the high (that is chasing again)
REARM_MAX_AGE_MIN = _og_float("REARM_MAX_AGE_MIN", 90.0)                # an armed setup expires after this
REARM_MAX_ATTEMPTS = int(_og_float("REARM_MAX_ATTEMPTS", 2.0))          # per symbol per day
REARM_MAX_ARMED = int(_og_float("REARM_MAX_ARMED", 25.0))
REARM_WAIVER_S = _og_float("REARM_WAIVER_S", 420.0)                     # chase checks are waived this long after a re-queue (about two cycles)

# E75: trade journal notes (reason + feeling, journal_notes.py). OFF = PUT /journal/notes/{mode}/{id} is refused (409). Descriptive only: no gate, score or size reads a note.
JOURNAL_NOTES_ENABLED = _bs_bool("JOURNAL_NOTES_ENABLED", "true")

# ── E132 (2026-10-25): swing momentum lane (swing/ package; plan Stockky_Swing_Momentum_Plan.md, steps S3-S5) ─────────────────────────
# A SEPARATE lane next to the intraday logic: buy a top-momentum stock above its 200-day average (the S2 replay's declared primary setup) at the next
# session's open, always CNC, keep it up to SWING_MAX_HOLD_DAYS sessions with the ATR stop ratcheted up after every close, sell on the stop or on the last
# session's 15:00 square-off. Nothing here loosens OVERNIGHT_HOLD_*: swing positions are decided by swing/lane.py only.
#   off     = no scan, no record, no order. A swing position that is still open is flattened by the next 15:00 square-off.
#   (E273 round 13: the shadow mode is gone; an old SWING_MODE=shadow reads as off. The evening scan still writes its picks to the paper ledger, rows kind=SHADOW, which the live entries read.)
#   live    = (default since E224) the same picks are bought as CNC with SWING_MAX_TRADE_VALUE in DEMO and, since E233, in REAL too (SWING_LIVE_REAL_ENABLED=false keeps REAL out).
# Live is a deliberate decision after S2 / S3 evidence and the S4 Dhan probe; the auto-calibrator never touches these (autocalib.PROTECTED).
def _sw_mode(name: str, default: str) -> str:
    """E273 round 13: live | off only. An old "shadow" value reads as off (it never bought, so it must not start); blank or junk gives the default (live)."""
    v = ((os.getenv(name) or "").strip().lower() or default)
    if v == "shadow":
        return "off"
    return v if v in ("off", "live") else default


SWING_MODE = _sw_mode("SWING_MODE", "live")      # E224: ships live. A junk value still falls back to the default; set SWING_MODE=shadow/off to stop buying
SWING_LIVE_REAL_ENABLED = _bs_bool("SWING_LIVE_REAL_ENABLED", "true")      # E233: ships true = live trades DEMO and REAL (set false for DEMO only). Wiring problems still refuse entries
SWING_MAX_TRADE_VALUE = max(0.0, _bs_float("SWING_MAX_TRADE_VALUE", 20000.0))   # Rs per swing position (the S2 replay's default size; costs fall with size)
SWING_MIN_TRADE_VALUE = max(0.0, _bs_float("SWING_MIN_TRADE_VALUE", 8000.0))   # Round 714 (E736): Rs. A swing buy whose size (qty x limit) is under this is skipped ("below minimum swing value"): the flat DP fee on a carried sale is a big share of a small position (INDORAMA, Rs 2.7k: gross loss 145, cost 20.5 = 14%). 0 = off
SWING_MAX_POSITIONS = max(0, _bs_int("SWING_MAX_POSITIONS", 3))   # E276 round 69: 3 (was 2), raised with SWING_PICKS_PER_DAY when the general cap went 3 -> 5; the 40 % exposure cap, one per sector and the shared heat limit still bind
SWING_MAX_EXPOSURE_PCT = max(0.0, _bs_float("SWING_MAX_EXPOSURE_PCT", 40.0))   # all swing positions together, % of equity
SWING_MAX_PER_SECTOR = max(1, _bs_int("SWING_MAX_PER_SECTOR", 1))
SWING_MAX_HOLD_DAYS = max(1, _bs_int("SWING_MAX_HOLD_DAYS", 5))                # sessions, the entry session counts as 1; the last one is sold at 15:00
SWING_LEARNED_HOLD_ENABLED = _bs_bool("SWING_LEARNED_HOLD_ENABLED", "true")        # E283: a shorter hold from the ledger's own closed winners (30 closed trades, 10 winners); never longer than SWING_MAX_HOLD_DAYS
SWING_LEARNED_HOLD_MIN_DAYS = max(1, _bs_int("SWING_LEARNED_HOLD_MIN_DAYS", 3))       # E283: the learned hold never goes below this many sessions
SWING_LEARNED_TARGET_ENABLED = _bs_bool("SWING_LEARNED_TARGET_ENABLED", "true")    # E285 round 91: a LIVE swing position at its learned take-profit level is sold at the 15:00 decision instead of carried (30 closed trades with a peak, 10 winners)
SWING_TARGET_MIN_R = min(5.0, max(1.0, _bs_float("SWING_TARGET_MIN_R", 1.5)))      # E285 round 91: a learned target is never nearer than this many times the trade's own stop %
SWING_TARGET_MIN_PCT = min(15.0, max(1.0, _bs_float("SWING_TARGET_MIN_PCT", 3.0)))   # E285 round 91: ... and never under this % over the entry
SWING_TOP_PCT = min(99.0, max(50.0, _bs_float("SWING_TOP_PCT", 80.0)))          # the screen: percentile rank at or above this AND above the 200-day average
SWING_STOP_ATR_MULT = max(0.5, _bs_float("SWING_STOP_ATR_MULT", 1.5))           # stop = ATR14 x this, clamped SWING_STOP_MIN_PCT..SWING_STOP_MAX_PCT (same as the replay)
SWING_STOP_MIN_PCT = max(0.5, _bs_float("SWING_STOP_MIN_PCT", 2.0))
SWING_STOP_MAX_PCT = max(SWING_STOP_MIN_PCT, _bs_float("SWING_STOP_MAX_PCT", 6.0))
SWING_SLIPPAGE_PCT = max(0.0, _bs_float("SWING_SLIPPAGE_PCT", 0.10))            # limit = open price + this %, and the cost the shadow ledger charges
SWING_MAX_GAP_UP_PCT = max(0.0, _bs_float("SWING_MAX_GAP_UP_PCT", 5.0))         # not tested by the replay: skip an entry whose open is this far above the signal close (0 = off)
SWING_PICKS_PER_DAY = max(1, _bs_int("SWING_PICKS_PER_DAY", 3))                  # live: at most this many new swing entries per morning
SWING_BACKUP_PICKS = max(0, _bs_int("SWING_BACKUP_PICKS", 1))                    # E273 round 13 (replaces SWING_SHADOW_PICKS_PER_DAY): the evening scan plans SWING_PICKS_PER_DAY + this many, so a name the morning refuses (untradable at Dhan, sector held, gap) has a backup
SWING_OPEN_CONFIRM_ENABLED = _bs_bool("SWING_OPEN_CONFIRM_ENABLED", "true")          # E273 round 15: a swing pick is NOT bought when its first 5 minutes reversed (opening bars fell) or the last closed bar is under the opening-range low; fails open without fresh bars
SWING_OPEN_MAX_DROP_PCT = max(0.0, _bs_float("SWING_OPEN_MAX_DROP_PCT", 0.15))       # E273 round 15: first-5-minute fall (open of the 09:15 bar to the close of the 09:19 bar) larger than this % reads as a reversal
SWING_OPEN_MIN_BARS = max(1, _bs_int("SWING_OPEN_MIN_BARS", 3))                      # E273 round 15: fewest closed 09:15-09:20 bars that make the check (fewer = no verdict, buy as before)
SWING_SCAN_TRADABLE_FILTER = _bs_bool("SWING_SCAN_TRADABLE_FILTER", "true")      # E273 round 14: the evening scan skips names Dhan cannot trade (series BE / not listed) instead of planning them
SWING_ENTRY_FLOOR_IST = (os.getenv("SWING_ENTRY_FLOOR_IST") or "").strip() or "09:21"   # E273 round 13: no swing entry before this, whatever SWING_ENTRY_TIME_IST says (first closed bar after the 09:15-09:20 range)
SWING_SCAN_TIME_IST = (os.getenv("SWING_SCAN_TIME_IST") or "").strip() or "16:00"    # evening scan starts after this (daily bars are complete); retried until it works
SWING_ENTRY_TIME_IST = (os.getenv("SWING_ENTRY_TIME_IST") or "").strip() or "09:25"  # live entries from this time (after the opening guard)
SWING_ENTRY_LAST_TIME_IST = (os.getenv("SWING_ENTRY_LAST_TIME_IST") or "").strip() or "10:30"   # a pick not bought by then is dropped for the day
SWING_EVENT_FIRST_ENABLED = (os.getenv("SWING_EVENT_FIRST_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")   # E274 round 47: swing picks with a typed positive event (today's news or the after-hours feed) are bought first
SWING_EVENT_VETO_ENABLED = (os.getenv("SWING_EVENT_VETO_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")     # E274 round 47: a fresh negative typed event on a pick refuses the swing buy
SWING_EVENT_EXTEND_ENABLED = (os.getenv("SWING_EVENT_EXTEND_ENABLED") or "true").strip().lower() in ("1", "true", "yes", "on")   # E274 round 49: a fresh typed positive event on a swing position in profit adds sessions to its last session (once)
SWING_EVENT_EXTEND_MIN_STRENGTH = env_float_safe("SWING_EVENT_EXTEND_MIN_STRENGTH", 0.60, lo=0, hi=1)
SWING_EVENT_EXTEND_SESSIONS = max(1, env_int_safe("SWING_EVENT_EXTEND_SESSIONS", 1))
SWING_EVENT_EXTEND_MAX = max(1, env_int_safe("SWING_EVENT_EXTEND_MAX", 1))
SWING_KEEP_MIN_PCT_RANK = max(0.0, _bs_float("SWING_KEEP_MIN_PCT_RANK", 50.0))  # 15:00 re-check: sell when last night's percentile rank fell below this (0 = off). Not in the replay: it only shortens holds
SWING_KEEP_ABOVE_SMA10 = _bs_bool("SWING_KEEP_ABOVE_SMA10", "true")              # 15:00 re-check: sell when the price is below its 10-day average. Not in the replay: it only shortens holds
SWING_BLOCK_STRESSED = _bs_bool("SWING_BLOCK_STRESSED", "true")                  # no new swing entry while Market Weather says stressed / panic
SWING_PAUSE_AFTER_LOSSES = max(0, _bs_int("SWING_PAUSE_AFTER_LOSSES", 3))        # pause new swing entries after this many losing swing trades in a row (0 = off); POST /swing/resume clears it
SWING_PAUSE_ON_GAP_STOP = _bs_bool("SWING_PAUSE_ON_GAP_STOP", "true")            # pause after a swing exit that lost more than SWING_GAP_STOP_MULT x its planned stop
SWING_GAP_STOP_MULT = max(1.0, _bs_float("SWING_GAP_STOP_MULT", 1.3))
SWING_EARNINGS_WINDOW_DAYS = max(0, _bs_int("SWING_EARNINGS_WINDOW_DAYS", 7))   # no entry when results are due within this many calendar days (0 = off)
SWING_BROKER_STOP_ENABLED = _bs_bool("SWING_BROKER_STOP_ENABLED", "false")       # resting Dhan stop for SWING positions only (BROKER_STOP_ENABLED stays the all-positions switch). Run the S4 probe first
SWING_UNIVERSE_SYMBOLS = (os.getenv("SWING_UNIVERSE_SYMBOLS") or "").strip()     # comma list: the stocks the evening scan ranks (see scripts/swing_universe.py). Empty = SWING_RANK_DEFAULT_SYMBOLS
SWING_UNIVERSE_MAX = max(20, _bs_int("SWING_UNIVERSE_MAX", 450))
SWING_SCAN_RETRY_MIN = max(5, _bs_int("SWING_SCAN_RETRY_MIN", 20))               # minutes between scan attempts when the bars are not yet new or a scan failed
SWING_LEDGER_KEEP_DAYS = max(30, _bs_int("SWING_LEDGER_KEEP_DAYS", 400))

# ── task 4 additions ────────────────────────────────────────────────────────────────────────────────────────
# Shared bar-records volume (compose: bar-records:/data/bars, the same volume position-stocks records into). real-trade must only ever write under its
# OWN subfolder; position-stocks owns /data/bars/<day>/. No real-trade bar writer exists yet: this is the mount and the constant only.
BAR_RECORDS_DIR = (os.getenv("BAR_RECORDS_DIR") or "").strip() or "/data/bars/rt"
# E272 round 8: the symbols this service evaluated today go to <BAR_RECORDS_DIR>/wanted/<day>.json so position-stocks records their bars (RT_BAR_WANTED_ENABLED=false stops it).
RT_BAR_WANTED_ENABLED = _bs_bool("RT_BAR_WANTED_ENABLED", "true")
RT_BAR_WANTED_MAX = max(10, _bs_int("RT_BAR_WANTED_MAX", 400))
# E285 round 111: the stock's own normal 1-minute range and volume pace (entry_engine/own_norms.py), read from the minute bars Position Stocks records on the shared bar-records volume
# (/data/bars). The VWAP tolerance becomes the stock's own median one-minute range x ENTRY_OWN_NORMS_VWAP_RANGE_MULT and the relative-volume base its own median cumulative volume by this
# minute; each is shrunk toward the old constant (n / (n + 10) over complete days) and held within +-ENTRY_OWN_NORMS_BAND of it. Fewer than ENTRY_OWN_NORMS_MIN_DAYS (5) complete
# recorded days, or a history not loaded yet = the old constant. ADAPTIVE_ENTRY_PARAMS is the master switch (this service: only these own norms; Real Trade has no other learned entry number).
ADAPTIVE_ENTRY_PARAMS = _bs_bool("ADAPTIVE_ENTRY_PARAMS", "true")
ENTRY_OWN_NORMS_ENABLED = _bs_bool("ENTRY_OWN_NORMS_ENABLED", "true")
ENTRY_OWN_NORMS_DAYS = max(5, _bs_int("ENTRY_OWN_NORMS_DAYS", 20))
ENTRY_OWN_NORMS_MIN_DAYS = max(5, _bs_int("ENTRY_OWN_NORMS_MIN_DAYS", 5))
ENTRY_OWN_NORMS_BAND = max(0.05, min(0.9, _bs_float("ENTRY_OWN_NORMS_BAND", 0.5)))
ENTRY_OWN_NORMS_VWAP_RANGE_MULT = max(0.1, _bs_float("ENTRY_OWN_NORMS_VWAP_RANGE_MULT", 1.0))
ENTRY_OWN_NORMS_WARM_MAX = max(1, _bs_int("ENTRY_OWN_NORMS_WARM_MAX", 40))
ENTRY_OWN_NORMS_BARS_DIR = (os.getenv("ENTRY_OWN_NORMS_BARS_DIR") or "").strip()      # blank = the parent of BAR_RECORDS_DIR (/data/bars)

# E285 round 114: the bid-ask spread ceiling (WATCHLIST_MAX_SPREAD_PCT, 0.5 %, at queue time and at the order) becomes the stock's own: its normal wide spread (the median over its recorded days of that
# day's 90th-percentile spread, 09:45-15:15) x ENTRY_OWN_SPREAD_MULT, read from the spread files Position Stocks records (<recorder root>/spread, round 109). Shrunk toward the fixed ceiling (n / (n + 10)
# over usable days) and held within +-ENTRY_OWN_SPREAD_BAND of it; fewer than ENTRY_OWN_SPREAD_MIN_DAYS (5) usable days (each needs ENTRY_OWN_SPREAD_MIN_ROWS minute readings), or a history not
# loaded yet = the fixed ceiling. ADAPTIVE_ENTRY_PARAMS (above) is the master switch.
ENTRY_OWN_SPREAD_ENABLED = _bs_bool("ENTRY_OWN_SPREAD_ENABLED", "true")
ENTRY_OWN_SPREAD_DAYS = max(5, _bs_int("ENTRY_OWN_SPREAD_DAYS", 20))
ENTRY_OWN_SPREAD_MIN_DAYS = max(5, _bs_int("ENTRY_OWN_SPREAD_MIN_DAYS", 5))
ENTRY_OWN_SPREAD_MIN_ROWS = max(10, _bs_int("ENTRY_OWN_SPREAD_MIN_ROWS", 60))
ENTRY_OWN_SPREAD_BAND = max(0.05, min(0.9, _bs_float("ENTRY_OWN_SPREAD_BAND", 0.5)))
ENTRY_OWN_SPREAD_MULT = max(0.5, _bs_float("ENTRY_OWN_SPREAD_MULT", 1.5))

# Stale shared-symbol-lock sweep (execution/lock_sweep.py, run from the REAL cycle). LOCK_SWEEP=false switches it off (calibration page: LOCK_SWEEP).
# A REAL lock held by real-trade is released only when there is no open TradePosition, no open swing row, no live BUY order, and neither Dhan holdings nor
# Dhan positions show the symbol; any unreadable input releases nothing.
LOCK_SWEEP = _bs_bool("LOCK_SWEEP", "true")
LOCK_SWEEP_INTERVAL_MIN = max(1, _bs_int("LOCK_SWEEP_INTERVAL_MIN", 10))     # at most one sweep per this many minutes
LOCK_SWEEP_MIN_AGE_MIN = max(1, _bs_int("LOCK_SWEEP_MIN_AGE_MIN", 15))       # a lock younger than this is never swept (its order may be mid-placement)
