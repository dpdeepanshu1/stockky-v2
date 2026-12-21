"""Stock-quality rules that move with the data: peer (industry) P/E, the falling-price guard, the check for a stock
near its high, and the score needed to buy. Pure functions; main.py does the storage."""
import statistics, time

# the hand-picked list and universe.json spell some sectors differently; one spelling keeps peers and sector limits together
SECTORS = {"Bank": "Banks", "Finance": "Financials", "Metal": "Metals", "Chemical": "Chemicals", "CapGoods": "Capital Goods", "Health": "Healthcare"}
MIN_PEERS, MIN_MARKET, PEER_MAX_AGE = 5, 20, 45 * 86400
NOT_STOCKS = ("MON100", "MAFANG", "SBINIFTY50", "HDFCSML250")  # ETFs the universe builder's name filter misses
PEER_FACTS = ("roe", "roce", "debt_to_equity", "revenue_growth", "earnings_growth")
# Yahoo's sector / industry words -> the names used here. Industry first: it is the finer one.
_INDUSTRY = (("bank", "Banks"), ("insurance", "Insurance"), ("drug", "Pharma"), ("biotech", "Pharma"), ("auto", "Auto"),
             ("building material", "Building Materials"), ("steel", "Metals"), ("aluminum", "Metals"), ("copper", "Metals"),
             ("metals", "Metals"), ("chemical", "Chemicals"), ("agricultural inputs", "Chemicals"), ("aerospace", "Defence"),
             ("engineering & construction", "Infra"), ("textile", "Textiles"), ("apparel manufacturing", "Textiles"),
             ("telecom", "Telecom"), ("electronic component", "Electronics"), ("consumer electronics", "Electronics"),
             ("software", "IT"), ("information technology", "IT"), ("oil", "Energy"), ("coal", "Energy"))
_SECTOR = {"financial services": "Financials", "technology": "IT", "healthcare": "Healthcare", "energy": "Energy",
           "utilities": "Power", "real estate": "Realty", "communication services": "Media", "consumer defensive": "FMCG",
           "consumer cyclical": "Consumer", "industrials": "Capital Goods", "basic materials": "Chemicals"}


def sector_from(sector, industry):
    """Our sector name from the data source's words, else None."""
    text = str(industry or "").lower()
    for word, name in _INDUSTRY:
        if word in text:
            return name
    return _SECTOR.get(str(sector or "").lower())


def sector_median(store, sym, sector, key):
    """Median of one business number among the stock's sector peers (itself left out), else the market's, else None."""
    fresh = [(v[2], v[4][key]) for s, v in store.items() if s != sym and len(v) > 4 and key in v[4] and time.time() - v[3] <= PEER_MAX_AGE]
    mine = [x for name, x in fresh if name == sector and sector != "Other"]
    if len(mine) >= MIN_PEERS:
        return statistics.median(mine)
    return statistics.median(x for _, x in fresh) if len(fresh) >= MIN_MARKET else None


def bounded(value, low, high, default):
    """`value` kept inside [low, high]; `default` when there is no value."""
    return default if value is None else max(low, min(high, value))


def peer_pe(store, sym, industry, sector):
    """(median P/E of the peers, how many, "industry" | "sector" | "market", group name) or None.
    store: {symbol: [pe, industry, sector, saved_at]}. The stock itself is left out."""
    fresh = [(s, v) for s, v in store.items() if s != sym and 0 < v[0] <= 300 and time.time() - v[3] <= PEER_MAX_AGE]
    for scope, col, name, need in (("industry", 1, industry, MIN_PEERS), ("sector", 2, sector, MIN_PEERS), ("market", None, "", MIN_MARKET)):
        if col is not None and (not name or name == "Other"):
            continue
        pes = [v[0] for _, v in fresh if col is None or v[col] == name]
        if len(pes) >= need:
            return round(statistics.median(pes), 1), len(pes), scope, name
    return None


def value_score(pe, peers, growth):
    """0 to 100. At the peer median 65; cheaper is better. A premium backed by profit growth is not marked down below 55."""
    if pe <= 0:
        return 10
    if not peers:
        return max(0, min(100, 110 - pe * 1.5))
    ratio = pe / peers[0]
    v = max(5, min(100, 65 - (ratio - 1) * 60))
    if ratio > 1 and growth and growth > 0 and pe / growth <= 1.5:
        v = max(v, 55)
    return v


