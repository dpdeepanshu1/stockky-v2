"""invest-service: mid/long term investing guide. ADVISORY ONLY, never places an order."""
import json, os, sqlite3, statistics, threading, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from fastapi import Depends, FastAPI, Header, HTTPException
import session_keys
import tax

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
SCAN_DELAY = float(os.getenv("INVEST_SCAN_DELAY", "0.35"))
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

def http(url, body=None, timeout=45):
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except Exception:
        return None

def num(x):
    return float(x) if isinstance(x, (int, float)) and x == x else None

def num_text(x):
    """Positive number from a form field, else None."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if 0 < v < 100000 else None

def cfg():
    return {"max_stock_pct": 20, "max_sector_pct": 25, "weak_deploy_pct": 35, "sell_score": 45, "slab_pct": 30, "max_corr_pct": 70, "slots": ",".join(SLOTS), **load("settings", {})}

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
        remember_returns(sym, [x for x in (http(f"{MD}/history/{q}?period=2y") or {}).get("candles", []) if num(x.get("close"))])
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
    if UNIVERSE.get(sym) == "ETF":
        return None, True
    found, complete = None, True
    for o in others:
        if o == sym or UNIVERSE.get(o) == "ETF":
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

def analyze(sym, horizon="mid", light=False):
    q = urllib.parse.quote(sym, safe="")
    c = [x for x in (http(f"{MD}/history/{q}?period=2y") or {}).get("candles", []) if num(x.get("close"))]
    if len(c) < 200:
        return None
    remember_returns(sym, c)
    etf = UNIVERSE.get(sym) == "ETF"
    f = {} if etf or light else (http(f"{MD}/fundamentals/{q}") or {})
    n = {} if etf or light else (http(f"{AN}/news/analyze/{q}", timeout=60) or {})
    return score_series(sym, [x["close"] for x in c], [x["high"] for x in c], [x["low"] for x in c], horizon, f, n)

def score_series(sym, cl, highs, lows, horizon="mid", f=None, n=None, cap_unknown=True):
    """Score and price levels from at least 200 daily bars. The app and backtest.py both use this."""
    f, n = f or {}, n or {}
    p, s50, s200 = cl[-1], sum(cl[-50:]) / 50, sum(cl[-200:]) / 200
    atr = sum(h - low for h, low in zip(highs[-14:], lows[-14:])) / 14
    etf = UNIVERSE.get(sym) == "ETF"
    year = cl[-252:]
    peak, dd = year[0], 0
    for v in year:
        peak = max(peak, v); dd = max(dd, 1 - v / peak)
    trend = 25 * (p > s200) + 25 * (s50 > s200) + 25 * (p > cl[-63]) + 25 * (p > cl[-252 if len(cl) >= 252 else 0])
    parts = {"trend": trend, "risk": max(0, 100 - dd * 250)}
    def add(name, key, fn):
        v = num(f.get(key))
        if v is not None:
            parts[name] = max(0, min(100, fn(v)))
    add("roe", "roe", lambda v: v * 4)
    add("roce", "roce", lambda v: v * 4)
    add("debt", "debt_to_equity", lambda v: 100 - v * 40)
    add("sales", "revenue_growth", lambda v: 30 + v * 3)
    add("profit", "earnings_growth", lambda v: 30 + v * 2.5)
    add("value", "pe_ratio", lambda v: 110 - v * 1.5 if v > 0 else 10)
    add("pledge", "promoter_pledging", lambda v: 100 - v * 2)
    if num(n.get("news_score")) is not None and n.get("headline_count"):
        parts["news"] = n["news_score"]
    w = {"trend": 3, "news": 1} if horizon == "mid" else {"roe": 2, "roce": 2, "profit": 2, "sales": 2, "value": 2}
    score = sum(v * w.get(k, 1) for k, v in parts.items()) / sum(w.get(k, 1) for k in parts)
    if cap_unknown and not etf and not f.get("roe"):
        score = min(score, 60)  # fundamentals unknown: never a top pick
    anchor = min(p, s50)
    lo, hi = max(anchor - atr, s200), max(anchor + 0.5 * atr, s200 * 1.02)
    stop = max(lo - (2.5 if horizon == "mid" else 4) * atr, lo * (0.88 if horizon == "mid" else 0.82))
    risk = (lo + hi) / 2 - stop
    return {"symbol": sym, "sector": UNIVERSE.get(sym, "Other"), "price": round(p, 2), "score": round(score), "buy_low": round(lo, 2), "buy_high": round(hi, 2),
            "stop": round(stop, 2), "target1": round(hi + 2 * risk, 2), "target2": round(hi + 3.5 * risk, 2),
            "weak": p < s200, "state": "WAIT" if p < s200 else "BUY" if p <= hi * 1.005 else "WAIT", "parts": {k: round(v) for k, v in parts.items()}}

def build_shortlist(top=60):
    """Stage 1: price history only for every stock; the best `top` uptrends go on to fundamentals + news."""
    if not build_lock.acquire(blocking=False):
        return
    try:
        progress.update(running=True, done=0, total=len(UNIVERSE), error="")
        found, got = [], 0
        for s in list(UNIVERSE):
            a = analyze(s, light=True)
            if a:
                got += 1
                if not a["weak"]:
                    found.append((a["parts"]["trend"] + a["parts"]["risk"], s))
            progress["done"] += 1
            time.sleep(SCAN_DELAY)
        if got < len(UNIVERSE) // 2:
            progress["error"] = f"sirf {got}/{len(UNIVERSE)} stock ka data mila: purani list rakhi hai"
            return
        save("shortlist", {"ts": time.time(), "count": got, "symbols": [s for _, s in sorted(found, reverse=True)[:top]]})
        save("scan:mid", {}); save("scan:long", {})
    finally:
        progress["running"] = False
        build_lock.release()

def start_build():
    threading.Thread(target=build_shortlist, daemon=True).start()

def shortlist():
    c = load("shortlist", None)
    if (not c or time.time() - c["ts"] > 86400) and not progress["running"]:
        start_build()  # the page never waits for 500 downloads
    return list(dict.fromkeys(CORE + list(load("holdings", {})) + load("watch", []) + (c["symbols"] if c else [])))

def scan(horizon):
    rows = [a for a in (analyze(s, horizon) for s in shortlist()) if a]
    if rows:
        save("scan:" + horizon, {"ts": time.time(), "rows": sorted(rows, key=lambda r: -r["score"])})
    return rows

def ranked(horizon):
    c = load("scan:" + horizon, {})
    return c["rows"] if c and time.time() - c["ts"] < 43200 else scan(horizon)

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
        sec = UNIVERSE.get(s, "Other"); value[sec] = value.get(sec, 0) + amount
    invested = sum(cost.values())
    total = invested + max(budget, load("cash", 0))  # a smaller typed budget is part of the recorded cash
    recent = bought_recently() if weak else 0
    room_left = max(0, min(budget, c["weak_deploy_pct"] / 100 * (budget + recent) - recent)) if weak else budget
    def add(r, amount):
        nonlocal left, room_left
        qty = int(max(0, min(amount, left, room_left)) // r["price"])
        if qty and not (held and qty * r["price"] < MIN_ORDER):
            out.append({**r, "qty": qty, "amount": round(qty * r["price"], 2)})
            left -= qty * r["price"]; room_left -= qty * r["price"]
    for r in core:  # top each ETF up to its share, never beyond
        add(r, total * ETF_PCT - cost.get(r["symbol"], 0))
    picks, skipped = [], []
    money = min(left, room_left)
    slots = min(5, int(money // MIN_ORDER)) if held else 5  # later rounds: fewer orders, each worth its charges
    dearest = min(total * cap, money / slots) if held and slots else total * cap
    for r in rows:
        if len(picks) >= slots:
            break
        room = r["sector"] == "Other" or c["max_sector_pct"] / 100 * total - value.get(r["sector"], 0) >= max(r["price"], MIN_ORDER if held else 0)
        if r["sector"] != "ETF" and r["score"] >= 65 and r["state"] == "BUY" and r["symbol"] not in held and r["price"] <= dearest and room and (r["sector"] == "Other" or sectors.get(r["sector"], 0) < 1):
            match, complete = closest(r["symbol"], list(held) + [p["symbol"] for p in picks])
            if match and match["corr"] > c["max_corr_pct"] / 100:
                skipped.append({"symbol": r["symbol"], **match})
                continue
            picks.append(r if complete else {**r, "note": "correlation poora check nahi ho saka (data kam)"}); sectors[r["sector"]] = 1
    share = min(total * cap, room_left / len(picks)) if picks else 0
    for r in picks:
        add(r, share if r["sector"] == "Other" else min(share, c["max_sector_pct"] / 100 * total - value.get(r["sector"], 0)))
    note = ""
    if not out and budget >= MIN_ORDER:
        note = (f"Market kamzor hai: {WEAK_DAYS} din me {c['weak_deploy_pct']:g}% paisa hi lagta hai, abhi cash rakho" if weak and room_left < MIN_ORDER
                else "Abhi koi naya kharid nahi: hisse poore hain ya koi stock buy shart par nahi. Cash rakho")
    return {"budget": budget, "horizon": horizon, "positions": out, "cash_left": round(left, 2), "weak_market": weak, "skipped": skipped[:10], "note": note}

def update_levels(h, price):
    """Move the stop up as the price rises. It never moves down."""
    h["high"] = max(h.get("high", h["avg"]), price)
    h.setdefault("risk", h["avg"] - h["stop"] if h["stop"] < h["avg"] else h["avg"] * 0.12)
    if price >= h["avg"] + (h["target"] - h["avg"]) / 2:
        h["stop"] = max(h["stop"], h["avg"])  # half way to target: stop moves to cost
    if price >= h["avg"] + 1.5 * h["risk"]:
        h["stop"] = max(h["stop"], h["avg"], round(h["high"] - 1.2 * h["risk"], 2))  # trailing stop

def exit_signal(sym, h, price, score, week):
    """STOP, TARGET, WEAK (first week), WEAK_CONFIRMED or None. Also records the weak weeks on `h`."""
    weak = score is not None and sym not in ("NIFTYBEES", "GOLDBEES") and score < cfg()["sell_score"]
    h["weak_weeks"] = sorted(set(h.get("weak_weeks", [])) | {week})[-4:] if weak else []
    if price <= h["stop"]:
        return "STOP"
    if price >= h["target"]:
        return "TARGET"
    if weak:
        return "WEAK" if len(h["weak_weeks"]) < 2 else "WEAK_CONFIRMED"
    return None

def after_target_sale(h, price):
    """A sale at or above the target raises the target and protects the cost."""
    if price >= h["target"]:
        h["target"] = round(price * 1.15, 2); h["stop"] = max(h["stop"], h["avg"])

def start_levels(a, price, horizon):
    """Stop and target saved with a new holding."""
    return {"horizon": horizon, "stop": a["stop"] if a and a["stop"] < price else round(price * 0.88, 2), "score": a["score"] if a else None,
            "target": a["target1"] if a and a["target1"] > price else round(price * 1.2, 2)}

def review():
    held, advice = load("holdings", {}), []
    scans = {h: {r["symbol"]: r for r in scan(h)} for h in {"mid"} | {x["horizon"] for x in held.values()}}
    live = {x["symbol"].split(".")[0]: x.get("price") for x in (http(f"{MD}/quotes/bulk", {"symbols": list(held)}) or {}).get("quotes", [])} if held else {}
    for s, h in held.items():
        a = scans[h["horizon"]].get(s) or analyze(s, h["horizon"])
        price = num(live.get(s)) or (a or {}).get("price")
        if not price:
            advice.append({"symbol": s, "action": "NO PRICE", "why": "Price nahi mila"}); continue
        score = a["score"] if a else None
        update_levels(h, price)
        signal = exit_signal(s, h, price, score, f"{datetime.now(IST):%G-%V}")
        with lock:
            cur = load("holdings", {})
            if s in cur:
                cur[s].update(stop=max(cur[s]["stop"], h["stop"]), high=h["high"], risk=h["risk"], weak_weeks=h["weak_weeks"]); save("holdings", cur)
        if signal == "STOP":
            act, why = "SELL", f"Stop {h['stop']} toot gaya"
            if price < h["avg"] * 0.7:
                why += ". Bahut bada fark hai: split / bonus hua ho to pehle use record karo"
        elif signal == "TARGET":
            act, why = "BOOK HALF", f"Target {h['target']} mil gaya"
        elif signal == "WEAK":
            act, why = "WEAK", f"Score {score} kamzor. Agle hafte bhi aisa raha to bechna"
        elif signal == "WEAK_CONFIRMED":
            others = [x for x in held if x != s]
            best = next((r for r in scans[h["horizon"]].values() if r["state"] == "BUY" and r["symbol"] not in held and r["sector"] != "ETF"
                         and r["score"] >= score + 20 and not too_close(r["symbol"], others)), None)
            act, why = ("SWITCH", f"Kamzor score {score}; {best['symbol']} ({best['score']}) behtar") if best else ("SELL", f"Score girkar {score}")
        elif score is not None and h.get("score") and h["score"] - score >= 20:
            act, why = "CHECK", f"Kharid ke time score {h['score']} tha, ab {score}: khabar / results dekho"
        elif a and a["buy_low"] <= price <= a["buy_high"] and score >= 70:
            act, why = "HOLD / ADD", "Buy range me hai aur score strong"
        else:
            act, why = "HOLD", f"Score {score}, stop aur target ke beech"
        advice.append({"symbol": s, "action": act, "why": why, "price": price, "pnl": round((price - h["avg"]) * h["qty"], 2)})
    for s in load("watch", []):
        w = scans["mid"].get(s) or analyze(s)
        if w and w["state"] == "BUY" and s not in held:
            m = too_close(s, held)
            also = f". Par {m['with']} ke saath chalta hai ({m['corr']}), dono lene se risk ek jagah" if m else ""
            advice.append({"symbol": s, "action": "WATCHLIST BUY", "why": f"Buy range {w['buy_low']}-{w['buy_high']} me aaya, score {w['score']}{also}", "price": w["price"]})
    cash = load("cash", 0)
    buying = plan(cash, "mid") if cash >= 1500 else {}
    deploy = buying.get("positions", [])
    stocks = [s for s in held if UNIVERSE.get(s) != "ETF"]
    pairs = []
    for i, x in enumerate(stocks):
        for y in stocks[i + 1:]:
            v = correlation(x, y)
            if v is not None and v > cfg()["max_corr_pct"] / 100:
                pairs.append({"a": x, "b": y, "corr": round(v, 2)})
    out = {"time": datetime.now(IST).strftime("%d %b %H:%M"), "advice": advice, "deploy": deploy, "deploy_note": buying.get("note", ""), "pairs": pairs}
    save("advice", out)
    ideas = []
    for r in scans["mid"].values():
        if r["state"] == "BUY" and r["score"] >= 65 and r["symbol"] not in held and not too_close(r["symbol"], list(held) + [i["symbol"] for i in ideas]):
            ideas.append(r)
        if len(ideas) == 3:
            break
    text = "\n".join([f"Invest Guide {out['time']}"] + [f"{x['action']} {x['symbol']} @ {x.get('price', '-')}: {x['why']}" for x in advice]
                     + [f"IDEA {r['symbol']} buy {r['buy_low']}-{r['buy_high']}, target {r['target1']}, stop {r['stop']}" for r in ideas]
                     + [f"EK JAISE: {p['a']} + {p['b']} ({p['corr']}): dono ek saath gir sakte hain" for p in pairs]
                     + [f"CASH: {r['symbol']} x{r['qty']} = Rs {r['amount']}" for r in deploy]
                     + ([f"CASH: {out['deploy_note']}"] if out["deploy_note"] else []))
    r = http(f"{NT}/notification/notify", {"title": "Stockky Invest", "message": text, "channel": "telegram", "urgency": "normal"})
    save("telegram", {"time": out["time"], "ok": bool(r and r.get("delivered")), "note": str((r or {}).get("note") or "notification service se jawab nahi")[:200]})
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

def scheduler():
    while True:
        key = due(datetime.now(IST), load("last_run", ""))
        if key:
            save("last_run", key)
            try:
                if time.time() - load("shortlist", {}).get("ts", 0) > 6 * 3600:
                    build_shortlist()
                m = http(f"{MD}/market/session") or {}
                if not (m.get("closed") or m.get("calendar_holiday")):
                    review()
            except Exception as e:
                print("review failed:", e)
        time.sleep(20)

def admin(authorization: str = Header(default="")):
    try:
        c = session_keys.decode(authorization.split(" ", 1)[1], ("real-trade", "position-stocks"), legacy=os.getenv("SESSION_SECRET", ""))
    except Exception:
        raise HTTPException(401, "admin login required")
    if c.get("admin", True) is not True or c.get("role", "admin") != "admin" or not (c.get("sub") or c.get("admin")):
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
    if progress["running"]:
        raise HTTPException(409, "Scan pehle se chal raha hai")
    start_build()
    return {"started": True}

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
    with lock:
        cash, div = load("cash", 0), load("dividends", 0)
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
        elif k in ("max_stock_pct", "max_sector_pct", "weak_deploy_pct", "sell_score", "slab_pct", "max_corr_pct") and num(v) is not None and 0 <= v <= 100:
            new[k] = v
        else:
            raise HTTPException(400, f"{k}: value galat (0 se 100)")
    with lock:
        save("settings", {**load("settings", {}), **new})
    return cfg()

@app.get("/plan", dependencies=A)
def get_plan(budget: float = 10000, horizon: str = "mid"): return plan(max(budget, 0), "long" if horizon == "long" else "mid")

@app.get("/analyze/{symbol}", dependencies=A)
def get_one(symbol: str, horizon: str = "mid"):
    a = analyze(symbol.upper().strip(), "long" if horizon == "long" else "mid")
    if not a: raise HTTPException(404, "Data nahi mila (200 din ki history chahiye)")
    match, complete = closest(a["symbol"], load("holdings", {}))
    return {**a, "similar": match, "note": None if complete else "correlation poora check nahi ho saka (data kam)"}

@app.post("/review", dependencies=A)
def run_review(): return review()

@app.post("/trade", dependencies=A)
def trade(t: dict):
    try:
        s, side, qty, price = t["symbol"].upper().strip(), t["side"], int(t["qty"]), float(t["price"])
        assert s and qty > 0 and price > 0 and side in ("BUY", "SELL")
    except Exception:
        raise HTTPException(400, "symbol, qty aur price sahi bharo")
    hz = "long" if t.get("horizon") == "long" else "mid"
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
    return ranked("long" if horizon == "long" else "mid")[:15]
