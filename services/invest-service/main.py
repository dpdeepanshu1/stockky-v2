"""invest-service: mid/long term investing guide. ADVISORY ONLY, never places an order."""
import json, os, sqlite3, statistics, threading, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from fastapi import Depends, FastAPI, Header, HTTPException
import activity
import quality
import sector_rules
import session_keys
import tax
from messages import explain, say

IST = timezone(timedelta(hours=5, minutes=30))
MD = os.getenv("MARKET_DATA_URL", "http://market-data-service:8001")
AN = os.getenv("ANALYSIS_URL", "http://analysis-intelligence-service:8000")
NT = os.getenv("NOTIFICATION_URL", "http://notification-scheduler-service:8000")
SLOTS = os.getenv("INVEST_SLOTS", "08:45,09:25,12:30,15:05,16:10").split(",")
UNIVERSE = dict(x.split(":") for x in ("TCS:IT INFY:IT HCLTECH:IT PERSISTENT:IT HDFCBANK:Bank ICICIBANK:Bank SBIN:Bank KOTAKBANK:Bank AXISBANK:Bank FEDERALBNK:Bank "
    "BAJFINANCE:Finance PFC:Finance RECLTD:Finance HDFCLIFE:Insurance RELIANCE:Energy ONGC:Energy COALINDIA:Energy NTPC:Power POWERGRID:Power TATAPOWER:Power "
    "MARUTI:Auto M&M:Auto TVSMOTOR:Auto HINDUNILVR:FMCG ITC:FMCG NESTLEIND:FMCG TATACONSUM:FMCG SUNPHARMA:Pharma CIPLA:Pharma DRREDDY:Pharma APOLLOHOSP:Health "
    "TATASTEEL:Metal HINDALCO:Metal ULTRACEMCO:Cement PIDILITIND:Chemical ASIANPAINT:Paint LT:Infra ADANIPORTS:Infra BEL:Defence HAL:Defence SIEMENS:CapGoods "
    "POLYCAB:CapGoods TITAN:Consumer TRENT:Consumer DMART:Consumer BHARTIARTL:Telecom NIFTYBEES:ETF GOLDBEES:ETF").split())

CORE = list(UNIVERSE)  # hand-picked names: always analysed in full
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "universe.json")) as fh:
    for _s, _sec in json.load(fh)["stocks"].items():
        UNIVERSE.setdefault(_s, _sec)
UNIVERSE = {s: quality.SECTORS.get(sec, sec) for s, sec in UNIVERSE.items()}
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "sectors.json")) as fh:
    SECTOR_MAP = json.load(fh)  # wider list than universe.json
UNIVERSE = {s: (SECTOR_MAP.get(s, sec) if sec == "Other" else sec) for s, sec in UNIVERSE.items() if s not in quality.NOT_STOCKS}
FINANCIAL = ("Banks", "Financials", "Insurance")

def sector_of(sym):
    return UNIVERSE.get(sym) or SECTOR_MAP.get(sym, "Other")
SCAN_DELAY = float(((os.getenv("INVEST_SCAN_DELAY") or "").strip() or "0.35"))
progress = {"running": False, "done": 0, "total": 0, "error": ""}
build_lock = threading.Lock()

db = sqlite3.connect(os.path.join(os.getenv("INVEST_DATA_DIR", "/data/invest"), "invest.db"), check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
lock = threading.RLock()

def load(k, d):
    with lock:
        r = db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else d

def save(k, v):
    with lock:
        db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v))); db.commit()

for _s, _sec in load("learned_sectors", {}).items():  # sectors learned from fundamentals on earlier runs
    if UNIVERSE.get(_s) == "Other":
        UNIVERSE[_s] = _sec

pipe = activity.Pipeline(timings=load("timings", {}), remember=lambda t: save("timings", t))

def http(url, body=None, timeout=45):
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None

def num(x):
    return float(x) if isinstance(x, (int, float)) and x == x and abs(x) != float("inf") else None

def num_text(x):
    """Positive number from a form field, else None."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 100000 else None

def cfg():
    return {"max_stock_pct": 20, "max_sector_pct": 25, "weak_deploy_pct": 35, "sell_score": 45, "slab_pct": 30, "max_corr_pct": 70, "entry_guard": 1, "breakout": 1, "adaptive_score": 0, "quality_gate": 1, "market_strength": 1, "etf_guard": 0, "sector_rules": 1, "lang": "hi", "slots": ",".join(SLOTS), **load("settings", {})}

CORR_DAYS, CORR_MIN_DAYS = 120, 60  # about 6 months of daily moves; fewer than 60 shared days says nothing
returns_cache = {}

def daily_moves(candles):
    closes = [(str(x["date"])[:10], x["close"]) for x in candles[-(CORR_DAYS + 1):] if x.get("date")]
    # a move of 25% or more in a day is an unadjusted split / bonus or a bad tick, not co-movement
    return {d: b / a - 1 for (_, a), (d, b) in zip(closes, closes[1:]) if a > 0 and abs(b / a - 1) < 0.25}

def remember_returns(sym, candles):
    moves = daily_moves(candles)
    if moves:
        returns_cache[sym] = (time.time(), moves)

def returns(sym):
    c = returns_cache.get(sym)
    if not c or time.time() - c[0] > 43200:
        q = urllib.parse.quote(sym, safe="")
        remember_returns(sym, [x for x in (http(f"{MD}/history/{q}?period=1y", timeout=20) or {}).get("candles", []) if num(x.get("close"))])
    return returns_cache.get(sym, (0, {}))[1]

def correlation(a, b):
    x, y = returns(a), returns(b)
    days = sorted(x.keys() & y.keys())
    if len(days) < CORR_MIN_DAYS:
        return None
    try:
        return statistics.correlation([x[d] for d in days], [y[d] for d in days])
    except statistics.StatisticsError:  # a flat series has no correlation
        return None

def closest(sym, others):
    """(the stock among `others` that moves most like `sym` or None, whether every pair could be checked). ETFs are skipped."""
    if sector_of(sym) == "ETF":
        return None, True
    found, complete = None, True
    for o in others:
        if o == sym or sector_of(o) == "ETF":
            continue
        v = correlation(sym, o)
        if v is None:
            complete = False
        elif not found or v > found["corr"]:
            found = {"with": o, "corr": round(v, 2)}
    return found, complete

def too_close(sym, others):
    """The match if it is above the user's limit, else None. Unknown never blocks."""
    m = closest(sym, others)[0]
    return m if m and m["corr"] > cfg()["max_corr_pct"] / 100 else None

# The three holding periods and every rule that depends on them, in one place.
#   weights: how much each part of the score counts (parts not listed count 1)
#   atr / floor: stop = the lower of (buy low - atr x ATR) and (buy low x floor); t1 / t2: targets in multiples of the risk
#   fallback_*: levels when no analysis is available; trail_*: the stop starts trailing after trail_at x risk and follows by trail x risk
#   confirm: weak weeks in a row before a sell is confirmed; after_target: the new target after a sale at the target
HORIZONS = ("short", "mid", "long")
HZ = {
    "short": {"weights": {"trend": 3, "mom": 2, "news": 2, "risk": 2},
              "sector_weights": {"trend": 3, "mom": 2, "news": 2, "recent": 3, "momentum": 1, "sector": 1, "calm": 2, "near": 1, "smooth": 0.5, "volume": 1}, "atr": 1.5, "floor": 0.93, "t1": 1.5, "t2": 2.5, "fallback_stop": 0.94, "fallback_target": 1.10,
              "trail_at": 1.0, "trail": 0.8, "confirm": 1, "after_target": 1.08},
    "mid": {"weights": {"trend": 3, "news": 1, "strength": 1},
            "sector_weights": {"trend": 3, "momentum": 3, "recent": 2, "sector": 1, "near": 1, "calm": 2, "smooth": 0.5, "volume": 0.5}, "atr": 2.5, "floor": 0.88, "t1": 2.0, "t2": 3.5, "fallback_stop": 0.88, "fallback_target": 1.20,
            "trail_at": 1.5, "trail": 1.2, "confirm": 2, "after_target": 1.15},
    "long": {"weights": {"roe": 2, "roce": 2, "profit": 2, "sales": 2, "value": 2},
             "sector_weights": {"roe": 2, "roce": 2, "profit": 2, "sales": 2, "value": 2, "sector": 0.5, "recent": 0.5, "smooth": 0.5, "volume": 0.5}, "atr": 4.0, "floor": 0.82, "t1": 2.0, "t2": 3.5, "fallback_stop": 0.88, "fallback_target": 1.20,
             "trail_at": 1.5, "trail": 1.2, "confirm": 2, "after_target": 1.15},
}

