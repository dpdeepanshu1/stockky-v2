import os, sys, tempfile, time
os.environ.setdefault("INVEST_DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main
import quality
from messages import explain

GOOD = {"earnings_growth": 20, "revenue_growth": 15, "roe": 22, "debt_to_equity": .3, "pe_ratio": 30}

def test_peer_pe_industry_then_sector():
    now = time.time()
    store = {f"S{i}": [10 + i, "Cement", "Cement", now] for i in range(5)}
    assert quality.peer_pe(store, "X", "Cement", "Cement") == (12, 5, "industry", "Cement")
    assert quality.peer_pe(store, "X", "Unknown", "Cement")[2] == "sector"
    assert quality.peer_pe(store, "S0", "Cement", "Cement") is None  # the stock itself is left out

def test_value_score_follows_peers():
    peers = (20, 6, "industry", "IT")
    assert quality.value_score(20, peers, 0) == 65
    assert quality.value_score(15, peers, 0) > 65 > quality.value_score(30, peers, 0)
    assert quality.value_score(30, peers, 25) == 55

def test_falling_and_high_check():
    assert quality.falling([10, 10, 10, 10, 9, 8]) and not quality.falling([1, 2, 3, 4, 5, 6])
    assert quality.high_check(GOOD, None, [], False) == []
    assert quality.high_check({**GOOD, "earnings_growth": 2}, None, [], False) == ["profit"]

def rising(f):
    cl = [100 + i * .1 for i in range(300)]
    return main.score_series("TCS", cl, [x + 1 for x in cl], [x - 1 for x in cl], f=f)

def test_near_high_needs_proof():
    weak = rising({**GOOD, "earnings_growth": 1})
    assert weak["near_high"] and weak["state"] == "WAIT" and weak["high_failed"]
    assert rising(GOOD)["near_high"] and not rising(GOOD)["high_failed"]

def test_falling_stock_waits_unless_guard_off():
    cl = [100 + i * .1 for i in range(295)] + [128, 127, 126, 125, 124]
    args = ("TCS", cl, [x + 1 for x in cl], [x - 1 for x in cl])
    assert main.score_series(*args)["state"] == "WAIT"
    main.save("settings", {"entry_guard": 0})
    try:
        assert main.score_series(*args)["falling"] is False
    finally:
        main.save("settings", {})

def test_etf_share_has_no_timing_lines():
    r = {"sector": "ETF", "allocation": True, "state": "WAIT", "falling": True, "buy_low": 1, "buy_high": 2, "stop": .5, "target1": 3, "target2": 4}
    text = " ".join(x["en"] for x in explain(r, limits={"etf_pct": 15}))
    assert "wait" not in text.lower() and "Stop" not in text and "Core holding" in text

def test_buy_score_fixed_by_default():
    main.save("settings", {})
    main.save("shortlist", {"count": 100, "up": 10})
    assert main.buy_score() == 65
    main.save("settings", {"adaptive_score": 1})
    try:
        assert main.buy_score() == 75
    finally:
        main.save("settings", {}); main.save("shortlist", None)


# ---- round 738: business-health gate, 12-month market strength, ETF trend guard ----
def test_red_flags():
    assert quality.red_flags(GOOD, False) == [] and quality.red_flags({}, False) == []  # a missing number never fails
    assert quality.red_flags({"profit_margins": -4}, False) == ["loss"]
    assert quality.red_flags({"earnings_growth": -5}, False) == [] and quality.red_flags({"earnings_growth": -30}, False) == ["profit"]
    assert quality.red_flags({"roe": 5, "roce": 7}, False) == ["returns"] and quality.red_flags({"roe": 5, "roce": 12}, False) == []
    assert quality.red_flags({"debt_to_equity": 3}, False) == ["debt"] and quality.red_flags({"debt_to_equity": 3}, True) == []
    assert quality.red_flags({"promoter_pledging": 40}, False) == ["pledge"]


def test_growth_around_a_loss_is_not_trusted():
    assert "earnings_growth" not in quality.clean_growth({"earnings_growth": 100, "profit_margins": -8})   # loss doubled
    assert "earnings_growth" not in quality.clean_growth({"earnings_growth": -250, "profit_margins": 6})   # loss to profit
    assert quality.clean_growth({"earnings_growth": -30, "profit_margins": 6})["earnings_growth"] == -30


def _pullback(f=None, **kw):
    """A climb, a dip and a turn: inside the normal buy range (not a near-high breakout buy)."""
    cl = [100 + i * .1 for i in range(280)] + [127, 126, 125, 124, 123, 123, 123, 123, 123, 123, 123, 123, 123, 123, 123, 123, 123.5, 124, 124.5, 125]
    return main.score_series("TCS", cl, [x + 2 for x in cl], [x - 2 for x in cl], f=f, **kw)


def test_red_flags_turn_buy_into_wait():
    good = {**GOOD, "earnings_growth": 9}  # not enough for a near-high buy, so the BUY comes from the normal range
    assert _pullback(good)["state"] == "BUY"
    bad = _pullback({**good, "profit_margins": -3})
    assert bad["state"] == "WAIT" and bad["red_flags"] == ["loss"] and bad["parts"]["profit"] == 0 and "earnings_growth" not in bad["facts"]
    assert _pullback({**good, "roe": 4})["state"] == "WAIT"
    assert _pullback({**good, "roe": 4}, horizon="short")["red_flags"] == []  # short term trades the price
    main.save("settings", {"quality_gate": 0})
    try:
        assert _pullback({**good, "roe": 4})["state"] == "BUY"
    finally:
        main.save("settings", {})


def test_market_strength():
    ahead, behind = _pullback(GOOD, market=-0.10), _pullback(GOOD, market=0.60)
    assert ahead["score"] > behind["score"] and ahead["lead"] > 0 > behind["lead"]
    assert behind["parts"]["strength"] == 0 and "Nifty" in " ".join(x["en"] for x in explain(behind))
    assert _pullback(GOOD)["lead"] is None and _pullback(GOOD, market=0.1, horizon="long")["lead"] is None
    main.save("settings", {"market_strength": 0})
    try:
        assert "strength" not in _pullback(GOOD, market=0.1)["parts"]
    finally:
        main.save("settings", {})


def test_weak_gold_etf_gets_no_money(monkeypatch):
    def fake(url, body=None, timeout=45):
        if "/history/" in url:
            fall = "GOLDBEES" in url  # long fall: below the 200-day average
            cl = [200 - i * .3 if fall else 100 + i * .1 for i in range(300)]
            return {"candles": [{"close": x, "high": x + 1, "low": x - 1} for x in cl]}
        return {}
    monkeypatch.setattr(main, "http", fake)
    main.save("settings", {"etf_guard": 1})
    main.save("holdings", {}); main.save("cash", 10000)
    main.scan("mid", ["NIFTYBEES", "GOLDBEES"])
    p = main.plan(10000, "mid")
    assert [x["symbol"] for x in p["positions"]] == ["NIFTYBEES"] and p["skipped"][0]["symbol"] == "GOLDBEES"
    main.save("settings", {"etf_guard": 0})
    try:
        assert "GOLDBEES" in [x["symbol"] for x in main.plan(10000, "mid")["positions"]]
    finally:
        main.save("settings", {})
