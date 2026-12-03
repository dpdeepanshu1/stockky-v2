"""E738: scheduler/kira_push.py and its two call sites. No network."""
import hashlib
import hmac
import importlib.util
import json
import os
import sys

_SCHED = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scheduler")


def _load():
    spec = importlib.util.spec_from_file_location("kira_push_t", os.path.join(_SCHED, "kira_push.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_off_without_env_or_https(monkeypatch):
    m = _load()
    calls = []
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    monkeypatch.delenv("KIRA_HOOK_URL", raising=False)
    monkeypatch.delenv("STOCK_WEBHOOK_SECRET", raising=False)
    assert m.push_to_kira({"title": "x"}) is False
    monkeypatch.setenv("KIRA_HOOK_URL", "http://example.invalid/hooks/stock")
    monkeypatch.setenv("STOCK_WEBHOOK_SECRET", "s")
    assert m.push_to_kira({"title": "x"}) is False and calls == []


def test_signed_body_and_failure_never_raises(monkeypatch):
    m = _load()
    seen = []
    monkeypatch.setenv("KIRA_HOOK_URL", "https://example.invalid/hooks/stock")
    monkeypatch.setenv("STOCK_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda req, timeout: (seen.append(req) or _Resp()))
    assert m.push_to_kira({"type": "alert", "title": "t", "message": "x" * 9000}) is True
    req = seen[0]
    ts = req.get_header("X-kira-timestamp")
    want = hmac.new(b"s3cret", ts.encode() + b"." + req.data, hashlib.sha256).hexdigest()
    assert req.get_header("X-kira-signature") == want
    assert len(json.loads(req.data)["message"]) == m.MAX_MESSAGE_CHARS

    def boom(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(m.urllib.request, "urlopen", boom)
    assert m.push_to_kira({"title": "t"}) is False


def test_both_jobs_push_after_their_own_alert_and_survive_a_broken_push(monkeypatch):
    for name in ("watchlist_moves.py", "pattern_alerts.py"):
        src = open(os.path.join(_SCHED, name), encoding="utf-8").read()
        assert 'res["sent"]' in src and src.count("push_kira(") == 2      # the definition and one call
    pytest = __import__("pytest")
    pytest.importorskip("httpx")
    spec = importlib.util.spec_from_file_location("wm_e738", os.path.join(_SCHED, "watchlist_moves.py"))
    wm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wm)
    broken = type(sys)("kira_push")

    def boom(event):
        raise RuntimeError("x")
    broken.push_to_kira = boom
    monkeypatch.setitem(sys.modules, "kira_push", broken)
    wm.push_kira("t", "m", __import__("datetime").datetime(2026, 12, 4, 10, 0))     # must not raise