def horizon_of(x):
    return x if x in HZ else "mid"

_ctx = threading.local()

class fetch_cache:
    """Inside this block a stock's history, fundamentals and news are downloaded once, however many horizons score it."""
    def __enter__(self):
        _ctx.raw = {}
    def __exit__(self, *exc):
        _ctx.raw = None

def _fetch(sym, light):
    cache = getattr(_ctx, "raw", None)
    if cache is not None and not light and sym in cache:
        return cache[sym]
    q = urllib.parse.quote(sym, safe="")
    c = [x for x in (http(f"{MD}/history/{q}?period=1y") or {}).get("candles", []) if (num(x.get("close")) or 0) > 0]
    res = None
    if len(c) >= 200:
        etf = sector_of(sym) == "ETF"
        f = {} if etf or light else (http(f"{MD}/fundamentals/{q}") or {})
        n = {} if etf or light else (http(f"{AN}/news/analyze/{q}", timeout=60) or {})
        res = (c, f, n)
        remember_pe(sym, f)
    if cache is not None and not light:
        cache[sym] = res
    return res

def remember_pe(sym, f):
    """One row per stock in the peer table: P/E, industry, sector and business numbers. It fills up run by run, so the
    sector medians get better with time. A stock with no known sector learns it from its fundamentals."""
    f = quality.clean_growth(f or {})
    facts = {k: v for k in quality.PEER_FACTS if (v := num(f.get(k))) is not None}
    pe = num(f.get("pe_ratio"))
    learned = quality.sector_from(f.get("sector"), f.get("industry")) if sector_of(sym) == "Other" else None
    if pe is None and not facts and not learned:
        return
    with lock:
        if learned:
            names = load("learned_sectors", {}); names[sym] = learned; save("learned_sectors", names)
            UNIVERSE[sym] = learned
        store = load("peers", {})
        store[sym] = [pe or 0, str(f.get("industry") or ""), sector_of(sym), time.time(), facts]
        save("peers", store)

def fill_peers(limit=None):
    """Fetch fundamentals (only) for the stocks whose P/E is missing or oldest, a few per run."""
    limit = int((os.getenv("INVEST_PE_FILL") or "").strip() or 25) if limit is None else limit
    store, asked = load("peers", {}), load("peers_asked", {})
    due_list = sorted((s for s in UNIVERSE if UNIVERSE[s] != "ETF" and time.time() - max(asked.get(s, 0), store.get(s, [0, 0, 0, 0])[3]) > 14 * 86400),
                      key=lambda s: asked.get(s, 0))[:max(0, limit)]
    misses = 0
    for s in due_list:
        f = http(f"{MD}/fundamentals/{urllib.parse.quote(s, safe='')}", timeout=30)
        misses = 0 if f else misses + 1
        if misses >= 5:  # market-data is down or rate limited: try again next run
            break
        asked[s] = time.time()
        remember_pe(s, f)
        time.sleep(SCAN_DELAY)
    save("peers_asked", asked)

YEAR = 252  # sessions
market_cache = [0.0, None]  # (read again after, 12-month return of NIFTYBEES)

def year_return(closes):
    return sector_rules.window_return(closes, YEAR)  # a year of data is a few bars short of 252

def market_return():
    """The yardstick for market strength, read once in 12 h (a failed read again after 1 h). None when it cannot be read."""
    if time.time() >= market_cache[0]:
        c = [x["close"] for x in (http(f"{MD}/history/NIFTYBEES?period=1y", timeout=20) or {}).get("candles", []) if (num(x.get("close")) or 0) > 0]
        r = year_return(c)
        market_cache[:] = [time.time() + (43200 if r is not None else 3600), r]
    return market_cache[1]

def analyze(sym, horizon="mid", light=False):
    got = _fetch(sym, light)
    if not got:
        return None
    c, f, n = got
    remember_returns(sym, c)
    try:  # a candle without high / low, or a zero price, skips this one stock instead of stopping the whole scan
        return score_series(sym, [x["close"] for x in c], [num(x.get("high")) or x["close"] for x in c], [num(x.get("low")) or x["close"] for x in c], horizon, f, n,
                            volumes=[num(x.get("volume")) or 0 for x in c],
                            market=None if light or horizon_of(horizon) != "mid" or sector_of(sym) == "ETF" else market_return())
    except (ArithmeticError, IndexError, KeyError, TypeError, ValueError):
        return None

