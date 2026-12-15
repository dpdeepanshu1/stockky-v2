"""The pipeline tracker (stages, progress, time estimate, log), the reasons behind a pick, the language setting and /activity."""
import os, sys, tempfile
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
