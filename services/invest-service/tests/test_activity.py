"""The pipeline tracker (stages, progress, time estimate, log), the reasons behind a pick, the language setting and /activity."""
import os, sys, tempfile, time
os.environ["INVEST_DATA_DIR"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from datetime import datetime
import pytest
import activity, main, messages


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def pipe(**kw):
    clock = Clock()
    return activity.Pipeline(now=clock, **kw), clock


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(main, "start_build", lambda: None)
    real = main.pipe
    yield
    main.pipe = real  # the tests below swap in a pipeline with a fake clock


def test_stages_progress_and_a_time_estimate_from_the_pace_so_far():
    p, clock = pipe()
    assert p.begin("auto", [("prices", 100), ("deep", 10), ("advice", 1)])
    p.start("prices")
    for i in range(20):
        clock.t += 1
        p.step("prices", f"S{i}")
    s = p.snapshot()
    prices = s["stages"][0]
    assert s["running"] and prices["done"] == 20 and prices["percent"] == 20 and prices["current"] == "S19"
    assert prices["eta_s"] == 80  # 1 s per stock, 80 stocks left
    assert s["stages"][1]["status"] == "wait" and s["stages"][1]["eta_s"] == 40
    assert s["eta_s"] == 80 + 10 * 4 + 25  # defaults for the stages that have not run: 4 s per deep item, 25 s advice
    assert 0 < s["percent"] < 100 and s["finish_at"] == s["now"] + s["eta_s"]


def test_a_second_job_cannot_start_and_the_first_one_finishes_cleanly():
    p, clock = pipe()
    assert p.begin("scan", [("prices", 4)]) and not p.begin("review", [("deep", 1)]) and p.running()
    p.start("prices")
    for _ in range(4):
        clock.t += 2
        p.step("prices", "X")
    p.finish("prices"); p.end(True)
    s = p.snapshot()
    assert not s["running"] and s["ok"] is True and s["percent"] == 100 and s["eta_s"] is None
    assert s["stages"][0]["status"] == "done" and s["stages"][0]["took_s"] == 8
    assert s["log"][-1]["en"].startswith("Finished in 8s") and p.begin("review", [("deep", 1)])


def test_the_pace_of_a_finished_stage_is_remembered_for_the_next_estimate():
    saved = []
    p, clock = pipe(remember=saved.append)
    p.begin("scan", [("prices", 10)]); p.start("prices")
    clock.t += 20
    p.finish("prices")
    assert saved[-1] == {"prices": 2.0}
    q, _ = pipe(timings=saved[-1])
    q.begin("scan", [("prices", 50)])
    assert q.snapshot()["stages"][0]["eta_s"] == 100


def test_a_failed_stage_and_the_log_keep_their_text_in_both_languages():
    p, clock = pipe()
    p.begin("scan", [("prices", 5)]); p.start("prices")
    p.log("log_prices_fail", "err", got=1, total=5); p.fail("prices", "boom"); p.end(False, "boom")
    s = p.snapshot()
    assert s["ok"] is False and s["error"] == "boom" and s["stages"][0]["status"] == "fail"
    ev = s["log"][0]
    assert ev["tone"] == "err" and "only 1 of 5" in ev["en"] and "sirf 1/5" in ev["hi"]


def test_the_log_is_capped():
    p, _ = pipe()
    for i in range(200):
        p.log("log_error", "err", error=str(i))
    assert len(p.snapshot()["log"]) == activity.LOG_KEEP


def test_every_message_formats_in_both_languages():
    import re
    for code, (en, hi) in messages.M.items():
        assert set(re.findall(r"{(\w+)", en)) == set(re.findall(r"{(\w+)", hi)), code


GOOD = {"symbol": "TCS", "sector": "IT", "price": 120, "score": 85, "state": "BUY", "weak": False, "buy_low": 115, "buy_high": 121, "stop": 100,
        "target1": 140, "target2": 150, "sma200": 100, "sma50": 110, "dd": 12, "capped": False,
        "sig": {"above200": True, "golden": True, "up3m": True, "up1y": True},
        "facts": {"roe": 22, "roce": 25, "debt_to_equity": .2, "revenue_growth": 15, "earnings_growth": 20, "pe_ratio": 22},
        "news": {"score": 70, "count": 4}}


def test_reasons_say_what_is_good_and_what_is_not():
    en = [x["en"] for x in messages.explain(GOOD)]
    for needle in ("above its 200-day average", "Return on equity 22%", "Low debt", "inside the buy range ₹115-121", "Stop ₹100", "Recent news is positive"):
        assert any(needle in t for t in en), needle
    bad = {**GOOD, "state": "WAIT", "weak": True, "dd": 45, "capped": True, "sig": {"above200": False, "golden": False, "up3m": False, "up1y": False},
           "facts": {"roe": 6, "debt_to_equity": 2.5}, "news": {"score": 20, "count": 3}}
    tones = {x["en"]: x["tone"] for x in messages.explain(bad)}
    for needle in ("below its 200-day average", "Fell 45%", "held at 60 at most", "only 6%", "High debt", "Wait: this app does not buy", "news is negative"):
        match = [t for k, t in tones.items() if needle in k]
        assert match == ["warn"], needle
    assert not any("inside the buy range" in k for k in tones)


def test_a_row_with_little_data_still_explains_without_crashing():
    assert messages.explain({}) == []
    thin = messages.explain({"symbol": "X", "price": 10, "state": "WAIT", "weak": False, "buy_low": 9, "buy_high": 11})
    assert [x["tone"] for x in thin] == ["info"]


def test_a_real_score_carries_the_signals_the_reasons_need():
    closes = [100 + i * 0.5 for i in range(260)]
    r = main.score_series("TCS", closes, [c + 1 for c in closes], [c - 1 for c in closes], "mid", {"roe": 22, "roce": 25}, {"news_score": 70, "headline_count": 3})
    assert r["sig"]["above200"] and r["sma200"] < r["price"] and r["facts"]["roe"] == 22 and r["news"] == {"score": 70, "count": 3} and r["capped"] is False
    assert any("above its 200-day" in x["en"] for x in messages.explain(r))
    unknown = main.score_series("TCS", closes, [c + 1 for c in closes], [c - 1 for c in closes], "mid", {}, {})
    assert unknown["score"] <= 60 and unknown["facts"] == {} and unknown["news"] == {}


def test_a_planned_buy_carries_its_reasons():
    main.save("holdings", {}); main.save("ledger", []); main.save("cash", 0)
    rows = [{**GOOD, "symbol": s, "sector": main.UNIVERSE[s], "price": 100, "score": 90 - i} for i, s in enumerate(("TCS", "HDFCBANK", "RELIANCE"))]
    import pytest as _p
    mp = _p.MonkeyPatch(); mp.setattr(main, "ranked", lambda h: rows); mp.setattr(main, "http", lambda *a, **k: None)
    try:
        out = main.plan(10000, "mid")
    finally:
        mp.undo()
    assert out["positions"]
    for pos in out["positions"]:
        ens = [x["en"] for x in pos["reasons"]]
        assert any("buy range" in t for t in ens) and any("no single stock" in t for t in ens)
        assert all(set(x) >= {"tone", "en", "hi"} for x in pos["reasons"])


def test_language_setting_accepts_only_en_or_hi():
    assert main.cfg()["lang"] in ("hi", "en")
    assert main.set_settings({"lang": "en"})["lang"] == "en"
    with pytest.raises(main.HTTPException):
        main.set_settings({"lang": "fr"})
    main.set_settings({"lang": "hi"})


def test_next_slot_skips_weekends_and_past_slots():
    slots = "08:45,09:25,15:05"
    ist = main.IST
    assert main.next_slot(datetime(2026, 12, 14, 9, 0, tzinfo=ist), slots) == {"at": "09:25", "day": "2026-12-14", "in_s": 1500}
    assert main.next_slot(datetime(2026, 12, 14, 16, 0, tzinfo=ist), slots)["day"] == "2026-12-15"
    fri = main.next_slot(datetime(2026, 12, 18, 16, 0, tzinfo=ist), slots)
    assert fri["day"] == "2026-12-21" and fri["at"] == "08:45"


def test_activity_endpoint_reports_the_live_job_and_freshness():
    main.pipe = pipe()[0]
    main.pipe.begin("scan", [("prices", 10), ("deep", 5)]); main.pipe.start("prices"); main.pipe.step("prices", "TCS", 3)
    a = main.get_activity()
    assert a["running"] and a["stages"][0]["done"] == 3 and a["next_run"]["at"] and set(a["fresh"]) == {"prices_at", "stocks_ok", "stocks_total", "ranking_at", "advice_at"}
    assert a["fresh"]["stocks_total"] == len(main.UNIVERSE)


def test_a_manual_scan_while_a_job_runs_is_refused():
    p = pipe()[0]; p.begin("review", [("deep", 1)])
    main.pipe = p
    with pytest.raises(main.HTTPException) as e:
        main.start_scan()
    assert e.value.status_code == 409


def test_shortlist_build_reports_prices_stage(monkeypatch):
    main.pipe = pipe()[0]
    monkeypatch.setattr(main, "SCAN_DELAY", 0)
    monkeypatch.setattr(main, "UNIVERSE", {"TCS": "IT", "INFY": "IT"})
    monkeypatch.setattr(main, "analyze", lambda s, h="mid", light=False: {"weak": False, "parts": {"trend": 80, "risk": 90}})
    main.build_shortlist()
    s = main.pipe.snapshot()
    assert not s["running"] and s["ok"] is True and s["stages"][0]["status"] == "done" and s["stages"][0]["total"] == 2
    assert any("Price scan done" in e["en"] for e in s["log"])


def test_review_tracks_its_stages_and_gives_both_languages(monkeypatch):
    main.pipe = pipe()[0]
    main.save("holdings", {}); main.save("cash", 0); main.save("watch", [])
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    monkeypatch.setattr(main, "analyze", lambda s, h="mid", light=False: None)
    main.review()
    s = main.pipe.snapshot()
    assert s["ok"] is True and [x["status"] for x in s["stages"]] == ["done", "done"]
    assert any("Advice ready" in e["en"] for e in s["log"]) and any("Telegram message NOT delivered" in e["en"] for e in s["log"])


def test_a_failing_review_ends_the_job_with_the_error(monkeypatch):
    main.pipe = pipe()[0]
    monkeypatch.setattr(main, "scan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("feed down")))
    with pytest.raises(RuntimeError):
        main.review()
    s = main.pipe.snapshot()
    assert s["ok"] is False and "feed down" in s["error"]


def _series(n=300, step=0.5):
    cl = [100 + i * step for i in range(n)]
    return cl, [c + 1 for c in cl], [c - 1 for c in cl]


def test_three_horizons_use_their_own_levels_and_the_old_two_are_unchanged():
    cl, hi, lo = _series()
    f = {"roe": 22, "roce": 25}
    rows = {h: main.score_series("TCS", cl, hi, lo, h, f, {}) for h in main.HORIZONS}
    assert [r["horizon"] for r in rows.values()] == ["short", "mid", "long"]
    s, m, l = rows["short"], rows["mid"], rows["long"]
    risk = lambda r: (r["buy_low"] + r["buy_high"]) / 2 - r["stop"]
    assert risk(s) < risk(m) < risk(l)  # a short trade risks less than a mid one, a long one the most
    assert s["target1"] - s["buy_high"] < m["target1"] - m["buy_high"]
    assert "mom" in s["parts"] and "mom" not in m["parts"] and m["parts"] == main.score_series("TCS", cl, hi, lo, "mid", f, {})["parts"]
    assert main.score_series("TCS", cl, hi, lo, "nonsense", f, {})["horizon"] == "mid"


def test_short_term_buy_needs_the_price_above_the_50_day_average():
    cl, hi, lo = _series()
    cl2 = cl[:-10] + [cl[-11] - 12 - i for i in range(10)]  # a sharp fall: still above the 200-day average, below the 50-day
    r = {h: main.score_series("TCS", cl2, [c + 1 for c in cl2], [c - 1 for c in cl2], h, {"roe": 22}, {}) for h in ("short", "mid")}
    assert r["short"]["sig"]["above200"] and not r["short"]["sig"]["above50"]
    assert r["short"]["state"] == "WAIT" and r["mid"]["state"] in ("BUY", "WAIT")


def test_short_term_reasons_mention_the_fast_trend_and_the_rule():
    cl, hi, lo = _series()
    r = main.score_series("TCS", cl, hi, lo, "short", {"roe": 22, "roce": 25}, {})
    ens = [x["en"] for x in messages.explain(r)]
    assert any("50-day average" in t for t in ens) and any("Up " in t and "last month" in t for t in ens) and any("Short-term trade" in t for t in ens)
    assert not any("Short-term trade" in x["en"] for x in messages.explain(main.score_series("TCS", cl, hi, lo, "mid", {"roe": 22}, {})))


def test_short_term_holding_exits_faster_and_trails_tighter():
    long_h = {"horizon": "long", "avg": 100, "stop": 88, "target": 140, "qty": 1}
    short_h = {"horizon": "short", "avg": 100, "stop": 94, "target": 110, "qty": 1}
    mid_h = {"horizon": "mid", "avg": 100, "stop": 88, "target": 140, "qty": 1}
    assert main.exit_signal("X", short_h, 100, 30, "2026-50") == "WEAK_CONFIRMED"  # one weak week is enough
    assert main.exit_signal("X", mid_h, 100, 30, "2026-50") == "WEAK"
    short_h.update(high=100, risk=6); main.update_levels(short_h, 107)
    mid_h.update(high=100, risk=12); main.update_levels(mid_h, 119)
    assert short_h["stop"] == round(107 - 0.8 * 6, 2) and mid_h["stop"] == round(119 - 1.2 * 12, 2)
    assert main.start_levels(None, 200, "short") == {"horizon": "short", "stop": 188.0, "score": None, "target": 220.0}
    assert main.start_levels(None, 200, "mid")["stop"] == 176.0


def test_one_download_per_stock_scores_every_horizon(monkeypatch):
    calls = []
    cl, hi, lo = _series()
    def fake_http(url, body=None, timeout=45):
        calls.append(url)
        if "/history/" in url:
            return {"candles": [{"close": c, "high": h, "low": l} for c, h, l in zip(cl, hi, lo)]}
        return {"roe": 22, "roce": 25}
    monkeypatch.setattr(main, "http", fake_http)
    main.market_cache[:] = [time.time() + 3600, 0.05]  # the market return is read once in 12 h, not per stock
    with main.fetch_cache():
        got = {h: main.analyze("TCS", h) for h in main.HORIZONS}
    assert len(calls) == 3 and all(got.values())  # history, fundamentals, news once
    calls.clear()
    main.analyze("TCS", "mid"); main.analyze("TCS", "long")
    assert len(calls) == 6  # outside the block nothing is cached


def test_plan_and_ideas_accept_short_and_fall_back_to_mid_for_nonsense(monkeypatch):
    seen = []
    monkeypatch.setattr(main, "ranked", lambda h: seen.append(h) or [])
    main.get_plan(1000, "short"); main.get_plan(1000, "weird"); main.ideas("short")
    assert seen == ["short", "mid", "short"]


def test_trade_records_the_short_horizon(monkeypatch):
    main.save("holdings", {}); main.save("ledger", []); main.save("cash", 100000)
    monkeypatch.setattr(main, "http", lambda *a, **k: None)
    main.trade({"symbol": "TCS", "side": "BUY", "qty": 2, "price": 100, "horizon": "short"})
    h = main.load("holdings", {})["TCS"]
    assert h["horizon"] == "short" and h["stop"] == 94.0 and h["target"] == 110.0
    for k, v in (("holdings", {}), ("ledger", []), ("cash", 0), ("realized", 0), ("fees", 0), ("dividends", 0), ("undo", None)):
        main.save(k, v)  # the other test files start from the state they find


def test_page_ranking_never_scans_inside_the_request(monkeypatch):
    """The 504 bug: /plan and /ideas ran a minutes-long scan inside the request. Now they serve the saved ranking, however old."""
    calls = []
    monkeypatch.setattr(main, "start_build", lambda: calls.append("build"))
    monkeypatch.setattr(main, "scan", lambda *a, **k: calls.append("scan") or [])
    main.save("scan:mid", {})
    assert main.ranked("mid") == [] and calls == ["build"]
    old = [{"symbol": "TCS", "score": 80}]
    main.save("scan:mid", {"ts": main.time.time() - 99999, "rows": old})
    assert main.ranked("mid") == old and calls == ["build", "build"]  # old rows are served and a refresh starts in the background
    assert "scan" not in calls
    main.save("scan:mid", {})


def test_bad_candles_skip_one_stock_instead_of_stopping_the_scan(monkeypatch):
    good = [{"date": f"2025-{1 + i // 28:02d}-{1 + i % 28:02d}", "close": 100 + i * .1, "high": 101 + i * .1, "low": 99 + i * .1} for i in range(300)]
    no_high = [{"date": c["date"], "close": c["close"]} for c in good]  # high / low missing
    zero = [{**c, "close": 0.0} for c in good]  # a zero price is dropped
    for rows in (no_high, zero):
        monkeypatch.setattr(main, "http", lambda url, body=None, timeout=45, rows=rows: {"candles": rows} if "/history/" in url else {})
        main.analyze("TCS", "mid", light=True)  # must not raise


def test_plan_survives_nan_and_inf_budget(monkeypatch):
    monkeypatch.setattr(main, "ranked", lambda h: [])
    for b in (float("nan"), float("inf"), -5.0):
        assert main.get_plan(b, "mid")["budget"] == 0


def test_withdraw_more_than_cash_is_refused():
    main.save("cash", 100.0); main.save("ledger", [])
    with pytest.raises(main.HTTPException):
        main.add_money({"type": "WITHDRAW", "amount": 500})
    assert main.load("cash", 0) == 100.0
    with pytest.raises(main.HTTPException):
        main.add_cash({"amount": -500})
    main.add_cash({"amount": -40})
    assert main.load("cash", 0) == 60.0
    main.save("cash", 0); main.save("ledger", []); main.save("undo", None)


def test_admin_token_needs_expiry_and_a_text_subject(monkeypatch):
    import jwt as _jwt
    monkeypatch.setenv("SESSION_SECRET", "x" * 40)
    mk = lambda **c: "Bearer " + _jwt.encode(c, "x" * 40, algorithm="HS256")
    soon = main.time.time() + 600
    assert main.admin(mk(sub="owner", exp=soon)) is None  # accepted: no exception
    for bad in (mk(sub="owner"), mk(sub=5, exp=soon), mk(sub="owner", exp=soon, role="viewer"), "", "Bearer junk"):
        with pytest.raises(main.HTTPException):
            main.admin(bad)