def score_series(sym, cl, highs, lows, horizon="mid", f=None, n=None, cap_unknown=True, volumes=(), market=None):
    """Score and price levels from at least 200 daily bars (the last year). The app and backtest.py both use this.
    With sector_rules on and a sector table from the last price scan, each part is judged against the stock's sector."""
    f, n = f or {}, n or {}
    raw, f = f, quality.clean_growth(f)
    p, s50, s200 = cl[-1], sum(cl[-50:]) / 50, sum(cl[-200:]) / 200
    atr = sum(h - low for h, low in zip(highs[-14:], lows[-14:])) / 14
    sector = sector_of(sym)
    etf, year = sector == "ETF", cl[-252:]
    peak, dd = year[0], 0
    for v in year:
        peak = max(peak, v); dd = max(dd, 1 - v / peak)
    horizon = horizon_of(horizon)
    hz = HZ[horizon]
    on = bool(cfg()["sector_rules"])
    m = sector_rules.metrics(cl, highs, volumes) if on and not etf else None
    stats = load("sector_stats", None) if m else None
    store = load("peers", {}) if on and f else {}
    med = {k: quality.sector_median(store, sym, sector, k) for k in quality.PEER_FACTS} if store else {}
    sig = {"above200": p > s200, "golden": s50 > s200, "up3m": p > cl[-63], "up1y": p > cl[-252 if len(cl) >= 252 else 0],
           "above50": p > s50, "up1m": p > cl[-21]}
    if horizon == "short":  # weeks: the fast average and the last month matter, the 1-year view does not
        trend = 25 * sig["above50"] + 25 * sig["above200"] + 25 * sig["up1m"] + 25 * sig["up3m"]
    else:
        trend = 25 * sig["above200"] + 25 * sig["golden"] + 25 * sig["up3m"] + 25 * sig["up1y"]
    parts = {"trend": trend, "risk": max(0, 100 - dd * 250)}
    if horizon == "short":
        parts["mom"] = max(0, min(100, 50 + (p / cl[-21] - 1) * 400))  # +5% in a month = 70, -5% = 30
    def add(name, key, fn):
        v = num(f.get(key))
        if v is not None:
            points = max(0, min(100, fn(v)))
            if med.get(key) is not None:  # half on its own merit, half against its sector (50 = the sector's middle)
                relative = max(0, min(100, 50 + fn(v) - fn(med[key])))
                points = relative if name == "debt" and sector in FINANCIAL else (points + relative) / 2
            parts[name] = points
    if stats:
        parts.pop("risk")
        parts.update(sector_rules.parts(m, stats, sector))
    own = year_return(cl)
    lead = None
    if horizon == "mid" and not etf and market is not None and own is not None and cfg()["market_strength"]:
        parts["strength"] = quality.strength(own, market)
        lead = round((own - market) * 100, 1)
    add("roe", "roe", lambda v: v * 4)
    add("roce", "roce", lambda v: v * 4)
    add("debt", "debt_to_equity", lambda v: 100 - v * 40)
    add("sales", "revenue_growth", lambda v: 30 + v * 3)
    add("profit", "earnings_growth", lambda v: 30 + v * 2.5)
    pe = None if etf else num(f.get("pe_ratio"))
    peers = None
    if pe is not None:
        peers = quality.peer_pe(load("peers", {}), sym, str(f.get("industry") or ""), sector)
        parts["value"] = quality.value_score(pe, peers, num(f.get("earnings_growth")))
    if (num(f.get("profit_margins")) or 0) < 0:
        parts["profit"] = 0
    add("pledge", "promoter_pledging", lambda v: 100 - v * 2)
    if num(n.get("news_score")) is not None and n.get("headline_count"):
        parts["news"] = n["news_score"]
    w = hz["sector_weights"] if stats else hz["weights"]
    score = sum(v * w.get(k, 1) for k, v in parts.items()) / sum(w.get(k, 1) for k in parts)
    capped = bool(cap_unknown and not etf and not f.get("roe") and score > 60)
    if cap_unknown and not etf and not f.get("roe"):
        score = min(score, 60)  # fundamentals unknown: never a top pick
    anchor = min(p, s50)
    lo, hi = max(anchor - (0.5 if horizon == "short" else 1) * atr, s200), max(anchor + 0.5 * atr, s200 * 1.02)
    wait = p < s200 or (horizon == "short" and p < s50)  # a short-term buy needs the price above both averages
    state = "WAIT" if wait else "BUY" if p <= hi * 1.005 else "WAIT"
    guard = bool(cfg()["entry_guard"]) and quality.falling(cl)
    if guard and m and stats:  # a dip that is only noise for this stock, in a week better than its sector's middle, is not a fall
        small = 1 - cl[-1] / cl[-4] < 0.5 * m["vol"] * (3 / 252) ** 0.5
        guard = not (small and sector_rules.rank(stats, sector, "r1w", m["r1w"]) >= 0.5)
    waits = sector_rules.timing(m, stats, sector) if stats else []
    # near the high of the data we have: buy only with proof. Without fundamentals (backtest, price-only scan) there is nothing to check.
    top = max(highs)
    years = max(1, round(len(cl) / 250))
    band = max(0.03, min(atr / p, 0.06)) if on else 0.03  # "near the high" is wider for a stock that moves more
    near_high = bool(cap_unknown and not etf and f and p >= top * (1 - band))
    failed, breakout = [], False
    if near_high:
        failed = quality.high_check(f, peers, list(volumes), sector in FINANCIAL, med)
        if failed:
            state = "WAIT"
        elif cfg()["breakout"] and not wait and state == "WAIT" and horizon != "short" and p <= s50 + 3 * atr:
            state, breakout = "BUY", True  # proven, not stretched: a small first buy near the price instead of waiting for a dip
            lo, hi = max(p - 0.75 * atr, s200), p + 0.25 * atr
    if (guard or waits) and state == "BUY":
        state, breakout = "WAIT", False
    # business health (not short term, which trades the price; not ETFs; nothing to check without fundamentals)
    financial = sector in FINANCIAL or "Financial" in str(f.get("sector") or "")
    flags = quality.red_flags(f, financial, med) if raw and not etf and horizon != "short" and cfg()["quality_gate"] else []
    if flags:
        state, breakout = "WAIT", False
    stop = max(lo - hz["atr"] * atr, lo * hz["floor"])
    risk = (lo + hi) / 2 - stop
    facts = {k: v for k in ("roe", "roce", "debt_to_equity", "revenue_growth", "earnings_growth", "pe_ratio", "promoter_pledging") if (v := num(f.get(k))) is not None}
    if peers and pe is not None:
        facts.update(peer_pe=peers[0], peer_count=peers[1], peer_scope=peers[2], peer_name=peers[3])
    extra = {"waits": waits}
    if m:
        extra["metrics"] = m
        extra["returns"] = {k: round(m[k] * 100, 1) for k in sector_rules.WINDOWS if m[k] is not None}
    if stats:
        extra.update(need=sector_rules.need_score(65, stats, sector), peers_in=sector_rules.group(stats, sector, "r6m")[1],
                     beats={k: round(100 * sector_rules.rank(stats, sector, k, m[k])) for k in sector_rules.WINDOWS if m[k] is not None},
                     sector_strength=round(100 * stats["strength"][sector]) if sector in stats["strength"] else None)
    return {**extra, "symbol": sym, "sector": sector, "price": round(p, 2), "score": round(score), "buy_low": round(lo, 2), "buy_high": round(hi, 2),
            "stop": round(stop, 2), "target1": round(hi + hz["t1"] * risk, 2), "target2": round(hi + hz["t2"] * risk, 2),
            "horizon": horizon, "weak": p < s200, "state": state, "falling": guard, "near_high": near_high, "high": round(top, 2), "years": years,
            "high_failed": failed, "breakout": breakout, "red_flags": flags, "lead": lead, "parts": {k: round(v) for k, v in parts.items()},
            "sig": sig, "sma50": round(s50, 2), "sma200": round(s200, 2), "dd": round(dd * 100), "capped": capped,
            "facts": facts, "news": {"score": n["news_score"], "count": n.get("headline_count")} if "news" in parts else {}}

SHORTLIST_PARTS = {"trend": 3, "momentum": 3, "recent": 2, "sector": 1, "near": 1, "calm": 2, "smooth": 0.5, "volume": 0.5}

def shortlist_key(a, stats):
    """How good a stock looks on price alone: picks who gets the deep analysis."""
    if not stats or "metrics" not in a:
        return a["parts"]["trend"] + a["parts"]["risk"]
    parts = {"trend": a["parts"]["trend"], **sector_rules.parts(a["metrics"], stats, a["sector"])}
    return sum(v * SHORTLIST_PARTS[k] for k, v in parts.items()) / sum(SHORTLIST_PARTS[k] for k in parts)

def sector_table(rows):
    """Today's peer table from the price-scan rows (ETFs have no metrics and are left out)."""
    return sector_rules.build_stats((a["sector"], a["metrics"], not a["weak"]) for a in rows if "metrics" in a)

def buy_score():
    """65. With adaptive_score on it rises in a thin market; off by default because the replay did worse with it."""
    if not cfg()["adaptive_score"]:
        return 65
    c = load("shortlist", None) or {}
    return quality.min_score(c["up"] / c["count"] if c.get("count") and "up" in c else None)

def build_shortlist(top=60, owned=False):
    """Stage 1: price history only for every stock; the best `top` uptrends go on to fundamentals + news.
    `owned`: the caller already began the pipeline job (a scheduled or manual run)."""
    if not build_lock.acquire(blocking=False):
        return
    total = len(UNIVERSE)
    mine = not owned and pipe.begin("scan", [("prices", total)])
    track = owned or mine
    try:
        progress.update(running=True, done=0, total=total, error="")
        if track:
            pipe.start("prices", total); pipe.log("log_prices_start", total=total)
        seen, got = [], 0
        for s in list(UNIVERSE):
            a = analyze(s, light=True)
            if a:
                got += 1
                seen.append((s, a))
            progress["done"] += 1
            if track:
                pipe.step("prices", s)
            time.sleep(SCAN_DELAY)
        if got < total // 2:
            progress["error"] = f"sirf {got}/{total} stock ka data mila: purani list rakhi hai"
            if track:
                pipe.log("log_prices_fail", "err", got=got, total=total); pipe.fail("prices", progress["error"])
            return
        stats = sector_table([a for _, a in seen]) if cfg()["sector_rules"] else None
        if stats:
            save("sector_stats", stats)
        found = [(shortlist_key(a, stats), s) for s, a in seen if not a["weak"]]
        save("shortlist", {"ts": time.time(), "count": got, "up": len(found), "symbols": [s for _, s in sorted(found, reverse=True)[:top]]})
        # old rankings stay until the deep analysis replaces them: the pages keep working during a scan
        if track:
            pipe.finish("prices"); pipe.log("log_prices_done", "ok", got=got, total=total, up=len(found))
    finally:
        progress["running"] = False
        build_lock.release()
        if mine:
            pipe.end(not progress["error"], progress["error"])

