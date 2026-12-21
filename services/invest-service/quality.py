"""Stock-quality rules that move with the data: peer (industry) P/E, the falling-price guard, the check for a stock
near its high, and the score needed to buy. Pure functions; main.py does the storage."""
import statistics, time

# the hand-picked list and universe.json spell some sectors differently; one spelling keeps peers and sector limits together
SECTORS = {"Bank": "Banks", "Finance": "Financials", "Metal": "Metals", "Chemical": "Chemicals", "CapGoods": "Capital Goods", "Health": "Healthcare"}
MIN_PEERS, MIN_MARKET, PEER_MAX_AGE = 5, 20, 45 * 86400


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


def high_check(f, peers, volumes, financial):
    """Proof asked of a stock trading near its high. Returns the names of the checks that FAILED (empty = all passed).
    A missing number counts as failed, except debt (banks and lenders carry it by nature) and volume (not always sent)."""
    def n(key):
        v = f.get(key)
        return v if isinstance(v, (int, float)) and v == v else None
    failed = []
    profit, sales, pe, debt = n("earnings_growth"), n("revenue_growth"), n("pe_ratio"), n("debt_to_equity")
    if profit is None or profit < 12:
        failed.append("profit")
    if sales is None or sales < 8:
        failed.append("sales")
    if max(n("roe") or 0, n("roce") or 0) < 15:
        failed.append("returns")
    if not financial and debt is not None and debt > 1.5:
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
