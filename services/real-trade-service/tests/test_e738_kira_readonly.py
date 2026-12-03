"""E738: the read-only KIRA routes. kira_view is pure; the source checks need no framework; the HTTP test needs FastAPI."""
import ast
import os

import pytest

import kira_view

_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = "k" * 40


def test_key_rules(monkeypatch):
    lim = kira_view.RateLimiter()
    monkeypatch.delenv("KIRA_READ_KEY", raising=False)
    assert kira_view.check_key("", lim) == 503
    monkeypatch.setenv("KIRA_READ_KEY", "short")
    assert kira_view.check_key("short", lim) == 503
    monkeypatch.setenv("KIRA_READ_KEY", KEY)
    assert kira_view.check_key("", lim) == 401
    assert kira_view.check_key("नमस्ते", lim) == 401
    assert [kira_view.check_key(KEY, lim) for _ in range(31)] == [200] * 30 + [429]


def test_rate_window_slides():
    lim = kira_view.RateLimiter(limit=2, window=60)
    assert lim.allow(0) and lim.allow(1) and not lim.allow(59) and lim.allow(60)


def test_portfolio_shape_and_missing_price_is_never_filled_in():
    rows = [{"symbol": "AAA", "qty_open": 10, "avg_entry_price": 100.0, "status": "OPEN"},
            {"symbol": "BBB", "qty_open": 5, "avg_entry_price": 50.0, "status": "PENDING_EXIT"}]
    full = kira_view.portfolio_view(rows, {"AAA": 101.5, "BBB": 48.0})
    assert full["positions"][0] == {"symbol": "AAA", "qty": 10, "avg_price": 100.0, "ltp": 101.5, "pnl": 15.0, "status": "OPEN"}
    assert full["total_pnl"] == 5.0 and full["price_missing"] == 0
    part = kira_view.portfolio_view(rows, {"AAA": 101.5})
    assert part["positions"][1]["ltp"] is None and part["positions"][1]["pnl"] is None
    assert part["total_pnl"] is None and part["price_missing"] == 1
    assert kira_view.portfolio_view([], {})["total_pnl"] == 0


def test_router_is_get_only_and_touches_nothing_that_trades_or_writes():
    tree = ast.parse(open(os.path.join(_DIR, "kira_router.py"), encoding="utf-8").read())
    verbs, imported, attrs = set(), set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            attrs.add(n.attr)
            if isinstance(n.value, ast.Name) and n.value.id == "router":
                verbs.add(n.attr)
        if isinstance(n, ast.Import):
            imported.update(a.name for a in n.names)
        if isinstance(n, ast.ImportFrom):
            imported.add(n.module)
    assert verbs == {"get"}
    assert not attrs & {"commit", "add", "add_all", "delete", "merge", "flush", "execute", "update", "post", "put", "patch"}
    assert imported <= {"__future__", "logging", "httpx", "fastapi", "starlette.concurrency", "config", "kira_view", "models", "db",
                        "market_feed.feed", "os"}


def test_main_mounts_the_router():
    src = open(os.path.join(_DIR, "main.py"), encoding="utf-8").read()
    assert "app.include_router(_kira_router)" in src


def test_http_status_codes(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import kira_router

    monkeypatch.setenv("KIRA_READ_KEY", KEY)
    monkeypatch.setattr(kira_router, "_LIMITER", kira_view.RateLimiter())
    monkeypatch.setattr(kira_router, "_open_real_positions",
                        lambda: [{"symbol": "AAA", "qty_open": 2, "avg_entry_price": 10.0, "status": "OPEN"}])

    async def prices(symbols):
        return {"AAA": 11.0}
    monkeypatch.setattr(kira_router, "_display_prices", prices)
    app = FastAPI()
    app.include_router(kira_router.router)
    c = TestClient(app)
    h = {"x-kira-key": KEY}
    assert c.get("/kira/health").status_code == 401
    assert c.get("/kira/health", headers=h).json()["ok"] is True
    assert c.post("/kira/portfolio", headers=h).status_code == 405
    body = c.get("/kira/portfolio", headers=h).json()
    assert body["total_pnl"] == 2.0 and body["as_of"]
    assert c.get("/kira/quote?symbol=a%20b", headers=h).status_code == 422


def test_quotes_are_filtered_and_carry_their_own_age():
    cache = {"age_sec": 20, "meta": {"quote_ts": {"AAA": 1000.0}},
             "quotes": {"AAA": {"price": 10.5, "previous_close": 10, "day_change_pct": 5.0}, "BBB.NS": {"price": 7}, "ZZZ": {"price": 1}}}
    v = kira_view.quotes_view(cache, ["AAA", "BBB", "CCC"], now_ts=1600.0)
    assert v["quotes"]["AAA"] == {"ltp": 10.5, "previous_close": 10.0, "change_pct": 5.0, "age_sec": 600}
    assert v["quotes"]["BBB"]["age_sec"] == 20.0 and v["missing"] == ["CCC"] and "ZZZ" not in v["quotes"]
    assert kira_view.parse_symbols("tcs, M&M,tcs") == ["TCS", "M&M"]
    assert kira_view.parse_symbols("") is None and kira_view.parse_symbols("A,b c") is None
    assert kira_view.parse_symbols(",".join(f"S{i}" for i in range(101))) is None


def test_today_totals_and_ist_day_start():
    from datetime import datetime, timezone
    assert kira_view.ist_day_start_utc(datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)) == datetime(2026, 12, 3, 18, 30)
    rows = [{"symbol": "A", "realized_pnl": 50.0, "net_realized_pnl": 40.0}, {"symbol": "B", "realized_pnl": -20.0, "net_realized_pnl": None}]
    v = kira_view.today_view(rows)
    assert (v["closed"], v["gross_pnl"], v["net_pnl"], v["winners"], v["losers"]) == (2, 30.0, None, 1, 1)
    assert kira_view.today_view([])["net_pnl"] == 0


def test_position_stocks_open_rows_only():
    v = kira_view.position_stocks_view([
        {"symbol": "A", "status": "OPEN", "quantity": 3, "entry_price": 10.0, "current_price": 11.0, "unrealized_pnl": 3.0, "side": "LONG"},
        {"symbol": "B", "status": "CLOSED"}, "junk"])
    assert v["count"] == 1 and v["total_pnl"] == 3.0 and v["positions"][0]["qty"] == 3
    v = kira_view.position_stocks_view([{"symbol": "C", "status": "EXIT_LEGS_REJECTED", "unrealized_pnl": None}])
    assert v["total_pnl"] is None and v["price_missing"] == 1