def falling(closes):
    """Still going down: under its 5-day average AND lower than 3 sessions ago."""
    return closes[-1] < sum(closes[-5:]) / 5 and closes[-1] < closes[-4]


def high_check(f, peers, volumes, financial, med=None):
    """Proof asked of a stock trading near its high. Returns the names of the checks that FAILED (empty = all passed).
    A missing number counts as failed, except debt (banks and lenders carry it by nature) and volume (not always sent)."""
    def n(key):
        v = f.get(key)
        return v if isinstance(v, (int, float)) and v == v else None
    failed = []
    med = med or {}  # sector middles: the limits follow them inside fixed guard rails
    profit, sales, pe, debt = n("earnings_growth"), n("revenue_growth"), n("pe_ratio"), n("debt_to_equity")
    if profit is None or profit < bounded(med.get("earnings_growth"), 5, 20, 12):
        failed.append("profit")
    if sales is None or sales < bounded(med.get("revenue_growth"), 3, 15, 8):
        failed.append("sales")
    if max(n("roe") or 0, n("roce") or 0) < bounded(med.get("roe"), 10, 18, 15):
        failed.append("returns")
    debt_limit = 1.5 if med.get("debt_to_equity") is None else bounded(2 * med["debt_to_equity"], 1.0, 2.5, 1.5)
    if not financial and debt is not None and debt > debt_limit:
        failed.append("debt")
    fair = pe is not None and pe > 0 and (pe <= (1.5 * peers[0] if peers else 40) or bool(profit and profit > 0 and pe / profit <= 1.5))
    if not fair:
        failed.append("pe")
    if len(volumes) >= 60 and all(volumes[-60:]) and sum(volumes[-20:]) / 20 < sum(volumes[-60:]) / 60:
        failed.append("volume")
    return failed


def min_score(breadth):
    """Score needed to buy. breadth = share of scanned stocks in an uptrend; a thin market asks for more."""
    if breadth is None or breadth >= 0.55:
        return 65
    return 70 if breadth >= 0.35 else 75


def number(f, key):
    v = f.get(key)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf") else None


def clean_growth(f):
    """market-data works out growth as (now - before) / before, so the sign is meaningless around a loss: a loss that doubles
    reads +100% and a loss turned into profit reads below -100%. In both cases the number is removed."""
    growth, margin = number(f, "earnings_growth"), number(f, "profit_margins")
    if growth is not None and margin is not None and (margin < 0 or (margin > 0 and growth < -100)):
        return {k: v for k, v in f.items() if k != "earnings_growth"}
    return f


def red_flags(f, financial, med=None):
    """Basic business-health checks before a mid / long term buy. Returns the names that FAILED (empty = none).
    A missing number never fails (the score is already capped when fundamentals are unknown).
    loss: losing money now; profit: profit down more than 10% on the year; returns: ROE (and ROCE if sent) under 8;
    debt: debt / equity over 2 (not for lenders); pledge: promoters have pledged over 25% of their shares."""
    failed = []
    med = med or {}
    margin, growth = number(f, "profit_margins"), number(f, "earnings_growth")
    if margin is not None and margin < 0:
        failed.append("loss")
    # a sector-wide bad year is not held against one company: up to 15 points worse than its sector middle is allowed
    drop = bounded(None if med.get("earnings_growth") is None else med["earnings_growth"] - 15, -30, -10, -10)
    if growth is not None and growth < drop:
        failed.append("profit")
    returns = [v for v in (number(f, "roe"), number(f, "roce")) if v is not None]
    if returns and max(returns) < bounded(None if med.get("roe") is None else 0.6 * med["roe"], 5, 12, 8):
        failed.append("returns")
    debt_limit = bounded(None if med.get("debt_to_equity") is None else 2.5 * med["debt_to_equity"], 1.5, 4, 2)
    if not financial and (number(f, "debt_to_equity") or 0) > debt_limit:
        failed.append("debt")
    if (number(f, "promoter_pledging") or 0) > 25:
        failed.append("pledge")
    return failed


def strength(stock_12m, market_12m):
    """0 to 100 from the 12-month return against the market: level = 50, 25 points ahead = 100, 25 behind = 0."""
    return max(0, min(100, 50 + (stock_12m - market_12m) * 200))
