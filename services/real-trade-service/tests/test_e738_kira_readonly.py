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
                        "market_feed.feed"}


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