def full_scan():
    """The Scan button: prices for every stock, then the deep analysis of the shortlist, one job on the page."""
    held = load("holdings", {})
    horizons = list(HORIZONS)
    guess = len(set(CORE) | set(held) | set(load("watch", []))) + 60
    if not pipe.begin("scan", [("prices", len(UNIVERSE)), ("deep", guess * len(horizons))]):
        return
    try:
        build_shortlist(owned=True)
        if progress["error"]:
            pipe.end(False, progress["error"]); return
        names = shortlist(build=False)
        deep_pass(horizons, names)
        pipe.end(True)
    except Exception as e:
        pipe.log("log_error", "err", error=str(e)[:150]); pipe.end(False, str(e))

def deep_pass(horizons, names):
    """Fundamentals + news for the shortlist, once per horizon, with progress on the page."""
    total = len(names) * len(horizons)
    pipe.start("deep", total); pipe.log("log_deep_start", total=total, names=len(names))
    began, rows = time.time(), 0
    with fetch_cache():
        for h in horizons:
            rows += len(scan(h, names, lambda s: pipe.step("deep", s)))
    pipe.finish("deep"); pipe.log("log_deep_done", "ok", rows=rows, took=activity.clock_text(time.time() - began))

def start_build():
    threading.Thread(target=full_scan, daemon=True).start()

def shortlist(build=True):
    c = load("shortlist", None)
    if build and (not c or time.time() - c["ts"] > 86400) and not progress["running"]:
        start_build()  # the page never waits for 500 downloads
    return list(dict.fromkeys(CORE + list(load("holdings", {})) + load("watch", []) + (c["symbols"] if c else [])))

def scan(horizon, names=None, on_step=None):
    rows = []
    names = shortlist() if names is None else names
    if getattr(_ctx, "raw", None) is not None:
        for s in names:  # download all first, so the first stock is compared with the same peers as the last
            _fetch(s, False)
    for s in names:
        a = analyze(s, horizon)
        if a:
            rows.append(a)
        if on_step:
            on_step(s)
    if rows:
        save("scan:" + horizon, {"ts": time.time(), "rows": sorted(rows, key=lambda r: -r["score"])})
    return rows

def ranked(horizon):
    """Ranking for a page or the advice run. Never scans inside the call (that held a server thread for minutes and the page got HTTP 504):
    serves the saved ranking even when old, and starts a background scan when it is missing or old. [] when there is no ranking yet."""
    c = load("scan:" + horizon, {})
    rows = c.get("rows") if c else None
    if (not rows or time.time() - c["ts"] >= 43200) and not pipe.running() and not progress["running"]:
        start_build()
    return rows or []

def fee(side, value):
    return round(value * 0.0012 + (14.75 if side == "SELL" else 0), 2)  # estimate: STT, exchange, stamp, DP

ETF_PCT = 0.15  # index ETF and gold ETF each, as a share of the whole portfolio
MIN_ORDER = 1000  # smallest top-up once something is held: below this the charges are not worth it
WEAK_DAYS = 4  # in a weak market, buys inside these days share one allowance

def today():
    return datetime.now(IST).date()

def bought_recently():
    return sum(e["qty"] * e["price"] for e in load("ledger", [])
               if e["side"] == "BUY" and 0 <= (today() - datetime.fromtimestamp(e["ts"], IST).date()).days < WEAK_DAYS)

