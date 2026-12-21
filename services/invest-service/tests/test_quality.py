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
