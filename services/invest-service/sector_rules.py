"""Sector-based, self-adjusting stock rules on ONE year of daily data (1 week, 1, 3, 6 months and 1 year). Pure functions.

Every limit is read from the stock's own sector as it is now (a percentile or a median of its peers) or from the stock's
own volatility, so the rules move with the market. A sector with too few stocks is compared with the whole market.

Sources of the rules:
  volatility-adjusted 6 and 12 month momentum   NSE Nifty200 Momentum 30 index method
  nearness to the 52-week high                  George and Hwang (2004)
  strong sectors keep leading                   Moskowitz and Grinblatt (1999); Sehgal and Jain (2011) for India
  sector-relative together with the own trend   Sehgal et al., combined relative and absolute momentum for India
  steady climbs beat jumpy ones                 Da, Gurun and Warachka (2014), "frog in the pan"
  a huge one-day jump is a bad sign             Bali, Cakici and Whitelaw (2011), the MAX effect
  a very sharp week tends to give some back     Jegadeesh (1990), short-term reversal
"""
import bisect, statistics

WINDOWS = {"r1w": 5, "r1m": 21, "r3m": 63, "r6m": 126, "r1y": 252}
KEYS = tuple(WINDOWS) + ("vol", "m6", "m12", "near", "dd", "vratio", "smooth", "jump")
MIN_SECTOR = 8      # fewer stocks than this in a sector: compare with the whole market
MIN_SECTOR_STRENGTH = 4


def window_return(closes, n):
    """Return over the last n sessions. A year of data is a few bars short of 252, so 90% of the window is accepted."""
    if len(closes) > n:
        return closes[-1] / closes[-1 - n] - 1
    return closes[-1] / closes[0] - 1 if len(closes) >= 0.9 * n else None


def metrics(closes, highs, volumes=()):
    """Everything the sector rules need from the last year of daily bars. None with fewer than 200 bars."""
    if len(closes) < 200:
        return None
    closes, highs = list(closes[-253:]), list(highs[-252:])
    m = {k: window_return(closes, n) for k, n in WINDOWS.items()}
    # a move of 25% or more in one day is an unadjusted split / bonus or a bad tick
    moves = [b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0 and abs(b / a - 1) < 0.25]
    if len(moves) < 150:
        return None
    mean = sum(moves) / len(moves)
    vol = (sum((x - mean) ** 2 for x in moves) / len(moves) * 252) ** 0.5  # statistics.pstdev is far slower
    peak, dd = closes[0], 0.0
    for v in closes:
        peak = max(peak, v)
        dd = max(dd, 1 - v / peak)
    half = moves[-126:]
    volumes = list(volumes[-126:])
    base = sum(volumes) / len(volumes) if len(volumes) == 126 else 0
    m.update(vol=vol, dd=dd, near=closes[-1] / max(highs),
             m6=m["r6m"] / vol if vol and m["r6m"] is not None else None,
             m12=m["r1y"] / vol if vol and m["r1y"] is not None else None,
             vratio=sum(volumes[-21:]) / 21 / base if base else None,
             smooth=(sum(x > 0 for x in half) - sum(x < 0 for x in half)) / len(half),
             jump=max(moves[-21:]))
    return m


def build_stats(rows):
    """rows: iterable of (sector, metrics, above_200_day_average). Returns a JSON-safe table of today's peers."""
    market, sectors, up, total = {k: [] for k in KEYS}, {}, 0, 0
    for sector, m, above in rows:
        total += 1
        up += bool(above)
        groups = [market]
        if sector not in ("Other", "ETF", ""):
            groups.append(sectors.setdefault(sector, {k: [] for k in KEYS}))
        for k in KEYS:
            v = m.get(k)
            if v is not None:
                for g in groups:
                    g[k].append(v)
    for g in [market, *sectors.values()]:
        for values in g.values():
            values.sort()
    # sector strength: where the sector's middle stock stands among all sectors over 1, 3 and 6 months
    weights = {"r1m": 1, "r3m": 2, "r6m": 2}
    medians = {s: {k: statistics.median(g[k]) for k in weights} for s, g in sectors.items()
               if all(len(g[k]) >= MIN_SECTOR_STRENGTH for k in weights)}
    strength = {}
    if len(medians) >= 3:
        for s, mine in medians.items():
            strength[s] = sum(w * percentile(sorted(x[k] for x in medians.values()), mine[k]) for k, w in weights.items()) / sum(weights.values())
    return {"count": total, "breadth": up / total if total else None, "market": market, "sectors": sectors, "strength": strength,
            "medians": medians}


def percentile(ordered, value):
    """0 to 1: the share of `ordered` below `value` (ties count half). 0.5 when there is nothing to compare with."""
    if not ordered:
        return 0.5
    return (bisect.bisect_left(ordered, value) + bisect.bisect_right(ordered, value)) / 2 / len(ordered)


def group(stats, sector, key):
    """(sorted peer values, "sector" or "market")."""
    values = (stats.get("sectors", {}).get(sector) or {}).get(key) or []
    if len(values) >= MIN_SECTOR:
        return values, "sector"
    return (stats.get("market") or {}).get(key) or [], "market"


def rank(stats, sector, key, value):
    return percentile(group(stats, sector, key)[0], value) if value is not None else 0.5


def quantile(stats, sector, key, q):
    values = group(stats, sector, key)[0]
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


def parts(m, stats, sector):
    """Score parts 0 to 100, each the stock's place among its sector peers today."""
    def r(key):
        return rank(stats, sector, key, m.get(key))

    out = {
        "momentum": 50 * (r("m6") + r("m12")),
        "recent": 100 * (2 * r("r3m") + r("r1m")) / 3,
        "near": 100 * r("near"),
        "calm": 100 * (1 - (r("vol") + r("dd")) / 2),
        "smooth": 100 * r("smooth"),
    }
    if m.get("vratio") is not None:
        out["volume"] = 100 * r("vratio")
    strength = stats.get("strength", {}).get(sector)
    if strength is not None:
        out["sector"] = 100 * strength
    return out


def timing(m, stats, sector):
    """Reasons to wait although the stock is good: a list of "spike" / "knife" / "jump" / "lagging"."""
    out = []
    week = m["vol"] / 52 ** 0.5  # one normal week for THIS stock
    r1w = m.get("r1w")
    if r1w is not None:
        high, low = quantile(stats, sector, "r1w", 0.90), quantile(stats, sector, "r1w", 0.10)
        if r1w > 2 * week and (high is None or r1w > high):
            out.append("spike")
        if r1w < -2 * week and (low is None or r1w < low):
            out.append("knife")
    top = quantile(stats, sector, "jump", 0.90)
    if top is not None and m["jump"] > top and m["jump"] > 3 * m["vol"] / 252 ** 0.5:
        out.append("jump")
    if rank(stats, sector, "r3m", m.get("r3m")) < 0.25 and rank(stats, sector, "r6m", m.get("r6m")) < 0.25:
        out.append("lagging")
    return out


def need_score(base, stats, sector):
    """The score needed to buy: more in a weak market or a weak sector, a little less in a leading sector."""
    need = base
    breadth = stats.get("breadth")
    if breadth is not None and breadth < 0.35:
        need += 5
    strength = stats.get("strength", {}).get(sector)
    if strength is not None:
        need += 4 if strength < 0.33 else -2 if strength > 0.66 else 0
    return need


def weak_share(pct, breadth):
    """The user's weak-market share, smaller when few stocks are in an uptrend and larger when many still are."""
    if breadth is None:
        return pct
    return min(100, pct * min(max(breadth / 0.35, 0.5), 1.5))