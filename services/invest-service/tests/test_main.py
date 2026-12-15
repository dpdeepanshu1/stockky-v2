import pytest
import os, random, sys, tempfile, time
from datetime import datetime, timedelta
os.environ["INVEST_DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main
import tax

def fake(url, body=None, timeout=45):
    if "/history/" in url:
        return {"candles": [{"close": 100 + i * .1, "high": 101 + i * .1, "low": 99 + i * .1} for i in range(300)]}
    if "/fundamentals/" in url:
        return {"roe": 22, "roce": 25, "debt_to_equity": .2, "revenue_growth": 15, "earnings_growth": 20, "pe_ratio": 22}
    return {}

def test_flow(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    started = []
    monkeypatch.setattr(main, "start_build", lambda: started.append(1))
    main.save("scan:mid", {})
    p = main.plan(10000, "mid")  # no ranking yet: the page must not scan inside the request, it answers "building" and starts a background build
    assert p["building"] and not p["positions"] and started
    main.scan("mid", ["TCS", "HDFCBANK", "RELIANCE", "NIFTYBEES"])
    p = main.plan(10000, "mid")
    assert not p["building"] and p["positions"] and 0 <= p["cash_left"] < 10000
    main.add_cash({"amount": 10000})
    main.trade({"symbol": "TCS", "side": "BUY", "qty": 5, "price": 100})
    assert main.state()["cash"] == 9499.4
    main.edit("TCS", {"target": 120})
    assert main.review()["advice"][0]["action"] == "BOOK HALF"   # price 129.9 is past the target
    main.trade({"symbol": "TCS", "side": "SELL", "qty": 2, "price": 130})
    assert main.state()["realized"] == 60
    assert main.review()["advice"][0]["action"] != "BOOK HALF"
    main.undo()
    assert main.state()["holdings"]["TCS"]["qty"] == 5 and main.state()["cash"] == 9499.4

def test_due():
    assert main.due(datetime(2026, 12, 14, 9, 40), "") == "2026-12-14 09:25"
    assert main.due(datetime(2026, 12, 14, 9, 40), "2026-12-14 09:25") is None
    assert main.due(datetime(2026, 12, 12, 9, 25), "") is None

def test_undo_after_deposit_keeps_earlier_trade():
    main.trade({"symbol": "INFY", "side": "BUY", "qty": 1, "price": 100})
    before = main.state()["cash"]
    main.add_cash({"amount": 500})
    main.undo()
    assert main.state()["cash"] == before and "INFY" in main.state()["holdings"]

def test_dividend_and_settings():
    n = main.state()["net"]
    main.add_money({"type": "DIVIDEND", "amount": 50, "symbol": "INFY"})
    assert round(main.state()["net"] - n, 2) == 50
    assert main.set_settings({"max_stock_pct": 10})["max_stock_pct"] == 10
    with pytest.raises(main.HTTPException):
        main.set_settings({"slots": "9 baje"})

@pytest.fixture(autouse=True)
def no_background_scan(monkeypatch):
    monkeypatch.setattr(main, "start_build", lambda: None)

def test_500_stock_shortlist(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    monkeypatch.setattr(main, "SCAN_DELAY", 0)
    main.build_shortlist()
    c = main.load("shortlist", {})
    assert len(main.UNIVERSE) >= 500 and c["count"] == len(main.UNIVERSE) and len(c["symbols"]) == 60
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    main.build_shortlist()
    assert main.load("shortlist", {})["symbols"] == c["symbols"] and main.progress["error"]


def reset():
    for k, v in (("holdings", {}), ("ledger", []), ("cash", 0), ("realized", 0), ("fees", 0), ("dividends", 0), ("undo", None)):
        main.save(k, v)

def books():
    return [main.load(k, 0) for k in ("holdings", "cash", "realized", "fees", "dividends")]

def buy(q, p): main.trade({"symbol": "TCS", "side": "BUY", "qty": q, "price": p})
def sell(q, p): main.trade({"symbol": "TCS", "side": "SELL", "qty": q, "price": p})
def entry(i): return {"ts": main.load("ledger", [])[i]["ts"]}

def test_delete_old_entry_matches_never_entered(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset(); main.add_cash({"amount": 5000}); buy(5, 100); sell(2, 130)
    want = books()
    reset(); main.add_cash({"amount": 5000}); buy(5, 100); buy(5, 200); sell(2, 130)
    before = books()
    main.delete_entry(entry(2))  # the 200 buy, avg was 150
    got = books()
    assert got[0]["TCS"]["qty"] == 3 and got[0]["TCS"]["avg"] == 100
    assert got[1:] == pytest.approx(want[1:])
    main.undo()
    assert books() == before and len(main.load("ledger", [])) == 4

def test_delete_refuses_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset(); buy(5, 100); sell(5, 130)
    before = books()
    with pytest.raises(main.HTTPException):
        main.delete_entry(entry(0))  # the SELL would have no shares
    assert books() == before
    reset(); main.save("holdings", {"TCS": {"qty": 9, "avg": 90, "stop": 80, "target": 120, "horizon": "mid"}}); buy(1, 100)
    before = books()
    with pytest.raises(main.HTTPException):
        main.delete_entry(entry(0))  # 9 shares are older than the ledger
    assert books() == before

def test_delete_sell_restores_closed_position(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset(); buy(5, 100); main.edit("TCS", {"stop": 91, "target": 140})
    before = books()
    sell(5, 150)
    main.delete_entry(entry(1))
    assert books() == before

def test_delete_money_entries():
    reset(); main.add_cash({"amount": 1000}); main.add_money({"type": "DIVIDEND", "amount": 50}); main.add_money({"type": "WITHDRAW", "amount": 200})
    main.delete_entry(entry(1)); main.delete_entry(entry(1))
    assert main.load("cash", 0) == 1000 and main.load("dividends", 0) == 0

def test_split_and_bonus(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset(); buy(4, 1000); main.edit("TCS", {"stop": 900, "target": 1200})
    before = books()
    main.corporate({"symbol": "tcs", "type": "SPLIT", "new": "5", "old": "1"})
    h = main.load("holdings", {})["TCS"]
    assert (h["qty"], h["avg"], h["stop"], h["target"]) == (20, 200, 180, 240) and books()[1:] == before[1:]
    with pytest.raises(main.HTTPException):
        main.corporate({"symbol": "TCS", "type": "SPLIT", "new": "5", "old": "1"})  # same day twice
    sell(20, 220)
    assert main.load("realized", 0) == 400
    main.delete_entry(entry(2))
    main.delete_entry(entry(1))  # the split itself
    assert books() == before
    main.corporate({"symbol": "TCS", "type": "BONUS", "new": "1", "old": "2"})
    h = main.load("holdings", {})["TCS"]
    assert h["qty"] == 6 and h["avg"] == 666.67
    main.undo()
    assert books() == before

def test_backdated_split_skips_later_buy(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset()
    main.save("ledger", [{"ts": 1.0, "symbol": "TCS", "side": "BUY", "qty": 2, "price": 1000},
                         {"ts": time.time() - 3600, "symbol": "TCS", "side": "BUY", "qty": 3, "price": 210}])
    main.save("holdings", {"TCS": {"qty": 5, "avg": 526.0, "stop": 900, "target": 1200, "horizon": "mid"}})
    main.corporate({"symbol": "TCS", "type": "SPLIT", "new": 5, "old": 1, "date": (datetime.now(main.IST) - timedelta(days=5)).strftime("%Y-%m-%d")})
    h = main.load("holdings", {})["TCS"]
    assert h["qty"] == 13 and h["avg"] == 202.31
    for bad in ({"date": "2099-01-01"}, {"date": "kal"}, {"new": "x"}, {"date": "1969-12-01"}):
        with pytest.raises(main.HTTPException):
            main.corporate({"symbol": "TCS", "type": "SPLIT", "new": 2, "old": 1, **bad})

def test_routes_registered():
    paths = {r.path for r in main.app.routes}
    assert {"/ledger/delete", "/corporate"} <= paths


def row(day, side, qty=0, price=0, symbol="TCS", **extra):
    return {"ts": main.ts_on(main.parse_date(day), side), "symbol": symbol, "side": side, "qty": qty, "price": price, **extra}

def report(rows, held=None, fy=2026, slab=30):
    return tax.report(rows, held or {}, fy, slab)

def test_tax_short_long_and_exemption():
    r = report([row("2026-01-05", "BUY", 1000, 100), row("2026-06-01", "BUY", 100, 200),
                row("2026-07-01", "SELL", 1000, 300), row("2026-08-01", "SELL", 100, 250)])
    # first lot sold within 12 months (FIFO): 2,00,000; second: 5,000; all short term
    assert r["gains"]["st_eq"] == 205000 and r["gains_tax"] == round(205000 * .2 * 1.04, 2)
    r = report([row("2025-01-05", "BUY", 1000, 100), row("2026-07-01", "SELL", 1000, 300)])
    assert r["gains"]["lt_eq"] == 200000 and r["gains_tax"] == 75000 * .125 * 1.04 and r["exemption_left"] == 0
    r = report([row("2025-01-05", "BUY", 10, 100), row("2026-07-01", "SELL", 10, 300)])
    assert r["total_tax"] == 0 and r["exemption_left"] == 123000

def test_tax_anniversary_is_still_short_term():
    for sold, term in (("2026-04-10", "short"), ("2026-04-11", "long")):
        assert report([row("2025-04-10", "BUY", 1, 100), row(sold, "SELL", 1, 110)])["rows"][0]["term"] == term

def test_tax_set_off_rules():
    zero = dict.fromkeys(("st_eq", "lt_eq", "st_other", "lt_other", "debt"), 0)
    c = tax.compute({**zero, "st_eq": -1000, "lt_eq": 200000}, 30)
    assert c["tax"] == (200000 - 1000 - 125000) * .125
    c = tax.compute({**zero, "st_eq": 1000, "lt_eq": -5000}, 30)  # long-term loss cannot touch short-term gain
    assert c["tax"] == 200 and c["carry_long"] == 5000
    c = tax.compute({**zero, "st_eq": 1000, "st_other": 1000, "lt_eq": 1000, "debt": -1000}, 30)  # loss hits the 30% gain first
    assert c["tax"] == 200 and c["carry_short"] == 0 and c["exemption_left"] == 124000

def test_tax_gold_split_bonus_intraday_dividend():
    r = report([row("2025-05-01", "BUY", 10, 50, "GOLDBEES"), row("2026-06-01", "SELL", 10, 70, "GOLDBEES")])
    assert r["gains"]["lt_other"] == 200 and r["gains_tax"] == 26  # no 1.25 lakh exemption
    r = report([row("2025-01-01", "BUY", 10, 100), row("2026-05-01", "BONUS", factor=2), row("2026-06-01", "SELL", 20, 80)])
    assert r["gains"] == {"st_eq": 800, "lt_eq": -200, "st_other": 0, "lt_other": 0, "debt": 0}
    r = report([row("2025-01-01", "BUY", 10, 100), row("2026-05-01", "SPLIT", factor=5), row("2026-06-01", "SELL", 50, 30)])
    assert r["gains"]["lt_eq"] == 500
    r = report([row("2026-06-01", "BUY", 5, 100), row("2026-06-01", "SELL", 5, 110), row("2026-06-02", "DIVIDEND", price=1000)])
    assert r["intraday"] == 50 and not r["rows"] and r["total_tax"] == 312
    r = report([row("2026-06-01", "SELL", 5, 110)])
    assert r["skipped"] == ["TCS"]
    assert report([row("2026-03-31", "DIVIDEND", price=1000)])["dividends"] == 0  # previous FY

def test_past_dated_trades_and_date_change(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset(); buy(5, 200)
    main.trade({"symbol": "TCS", "side": "BUY", "qty": 5, "price": 100, "date": "2025-01-06"})
    main.trade({"symbol": "TCS", "side": "SELL", "qty": 5, "price": 150, "date": "2026-05-04"})
    assert main.load("holdings", {})["TCS"]["avg"] == 200 and main.load("realized", 0) == 250 and [e["price"] for e in main.load("ledger", [])] == [100, 150, 200]
    r = main.tax_estimate(2026)
    assert r["rows"][0]["term"] == "long" and r["gains"]["lt_eq"] == 250  # FIFO: the 100 lot is sold first
    before = books()
    e = main.load("ledger", [])[0]
    main.change_date({"ts": e["ts"], "symbol": "TCS", "side": "BUY", "date": "2025-08-01"})
    assert main.tax_estimate(2026)["rows"][0]["term"] == "short"
    main.undo()
    assert books() == before and main.tax_estimate(2026)["rows"][0]["term"] == "long"
    for bad in ({"side": "SELL", "qty": 99, "date": "2025-02-01"}, {"side": "BUY", "date": "2099-01-01"}, {"side": "BUY", "date": "kal"}):
        with pytest.raises(main.HTTPException):
            main.trade({"symbol": "TCS", "qty": 1, "price": 100, **bad})
    assert books() == before
    with pytest.raises(main.HTTPException):
        main.tax_estimate(2024)

def test_same_ex_date_entries_stay_distinct(monkeypatch):
    monkeypatch.setattr(main, "http", fake)
    reset()
    for s in ("TCS", "INFY"):
        main.trade({"symbol": s, "side": "BUY", "qty": 2, "price": 100, "date": "2025-01-06"})
    for s in ("TCS", "INFY"):
        main.corporate({"symbol": s, "type": "SPLIT", "new": 2, "old": 1, "date": "2026-01-05"})
    ledger = main.load("ledger", [])
    assert len({e["ts"] for e in ledger}) == 4
    target = next(e for e in ledger if e["side"] == "SPLIT" and e["symbol"] == "INFY")
    main.delete_entry({"ts": target["ts"], "symbol": "INFY", "side": "SPLIT"})
    h = main.load("holdings", {})
    assert h["TCS"]["qty"] == 4 and h["INFY"]["qty"] == 2


def market(*unknown):
    """TCS, HDFCBANK and NIFTYBEES move together, RELIANCE on its own."""
    rng = random.Random(7)
    base, own = [[rng.gauss(0, .015) for _ in range(200)] for _ in range(2)]
    noise = {s: [rng.gauss(0, .003) for _ in range(200)] for s in ("TCS", "HDFCBANK", "NIFTYBEES", "RELIANCE", "INFY")}
    def candles(s):
        price, out = 100.0, []
        for i in range(200):
            price *= 1 + (own if s == "RELIANCE" else base)[i] + noise.get(s, noise["INFY"])[i]
            out.append({"date": f"{datetime(2026, 1, 1) + timedelta(days=i):%Y-%m-%d} 00:00", "close": price, "high": price, "low": price})
        return out
    def http(url, body=None, timeout=45):
        if "/history/" in url:
            s = url.split("/history/")[1].split("?")[0]
            return None if s in unknown else {"candles": candles(s)}
        return {}
    return http

def rows(*symbols):
    return [{"symbol": s, "sector": main.UNIVERSE[s], "price": 100, "score": 90 - i, "state": "BUY", "weak": False, "buy_low": 99, "buy_high": 101, "stop": 90, "target1": 120} for i, s in enumerate(symbols)]

def held(*symbols):
    return {s: {"qty": 1, "avg": 100, "stop": 1, "target": 10**6, "horizon": "mid"} for s in symbols}

@pytest.fixture(autouse=True)
def fresh_returns():
    main.returns_cache.clear()
    main.save("settings", {})

def test_correlation_values(monkeypatch):
    monkeypatch.setattr(main, "http", market("INFY"))
    assert main.correlation("TCS", "HDFCBANK") > .9 and abs(main.correlation("TCS", "RELIANCE")) < .3
    assert main.correlation("TCS", "INFY") is None and main.closest("TCS", ["INFY"]) == (None, False)
    assert main.closest("TCS", ["NIFTYBEES", "TCS"]) == (None, True)  # ETFs and itself are not compared

def test_split_jump_and_short_overlap():
    days = [f"{datetime(2026, 1, 1) + timedelta(days=i):%Y-%m-%d}" for i in range(80)]
    main.remember_returns("X", [{"date": d, "close": 100 if i < 40 else 20} for i, d in enumerate(days)])
    assert days[40] not in main.returns_cache["X"][1] and len(main.returns_cache["X"][1]) == 78
    main.remember_returns("Y", [{"date": d, "close": 100 + i} for i, d in enumerate(days[:30])])
    assert main.correlation("X", "Y") is None

def test_plan_skips_look_alikes(monkeypatch):
    reset()
    monkeypatch.setattr(main, "http", market())
    monkeypatch.setattr(main, "ranked", lambda h: rows("TCS", "HDFCBANK", "RELIANCE"))
    p = main.plan(100000, "mid")
    assert [x["symbol"] for x in p["positions"]] == ["TCS", "RELIANCE"] and p["skipped"][0]["symbol"] == "HDFCBANK" and p["skipped"][0]["with"] == "TCS"
    main.set_settings({"max_corr_pct": 100})
    assert len(main.plan(100000, "mid")["positions"]) == 3
    main.set_settings({"max_corr_pct": 70})
    main.save("holdings", held("HDFCBANK"))
    p = main.plan(100000, "mid")
    assert [x["symbol"] for x in p["positions"]] == ["RELIANCE"] and p["skipped"][0]["with"] == "HDFCBANK"

def test_plan_still_works_without_data(monkeypatch):
    reset()
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    monkeypatch.setattr(main, "ranked", lambda h: rows("TCS", "HDFCBANK"))
    p = main.plan(100000, "mid")
    assert len(p["positions"]) == 2 and "note" in p["positions"][1] and not p["skipped"]

def test_review_pairs_and_switch(monkeypatch):
    reset()
    monkeypatch.setattr(main, "http", market())
    weak = {"symbol": "INFY", "sector": "IT", "price": 100, "score": 10, "state": "WAIT", "weak": True, "buy_low": 1, "buy_high": 2}
    monkeypatch.setattr(main, "scan", lambda h, *a, **k: rows("HDFCBANK", "RELIANCE") + [weak])
    h = held("TCS", "INFY"); h["INFY"]["weak_weeks"] = ["2000-01"]
    main.save("holdings", h)
    out = main.review()
    assert out["pairs"] == [{"a": "TCS", "b": "INFY", "corr": out["pairs"][0]["corr"]}]
    switch = next(a for a in out["advice"] if a["symbol"] == "INFY")
    assert switch["action"] == "SWITCH" and "RELIANCE" in switch["why"]  # HDFCBANK moves like TCS, which stays


def test_stop_moves_to_cost_then_trails_and_never_falls():
    h = {"avg": 100, "stop": 90, "target": 140}
    for price, stop in ((110, 90), (115, 103), (120, 108), (130, 118), (120, 118), (90, 118)):
        main.update_levels(h, price)
        assert h["stop"] == stop, price
    h = {"avg": 100, "stop": 80, "target": 120}  # half way to target comes before the trail starts
    main.update_levels(h, 110)
    assert h["stop"] == 100

def test_weak_score_needs_two_different_weeks():
    h = {"avg": 100, "stop": 90, "target": 140}
    signal = lambda score, week, sym="TCS", price=100: main.exit_signal(sym, h, price, score, week)
    assert signal(30, "2026-01") == "WEAK" and signal(30, "2026-01") == "WEAK"
    assert signal(30, "2026-02") == "WEAK_CONFIRMED"
    assert signal(60, "2026-03") is None and signal(30, "2026-04") == "WEAK"  # one good week resets the count
    assert signal(30, "2026-05", price=90) == "STOP" and signal(30, "2026-05", price=140) == "TARGET"
    assert signal(30, "2026-06", sym="NIFTYBEES") is None

def test_buy_levels_and_target_bump():
    a = {"stop": 90, "target1": 130, "score": 70}
    assert main.start_levels(a, 100, "mid") == {"horizon": "mid", "stop": 90, "target": 130, "score": 70}
    assert main.start_levels(None, 100, "mid")["stop"] == 88 and main.start_levels(a, 140, "mid")["target"] == 168
    h = {"avg": 100, "stop": 90, "target": 130}
    main.after_target_sale(h, 120)
    assert h["target"] == 130
    main.after_target_sale(h, 132)
    assert (h["target"], h["stop"]) == (151.8, 100)


def follow(positions):
    """Record every suggested buy, as a user following the advice would."""
    for p in positions:
        main.trade({"symbol": p["symbol"], "side": "BUY", "qty": p["qty"], "price": p["price"]})

def market_rows(weak):
    etfs = [{"symbol": s, "sector": "ETF", "price": 100, "score": 70, "state": "BUY", "weak": weak and s == "NIFTYBEES"} for s in ("NIFTYBEES", "GOLDBEES")]
    return etfs + rows("TCS", "RELIANCE", "SUNPHARMA", "MARUTI", "ITC", "BHARTIARTL", "TITAN")

@pytest.mark.parametrize("weak, ceiling", [(True, 35000), (False, 100000)])
def test_following_the_plan_again_stays_inside_the_limits(monkeypatch, weak, ceiling):
    reset()
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    monkeypatch.setattr(main, "ranked", lambda h: market_rows(weak))
    main.add_cash({"amount": 100000})
    for _ in range(4):
        follow(main.plan(main.load("cash", 0), "mid")["positions"])
    held_now = main.load("holdings", {})
    cost = {s: h["qty"] * h["avg"] for s, h in held_now.items()}
    assert sum(cost.values()) <= ceiling
    assert cost["NIFTYBEES"] <= 15000 and cost["GOLDBEES"] <= 15000
    again = main.plan(main.load("cash", 0), "mid")
    assert again["positions"] == [] and bool(again["note"]) == (main.load("cash", 0) >= main.MIN_ORDER)

def test_new_money_tops_up_only_the_shortfall(monkeypatch):
    reset()
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    monkeypatch.setattr(main, "ranked", lambda h: market_rows(False))
    main.add_cash({"amount": 100000})
    follow(main.plan(100000, "mid")["positions"])
    main.add_cash({"amount": 20000})
    p = main.plan(main.load("cash", 0), "mid")
    etfs = {x["symbol"]: x["amount"] for x in p["positions"] if x["sector"] == "ETF"}
    assert etfs == {"NIFTYBEES": 2900, "GOLDBEES": 2900}  # 15% of the portfolio (1.2 lakh less charges), less what is held
    assert all(x["amount"] >= main.MIN_ORDER - x["price"] for x in p["positions"])
    assert sum(x["amount"] for x in p["positions"]) <= main.load("cash", 0)

def test_weak_market_allows_another_round_only_after_some_days(monkeypatch):
    reset()
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    monkeypatch.setattr(main, "ranked", lambda h: market_rows(True))
    main.add_cash({"amount": 100000})
    follow(main.plan(100000, "mid")["positions"])
    spent = 100000 - main.load("cash", 0)
    assert main.plan(main.load("cash", 0), "mid")["positions"] == []
    now = main.today()
    monkeypatch.setattr(main, "today", lambda: now + timedelta(days=main.WEAK_DAYS))
    p = main.plan(main.load("cash", 0), "mid")
    again = sum(x["amount"] for x in p["positions"])
    assert 0 < again <= main.load("cash", 0) * .35 and 100000 - spent >= main.load("cash", 0) - .01 and spent <= 35000 * 1.002  # plus charges
    assert not [x for x in p["positions"] if x["sector"] == "ETF"]  # ETFs are already at their share