def plan(budget, horizon):
    """What to buy with `budget` rupees. ETF, stock and sector limits apply to the whole portfolio (holdings
    at cost + cash), so asking again after following the advice does not suggest the same thing twice.
    In a weak market only a share of the money goes in every WEAK_DAYS days."""
    rows = ranked(horizon)
    held, c = load("holdings", {}), cfg()
    cap = c["max_stock_pct"] / 100
    out, sectors, left = [], {}, budget
    core = [r for r in rows if r["sector"] == "ETF"]
    weak = any(r["symbol"] == "NIFTYBEES" and r.get("weak") for r in rows)
    cost = {s: h["qty"] * h["avg"] for s, h in held.items()}
    value = {}
    for s, amount in cost.items():
        sec = sector_of(s); value[sec] = value.get(sec, 0) + amount
    invested = sum(cost.values())
    total = invested + max(budget, load("cash", 0))  # a smaller typed budget is part of the recorded cash
    recent = bought_recently() if weak else 0
    pct = c["weak_deploy_pct"]
    if c["sector_rules"]:
        pct = min(pct, sector_rules.weak_share(pct, (load("sector_stats", None) or {}).get("breadth")))
    room_left = max(0, min(budget, pct / 100 * (budget + recent) - recent)) if weak else budget
    def add(r, amount):
        nonlocal left, room_left
        if r.get("breakout"):
            amount /= 2  # half size near the high: this entry is not covered by the backtest
        qty = int(max(0, min(amount, left, room_left)) // r["price"])
        if qty and not (held and qty * r["price"] < MIN_ORDER):
            paid = qty * r["price"]
            if r["sector"] == "ETF":
                r = {**r, "allocation": True}  # a fixed share of the portfolio, not a timed trade
            why = explain(r, limits={"etf_pct": ETF_PCT * 100})
            if r["sector"] != "ETF":
                if r["sector"] != "Other":
                    why.append({"tone": "info", **say("r_sector", sector=r["sector"], now=round((value.get(r["sector"], 0) + paid) / total * 100, 1), limit=c["max_sector_pct"])})
                why.append({"tone": "info", **say("r_size", qty=qty, amount=round(paid), cap=c["max_stock_pct"])})
                if r.get("max_corr") is not None:
                    why.append({"tone": "good", **say("r_apart", corr=r["max_corr"], limit=c["max_corr_pct"] / 100)})
            if weak:
                why.append({"tone": "warn", **say("r_weak_market")})
            out.append({**r, "qty": qty, "amount": round(paid, 2), "reasons": why})
            left -= paid; room_left -= paid
    skipped = []
    for r in core:  # top each ETF up to its share, never beyond
        # NIFTYBEES is the market yardstick and already has the weak-market allowance; other ETFs wait while below the 200-day average
        if c["etf_guard"] and r["symbol"] != "NIFTYBEES" and r.get("weak"):
            skipped.append({"symbol": r["symbol"], "reason": say("skip_etf_weak", sym=r["symbol"])})
            continue
        add(r, total * ETF_PCT - cost.get(r["symbol"], 0))
    picks = []
    money = min(left, room_left)
    slots = min(5, int(money // MIN_ORDER)) if held else 5  # later rounds: fewer orders, each worth its charges
    dearest = min(total * cap, money / slots) if held and slots else total * cap
    need = buy_score()
    for r in rows:
        if len(picks) >= slots:
            break
        room = r["sector"] == "Other" or c["max_sector_pct"] / 100 * total - value.get(r["sector"], 0) >= max(r["price"], MIN_ORDER if held else 0)
        if r["sector"] != "ETF" and r["score"] >= r.get("need", need) and r["state"] == "BUY" and r["symbol"] not in held and r["price"] <= dearest and room and (r["sector"] == "Other" or sectors.get(r["sector"], 0) < 1):
            match, complete = closest(r["symbol"], list(held) + [p["symbol"] for p in picks])
            if match and match["corr"] > c["max_corr_pct"] / 100:
                skipped.append({"symbol": r["symbol"], **match, "reason": say("skip_corr", other=match["with"], corr=match["corr"], limit=c["max_corr_pct"])})
                continue
            part = say("corr_partial")
            picks.append({**r, "max_corr": match["corr"] if match else None, **({} if complete else {"note": part["hi"], "note_en": part["en"]})}); sectors[r["sector"]] = 1
    share = min(total * cap, room_left / len(picks)) if picks else 0
    for r in picks:
        add(r, share if r["sector"] == "Other" else min(share, c["max_sector_pct"] / 100 * total - value.get(r["sector"], 0)))
    note = {"en": "", "hi": ""}
    if not rows:
        note = say("note_building")
    elif not out and budget >= MIN_ORDER:
        note = say("note_weak_market", days=WEAK_DAYS, pct=round(pct)) if weak and room_left < MIN_ORDER else say("note_nothing")
    return {"budget": budget, "horizon": horizon, "positions": out, "cash_left": round(left, 2), "min_score": need, "weak_market": weak, "building": not rows, "skipped": skipped[:10], "note": note["hi"], "note_en": note["en"]}

def update_levels(h, price):
    """Move the stop up as the price rises. It never moves down."""
    h["high"] = max(h.get("high", h["avg"]), price)
    z = HZ[horizon_of(h.get("horizon"))]
    h.setdefault("risk", h["avg"] - h["stop"] if h["stop"] < h["avg"] else h["avg"] * 0.12)
    if price >= h["avg"] + (h["target"] - h["avg"]) / 2:
        h["stop"] = max(h["stop"], h["avg"])  # half way to target: stop moves to cost
    if price >= h["avg"] + z["trail_at"] * h["risk"]:
        h["stop"] = max(h["stop"], h["avg"], round(h["high"] - z["trail"] * h["risk"], 2))  # trailing stop (tighter for short term)

def exit_signal(sym, h, price, score, week):
    """STOP, TARGET, WEAK (first week), WEAK_CONFIRMED or None. Also records the weak weeks on `h`."""
    weak = score is not None and sym not in ("NIFTYBEES", "GOLDBEES") and score < cfg()["sell_score"]
    h["weak_weeks"] = sorted(set(h.get("weak_weeks", [])) | {week})[-4:] if weak else []
    if price <= h["stop"]:
        return "STOP"
    if price >= h["target"]:
        return "TARGET"
    if weak:
        return "WEAK" if len(h["weak_weeks"]) < HZ[horizon_of(h.get("horizon"))]["confirm"] else "WEAK_CONFIRMED"
    return None

def after_target_sale(h, price):
    """A sale at or above the target raises the target and protects the cost."""
    if price >= h["target"]:
        h["target"] = round(price * HZ[horizon_of(h.get("horizon"))]["after_target"], 2); h["stop"] = max(h["stop"], h["avg"])

def start_levels(a, price, horizon):
    """Stop and target saved with a new holding."""
    z = HZ[horizon_of(horizon)]
    return {"horizon": horizon, "stop": a["stop"] if a and a["stop"] < price else round(price * z["fallback_stop"], 2), "score": a["score"] if a else None,
            "target": a["target1"] if a and a["target1"] > price else round(price * z["fallback_target"], 2)}

def review(owned=False):
    """Today's advice. `owned`: a scheduled run already began the job and its stages."""
    held = load("holdings", {})
    horizons = list(HORIZONS)
    names = shortlist()
    mine = not owned and pipe.begin("review", [("deep", max(1, len(names) * len(horizons))), ("advice", 1)])
    track = owned or mine
    try:
        out = _review(held, horizons, names, track)
    except Exception as e:
        if mine:
            pipe.log("log_error", "err", error=str(e)[:150]); pipe.end(False, str(e))
        raise
    if mine:
        pipe.end(True)
    return out

def _review(held, horizons, names, track):
    advice = []
    if track:
        deep_total = len(names) * len(horizons)
        pipe.start("deep", deep_total); pipe.log("log_deep_start", total=deep_total, names=len(names))
    began = time.time()
    with fetch_cache():
        scans = {h: {r["symbol"]: r for r in scan(h, names, (lambda s: pipe.step("deep", s)) if track else None)} for h in horizons}
    if track:
        pipe.finish("deep"); pipe.log("log_deep_done", "ok", rows=sum(len(v) for v in scans.values()), took=activity.clock_text(time.time() - began))
        pipe.start("advice", 1); pipe.log("log_advice_start")
    live = {x["symbol"].split(".")[0]: x.get("price") for x in (http(f"{MD}/quotes/bulk", {"symbols": list(held)}) or {}).get("quotes", [])} if held else {}
    for s, h in held.items():
        hz = horizon_of(h["horizon"])
        a = scans[hz].get(s) or analyze(s, hz)
        price = num(live.get(s)) or (a or {}).get("price")
        if not price:
            why = say("no_price")
            advice.append({"symbol": s, "action": "NO PRICE", "why": why["hi"], "why_en": why["en"]}); continue
        score = a["score"] if a else None
        update_levels(h, price)
        signal = exit_signal(s, h, price, score, f"{datetime.now(IST):%G-%V}")
        with lock:
            cur = load("holdings", {})
            if s in cur:
                cur[s].update(stop=max(cur[s]["stop"], h["stop"]), high=h["high"], risk=h["risk"], weak_weeks=h["weak_weeks"]); save("holdings", cur)
        if signal == "STOP":
            act, why = "SELL", say("stop_hit", stop=h["stop"])
            if price < h["avg"] * 0.7:
                gap = say("stop_gap")
                why = {k: why[k] + gap[k] for k in why}
        elif signal == "TARGET":
            act, why = "BOOK HALF", say("target_hit", target=h["target"])
        elif signal == "WEAK":
            act, why = "WEAK", say("weak_once", score=score)
        elif signal == "WEAK_CONFIRMED":
            others = [x for x in held if x != s]
            best = next((r for r in scans[hz].values() if r["state"] == "BUY" and r["symbol"] not in held and r["sector"] != "ETF"
                         and r["score"] >= score + 20 and not too_close(r["symbol"], others)), None)
            act, why = ("SWITCH", say("switch", score=score, best=best["symbol"], best_score=best["score"])) if best else ("SELL", say("weak_sell", score=score))
        elif score is not None and h.get("score") and h["score"] - score >= 20:
            act, why = "CHECK", say("check", old=h["score"], score=score)
        elif a and a["state"] == "BUY" and a["buy_low"] <= price <= a["buy_high"] and score >= max(70, a.get("need", buy_score())):
            act, why = "HOLD / ADD", say("hold_add")
        else:
            act, why = "HOLD", say("hold", score=score)
        advice.append({"symbol": s, "action": act, "why": why["hi"], "why_en": why["en"], "price": price, "pnl": round((price - h["avg"]) * h["qty"], 2)})
    for s in load("watch", []):
        w = scans["mid"].get(s) or analyze(s)
        if w and w["state"] == "BUY" and s not in held:
            m = too_close(s, held)
            why = say("watch_buy", low=w["buy_low"], high=w["buy_high"], score=w["score"])
            if m:
                also = say("watch_also", other=m["with"], corr=m["corr"])
                why = {k: why[k] + also[k] for k in why}
            advice.append({"symbol": s, "action": "WATCHLIST BUY", "why": why["hi"], "why_en": why["en"], "price": w["price"], "reasons": explain(w)})
    cash = load("cash", 0)
    buying = plan(cash, "mid") if cash >= 1500 else {}
    deploy = buying.get("positions", [])
    stocks = [s for s in held if sector_of(s) != "ETF"]
    pairs = []
    for i, x in enumerate(stocks):
        for y in stocks[i + 1:]:
            v = correlation(x, y)
            if v is not None and v > cfg()["max_corr_pct"] / 100:
                pairs.append({"a": x, "b": y, "corr": round(v, 2)})
    ideas = []
    for r in scans["mid"].values():
        if r["state"] == "BUY" and r["score"] >= r.get("need", buy_score()) and r["symbol"] not in held and not too_close(r["symbol"], list(held) + [i["symbol"] for i in ideas]):
            ideas.append({**r, "reasons": explain(r)})
        if len(ideas) == 3:
            break
    out = {"time": datetime.now(IST).strftime("%d %b %H:%M"), "ts": time.time(), "advice": advice, "deploy": deploy, "deploy_note": buying.get("note", ""),
           "deploy_note_en": buying.get("note_en", ""), "pairs": pairs, "ideas": ideas}
    save("advice", out)
    lang = "en" if cfg().get("lang") == "en" else "hi"
    why_of = lambda r: (" Why: " if lang == "en" else " Kyun: ") + "; ".join(x[lang] for x in r["reasons"] if x["tone"] == "good")[:260]
    similar = "both may fall together" if lang == "en" else "dono ek saath gir sakte hain"
    text = "\n".join([f"Invest Guide {out['time']}"] + [f"{x['action']} {x['symbol']} @ {x.get('price', '-')}: {x['why_en'] if lang == 'en' else x['why']}" for x in advice]
                     + [f"IDEA {r['symbol']} buy {r['buy_low']}-{r['buy_high']}, target {r['target1']}, stop {r['stop']}.{why_of(r)}" for r in ideas]
                     + [f"{'SIMILAR' if lang == 'en' else 'EK JAISE'}: {p['a']} + {p['b']} ({p['corr']}): {similar}" for p in pairs]
                     + [f"CASH: {r['symbol']} x{r['qty']} = Rs {r['amount']}" for r in deploy]
                     + ([f"CASH: {out['deploy_note_en'] if lang == 'en' else out['deploy_note']}"] if out["deploy_note"] else []))
    r = http(f"{NT}/notification/notify", {"title": "Stockky Invest", "message": text, "channel": "telegram", "urgency": "normal"})
    delivered = bool(r and r.get("delivered"))
    save("telegram", {"time": out["time"], "ok": delivered, "note": str((r or {}).get("note") or "notification service se jawab nahi")[:200]})
    if track:
        pipe.finish("advice"); pipe.log("log_advice_done", "ok", n=len(advice), m=len(deploy) + len(ideas))
        if delivered:
            pipe.log("log_telegram_ok", "ok")
        else:
            pipe.log("log_telegram_fail", "warn", note=str((r or {}).get("note") or "no answer from the notification service")[:120])
    return out

def due(now, done):
    """Latest slot that started in the last 45 minutes and has not run today."""
    if now.weekday() >= 5:
        return None
    mins = now.hour * 60 + now.minute
    for s in sorted(cfg()["slots"].split(","), reverse=True):
        h, m = map(int, s.split(":"))
        if 0 <= mins - (h * 60 + m) <= 45:
            key = f"{now:%F} {s}"
            return key if key != done else None

def next_slot(now, slots):
    """The next weekday slot after `now`: {"at": "HH:MM", "day": "YYYY-MM-DD", "in_s": seconds}."""
    times = sorted(tuple(map(int, x.split(":"))) for x in slots.split(","))
    for add_days in range(8):
        day = now + timedelta(days=add_days)
        if day.weekday() >= 5:
            continue
        for h, m in times:
            at = day.replace(hour=h, minute=m, second=0, microsecond=0)
            if at > now:
                return {"at": f"{h:02d}:{m:02d}", "day": f"{at:%F}", "in_s": int((at - now).total_seconds())}
    return None

def run_auto(slot):
    """A scheduled run as one job: price scan when the list is stale, deep analysis, advice."""
    c = load("shortlist", {})
    stale = time.time() - c.get("ts", 0) > 6 * 3600
    held = load("holdings", {})
    horizons = list(HORIZONS)
    names = list(dict.fromkeys(CORE + list(held) + load("watch", []) + c.get("symbols", [])))
    stages = ([("prices", len(UNIVERSE))] if stale else []) + [("deep", max(1, len(names) * len(horizons))), ("advice", 1)]
    if not pipe.begin("auto", stages):
        return
    pipe.log("log_auto_start", slot=slot)
    try:
        if stale:
            build_shortlist(owned=True)
        m = http(f"{MD}/market/session") or {}
        if m.get("closed") or m.get("calendar_holiday"):
            pipe.log("log_market_closed", "warn")
        else:
            review(owned=True)
        fill_peers()  # after the advice, so it never delays it
        pipe.end(True)
    except Exception as e:
        print("review failed:", e)
        pipe.log("log_error", "err", error=str(e)[:150]); pipe.end(False, str(e))

def scheduler():
    while True:
        try:
            key = due(datetime.now(IST), load("last_run", ""))
            if key:
                save("last_run", key)
                run_auto(key.split()[-1])
        except Exception as e:  # one bad run or a bad slots setting must not end the scheduler for good
            print("scheduler error:", e)
        time.sleep(20)

def admin(authorization: str = Header(default="")):
    try:
        c = session_keys.decode(authorization.split(" ", 1)[1].strip(), ("real-trade", "position-stocks"), legacy=(os.getenv("SESSION_SECRET", "") or "").strip(), options={"require": ["exp"]})
    except Exception:
        raise HTTPException(401, "admin login required")
    if c.get("admin", True) is not True or c.get("role", "admin") != "admin" or not (isinstance(c.get("sub"), str) and c["sub"].strip() or c.get("admin") is True):
        raise HTTPException(403, "admin only")

app = FastAPI(on_startup=[lambda: threading.Thread(target=scheduler, daemon=True).start()])
A = [Depends(admin)]

@app.get("/health")
def health(): return {"status": "ok"}

@app.get("/state", dependencies=A)
def state(): return {"holdings": load("holdings", {}), "advice": load("advice", None), "cash": round(load("cash", 0), 2),
            "realized": round(load("realized", 0), 2), "watch": load("watch", []),
            "fees": round(load("fees", 0), 2), "telegram": load("telegram", None), "ledger": load("ledger", [])[-30:][::-1], "settings": cfg(), "universe": {"total": len(UNIVERSE), "scanned": load("shortlist", {}).get("count", 0), "at": load("shortlist", {}).get("ts"), **progress},
            "dividends": round(load("dividends", 0), 2), "net": round(load("realized", 0) + load("dividends", 0) - load("fees", 0), 2)}

@app.post("/scan", dependencies=A)
def start_scan():
    if progress["running"] or pipe.running():
        raise HTTPException(409, "Scan pehle se chal raha hai")
    start_build()
    return {"started": True}

@app.post("/review", dependencies=A)
def run_review():
    if pipe.running():
        raise HTTPException(409, "Ek kaam pehle se chal raha hai")
    threading.Thread(target=lambda: _safe(review), daemon=True).start()
    return {"started": True}

def _safe(job):
    try:
        job()
    except Exception as e:
        print("background job failed:", e)

@app.get("/activity", dependencies=A)
def get_activity():
    """Live pipeline for the page: stages, progress, time left, log, next scheduled run and how fresh the data is."""
    sl, mid, adv = load("shortlist", {}), load("scan:mid", {}), load("advice", None) or {}
    return {**pipe.snapshot(), "next_run": next_slot(datetime.now(IST), cfg()["slots"]), "telegram": load("telegram", None),
            "fresh": {"prices_at": sl.get("ts"), "stocks_ok": sl.get("count"), "stocks_total": len(UNIVERSE), "ranking_at": mid.get("ts"), "advice_at": adv.get("ts")}}

@app.get("/ledger", dependencies=A)
def full_ledger(): return load("ledger", [])

STOCK_SIDES = ("BUY", "SELL", "SPLIT", "BONUS")
TOTALS = ("cash", "realized", "fees", "dividends")

def snapshot(*keys):
    """State that /undo puts back; the ledger is always part of it."""
    return {**{k: load(k, {} if k == "holdings" else 0) for k in keys}, "ledger": load("ledger", [])}

def replay(entries):
    """Position, cash effect, booked profit and charges of ONE stock's entries, in order."""
    qty, avg, cash, realized, fees = 0, 0, 0, 0, 0
    for e in entries:
        side = e["side"]
        if side == "BUY":
            avg = round((avg * qty + e["price"] * e["qty"]) / (qty + e["qty"]), 2); qty += e["qty"]
        elif side == "SELL":
            if e["qty"] > qty:
                raise ValueError("Isse aage ki SELL me share kam pad jayenge. Pehle wo SELL delete karo")
            qty -= e["qty"]; realized += (e["price"] - avg) * e["qty"]
        else:
            new = int(qty * e["factor"] + 1e-9)  # fractional shares are paid out by the company, not held
            if not new:
                raise ValueError(f"{side} ke waqt holding nahi banti. Delete kar rahe ho to pehle {side} entry delete karo; record kar rahe ho to date khali chhodo")
            avg, qty = round(avg * qty / new, 2), new
        if side in ("BUY", "SELL"):
            charge = fee(side, e["qty"] * e["price"]); fees += charge
            cash += (-1 if side == "BUY" else 1) * e["qty"] * e["price"] - charge
        if not qty:
            avg = 0
    return {"qty": qty, "avg": avg, "cash": cash, "realized": realized, "fees": fees}

def rework(symbol, before, after):
    """New totals and holding after this stock's entries change from `before` to `after`. Caller holds the lock."""
    held = load("holdings", {}); h = held.get(symbol)
    try:
        old = replay([e for e in before if e["symbol"] == symbol and e["side"] in STOCK_SIDES])
        if old["qty"] != (h["qty"] if h else 0) or (h and abs(old["avg"] - h["avg"]) > 0.01):
            raise ValueError(f"{symbol} ki history poori nahi hai (holding aur ledger match nahi karte), isliye kuch nahi badla")
        new = replay([e for e in after if e["symbol"] == symbol and e["side"] in STOCK_SIDES])
    except ValueError as err:
        raise HTTPException(400, str(err))
    totals = {k: round(load(k, 0) + new[k] - old[k], 2) for k in ("cash", "realized", "fees")}
    return held, h, new, totals

def scale(h, factor):
    """Move price levels to the new share scale after a split / bonus."""
    for k in ("stop", "target", "high", "risk"):
        if h.get(k):
            h[k] = round(h[k] / factor, 2)

def parse_date(text):
    """'YYYY-MM-DD' -> midnight IST of that day; None if blank."""
    if not text:
        return None
    try:
        day = datetime.strptime(str(text).strip(), "%Y-%m-%d").replace(tzinfo=IST)
    except ValueError:
        raise HTTPException(400, "date YYYY-MM-DD me likho")
    if day > datetime.now(IST) or day.year < 1990:
        raise HTTPException(400, "Aage ki ya bahut purani date nahi chalegi (split / bonus ex-date aane par record karo)")
    return day

def unique_ts(ledger, ts):
    """ts identifies an entry, so two entries must never share it."""
    used = {x["ts"] for x in ledger}
    while ts in used:
        ts += 0.001
    return ts

def ts_on(day, side):
    """Split / bonus apply from the start of the ex-date, everything else at market open."""
    return day.timestamp() + (0 if side in ("SPLIT", "BONUS") else 9.25 * 3600)

def find_entry(ledger, d):
    e = next((x for x in ledger if x["ts"] == d.get("ts") and all(x[k] == d[k] for k in ("symbol", "side") if k in d)), None)
    if not e: raise HTTPException(404, "Entry nahi mili, refresh karo")
    return e

def settle(held, symbol, h, new, default):
    """Write a reworked position into `held`; stop / target of an existing holding are kept."""
    if not new["qty"]:
        held.pop(symbol, None)
        return
    if h is None:
        h = default
    elif h.get("avg") != new["avg"]:
        h.pop("risk", None)
    h.update(qty=new["qty"], avg=new["avg"]); held[symbol] = h

def basic_holding(avg):
    return {"horizon": "mid", "score": None, "stop": round(avg * 0.88, 2), "target": round(avg * 1.2, 2)}

def change_date(d: dict):
    day = parse_date(d.get("date"))
    if not day: raise HTTPException(400, "nayi date YYYY-MM-DD me likho")
    with lock:
        ledger = load("ledger", [])
        e = find_entry(ledger, d)
        rest = [x for x in ledger if x is not e]
        after = sorted(rest + [{**e, "ts": unique_ts(rest, ts_on(day, e["side"]))}], key=lambda x: x["ts"])
        snap = snapshot("holdings", *TOTALS)
        if e["side"] in STOCK_SIDES:
            s = e["symbol"]
            held, h, new, totals = rework(s, ledger, after)
            settle(held, s, h, new, e.get("meta") or basic_holding(new["avg"]))
            for k, v in totals.items(): save(k, v)
            save("holdings", held)
        save("undo", snap); save("ledger", after)
    return {"ok": True}

def delete_entry(d: dict):
    with lock:
        ledger = load("ledger", [])
        e = find_entry(ledger, d)
        rest = [x for x in ledger if x is not e]
        snap = snapshot("holdings", *TOTALS)
        if e["side"] in STOCK_SIDES:
            s = e["symbol"]
            held, h, new, totals = rework(s, ledger, rest)
            if not new["qty"]:
                held.pop(s, None)
            else:
                later = any(x["symbol"] == s and x["side"] in STOCK_SIDES and x["ts"] > e["ts"] for x in rest)
                if h is None:  # a deleted SELL brings a closed position back
                    h = e.get("meta") or basic_holding(new["avg"])
                elif e["side"] == "SELL" and e.get("meta") and not later and e["price"] >= e["meta"]["target"]:
                    h.update(stop=e["meta"]["stop"], target=e["meta"]["target"])  # that SELL had moved them
                elif e["side"] in ("SPLIT", "BONUS"):
                    scale(h, 1 / e["factor"])
                elif h["avg"] != new["avg"]:
                    h.pop("risk", None)
                h.update(qty=new["qty"], avg=new["avg"]); held[s] = h
            save("holdings", held)
        else:
            amount = e["price"] if e["side"] == "WITHDRAW" else -e["price"]
            totals = {"cash": round(load("cash", 0) + amount, 2)}
            if e["side"] == "DIVIDEND":
                totals["dividends"] = round(load("dividends", 0) - e["price"], 2)
        for k, v in totals.items(): save(k, v)
        save("undo", snap); save("ledger", rest)
    return {"ok": True}

def corporate(c: dict):
    s, kind = str(c.get("symbol") or "").upper().strip(), c.get("type")
    a, b = num_text(c.get("new")), num_text(c.get("old"))
    if not s or kind not in ("SPLIT", "BONUS") or not a or not b:
        raise HTTPException(400, "symbol, type aur ratio ke dono number bharo")
    factor = (a + b) / b if kind == "BONUS" else a / b
    if factor == 1:
        raise HTTPException(400, "Split me naye aur purane share alag hone chahiye")
    picked = parse_date(c.get("date"))
    day = picked or datetime.now(IST)
    with lock:
        if s not in load("holdings", {}):
            raise HTTPException(400, f"{s} abhi holding me nahi hai")
        ledger = load("ledger", [])
        if any(x["side"] == kind and x["symbol"] == s and datetime.fromtimestamp(x["ts"], IST).date() == day.date() for x in ledger):
            raise HTTPException(400, f"{s} ka {kind} is date par pehle se record hai")
        entry = {"ts": unique_ts(ledger, day.timestamp()), "symbol": s, "side": kind, "qty": 0, "price": 0, "factor": factor, "ratio": f"{a:g}:{b:g}"}
        after = sorted(ledger + [entry], key=lambda x: x["ts"])
        snap = snapshot("holdings", *TOTALS)
        held, h, new, totals = rework(s, ledger, after)
        scale(h, factor); h.update(qty=new["qty"], avg=new["avg"])
        for k, v in totals.items(): save(k, v)
        save("undo", snap); save("holdings", held); save("ledger", after)
    return held

def money(kind, amount, symbol=""):
    if amount > 1e10:
        raise HTTPException(400, "amount bahut bada hai")
    with lock:
        cash, div = load("cash", 0), load("dividends", 0)
        if kind == "WITHDRAW" and amount > cash + 0.005:
            raise HTTPException(400, "Cash se zyada nahi nikal sakte")
        save("undo", snapshot("cash", "dividends"))
        save("cash", round(cash + (-amount if kind == "WITHDRAW" else amount), 2))
        if kind == "DIVIDEND":
            save("dividends", div + amount)
        ledger = load("ledger", [])
        save("ledger", ledger + [{"ts": unique_ts(ledger, time.time()), "symbol": symbol, "side": kind, "qty": 0, "price": amount}])
    return {"cash": load("cash", 0)}

@app.post("/money", dependencies=A)
def add_money(m: dict):
    v = num(m.get("amount"))
    if m.get("type") not in ("WITHDRAW", "DIVIDEND") or not v or v <= 0:
        raise HTTPException(400, "type aur amount sahi bharo")
    return money(m["type"], v, str(m.get("symbol") or "").upper().strip())

@app.put("/settings", dependencies=A)
def set_settings(changes: dict):
    new = {}
    for k, v in changes.items():
        if k == "slots":
            parts = [x.strip() for x in str(v).split(",")]
            if not all(len(x) == 5 and x[2] == ":" and x[:2].isdigit() and x[3:].isdigit() and int(x[:2]) < 24 and int(x[3:]) < 60 for x in parts):
                raise HTTPException(400, "slots HH:MM me, comma se alag")
            new[k] = ",".join(parts)
        elif k == "lang" and v in ("en", "hi"):
            new[k] = v
        elif k in ("max_stock_pct", "max_sector_pct", "weak_deploy_pct", "sell_score", "slab_pct", "max_corr_pct", "entry_guard", "breakout", "adaptive_score", "quality_gate", "market_strength", "etf_guard", "sector_rules") and num(v) is not None and 0 <= v <= 100:
            new[k] = v
        else:
            raise HTTPException(400, f"{k}: value galat (0 se 100)")
    with lock:
        save("settings", {**load("settings", {}), **new})
    return cfg()

@app.get("/plan", dependencies=A)
def get_plan(budget: float = 10000, horizon: str = "mid"):
    ok = budget == budget and abs(budget) != float("inf")  # nan / inf would crash the share count
    return plan(min(max(budget, 0), 1e9) if ok else 0, horizon_of(horizon))

@app.get("/analyze/{symbol}", dependencies=A)
def get_one(symbol: str, horizon: str = "mid"):
    a = analyze(symbol.upper().strip(), horizon_of(horizon))
    if not a: raise HTTPException(404, "Data nahi mila (200 din ki history chahiye)")
    match, complete = closest(a["symbol"], load("holdings", {}))
    return {**a, "similar": match, "note": None if complete else "correlation poora check nahi ho saka (data kam)"}

@app.post("/trade", dependencies=A)
def trade(t: dict):
    try:
        s, side, qty, price = t["symbol"].upper().strip(), t["side"], int(t["qty"]), float(t["price"])
        assert s and qty > 0 and price > 0 and side in ("BUY", "SELL")
    except Exception:
        raise HTTPException(400, "symbol, qty aur price sahi bharo")
    hz = horizon_of(t.get("horizon"))
    day = parse_date(t.get("date"))
    if day and day.date() == datetime.now(IST).date():
        day = None
    a = analyze(s, hz) if side == "BUY" else None
    with lock:
        held = load("holdings", {}); h = held.get(s)
        snap = snapshot("holdings", "cash", "realized", "fees")
        ledger = load("ledger", [])
        entry = {"ts": unique_ts(ledger, ts_on(day, side) if day else time.time()), "symbol": s, "side": side, "qty": qty, "price": price}
        start = start_levels(a, price, hz)
        if day:  # past trade: put it in its place and rework this stock
            if side == "SELL" and h:
                entry["meta"] = {k: h[k] for k in ("horizon", "stop", "target", "score", "high", "risk") if k in h}
            after = sorted(ledger + [entry], key=lambda x: x["ts"])
            held, h, new, totals = rework(s, ledger, after)
            settle(held, s, h, new, start)
            for k, v in totals.items(): save(k, v)
            save("undo", snap); save("holdings", held); save("ledger", after)
            return held
        if side == "BUY":
            old = h or {"qty": 0, "avg": 0, **start}
            old["avg"] = round((old["avg"] * old["qty"] + price * qty) / (old["qty"] + qty), 2); old["qty"] += qty; held[s] = old
        else:
            if not h or qty > h["qty"]: raise HTTPException(400, "Itne share holding me nahi hain")
            entry["meta"] = {k: h[k] for k in ("horizon", "stop", "target", "score", "high", "risk") if k in h}  # restored if this SELL is deleted
            h["qty"] -= qty
            save("realized", snap["realized"] + (price - h["avg"]) * qty)
            after_target_sale(h, price)
            if not h["qty"]: del held[s]
        save("undo", snap); charge = fee(side, qty * price); save("fees", snap["fees"] + charge)
        save("cash", round(snap["cash"] + (-1 if side == "BUY" else 1) * qty * price - charge, 2))
        save("holdings", held); save("ledger", load("ledger", []) + [entry])
    return held

@app.put("/holding/{symbol}", dependencies=A)
def edit(symbol: str, e: dict):
    symbol = symbol.upper().strip()
    with lock:
        held = load("holdings", {})
        if symbol not in held: raise HTTPException(404, "not held")
        for k in ("stop", "target"):
            if num(e.get(k)) and e[k] > 0: held[symbol][k] = e[k]
        save("holdings", held)
    return held

@app.post("/undo", dependencies=A)
def undo():
    with lock:
        u = load("undo", None)
        if not u: raise HTTPException(400, "Undo karne ko kuch nahi")
        for k, v in u.items(): save(k, v)
        if "ledger" not in u:  # snapshot written by the previous version
            save("ledger", load("ledger", [])[:-1])
        save("undo", None)
    return {"ok": True}

app.post("/ledger/delete", dependencies=A)(delete_entry)
app.post("/corporate", dependencies=A)(corporate)
app.post("/ledger/date", dependencies=A)(change_date)

@app.get("/tax", dependencies=A)
def tax_estimate(fy: int = 0):
    now = datetime.now(IST)
    fy = fy or (now.year if now.month >= 4 else now.year - 1)
    if not tax.FIRST_FY <= fy <= now.year:
        raise HTTPException(400, f"FY {tax.FIRST_FY}-{(tax.FIRST_FY + 1) % 100} se pehle ke rates alag the, yahan nahi hain")
    with lock:
        return tax.report(load("ledger", []), load("holdings", {}), fy, cfg()["slab_pct"])

@app.post("/cash", dependencies=A)
def add_cash(c: dict):
    v = num(c.get("amount"))
    if not v: raise HTTPException(400, "amount bharo")
    return money("DEPOSIT" if v > 0 else "WITHDRAW", abs(v))

@app.post("/watch/{symbol}", dependencies=A)
def watch(symbol: str):
    with lock:
        s, w = symbol.upper().strip(), load("watch", [])
        save("watch", [x for x in w if x != s] if s in w else w + [s])
    return {"watch": load("watch", [])}

@app.get("/ideas", dependencies=A)
def ideas(horizon: str = "mid"):
    return [{**r, "reasons": explain(r)} for r in ranked(horizon_of(horizon))[:15]]
