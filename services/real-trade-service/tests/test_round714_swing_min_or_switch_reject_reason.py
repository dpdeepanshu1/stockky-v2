"""Round 714 (E736): SWING_MIN_TRADE_VALUE guard, the Real-Trade-only OR switch RT_ENTRY_GATE_OR_MODE, the broker reject reason on a dead SELL.
Plain runner: python3 tests/test_round714_swing_min_or_switch_reject_reason.py (service folder), or pytest."""
import ast
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402
from entry_engine import gate_or  # noqa: E402
from swing import lane  # noqa: E402


def _src(*parts):
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


# ---- 1. swing minimum size ----
def test_below_min_value_is_the_size_not_the_cap():
    assert lane.below_min_value(1, 2700.0, 8000.0) is True          # the INDORAMA-size position
    assert lane.below_min_value(2, 3999.0, 8000.0) is True           # 7,998
    assert lane.below_min_value(2, 4000.0, 8000.0) is False          # exactly 8,000 passes
    assert lane.below_min_value(100, 200.0, 8000.0) is False


def test_below_min_value_zero_or_bad_input_means_off():
    for mv in (0, 0.0, None, "", "abc", -5):
        assert lane.below_min_value(1, 100.0, mv) is False
    for q, p in ((0, 100.0), (None, 100.0), (5, None), (5, 0), (-1, 10.0)):
        assert lane.below_min_value(q, p, 8000.0) is False            # nothing to size: never a skip reason


def test_config_default_and_catalog_row():
    assert config.SWING_MIN_TRADE_VALUE == 8000.0
    cat = _src("control", "catalog.py")
    assert 'Flag("SWING_MIN_TRADE_VALUE"' in cat and 'shipped="8000"' in cat and "live=True" in cat.split('Flag("SWING_MIN_TRADE_VALUE"')[1].split("Flag(")[0]
    assert config.SWING_MIN_TRADE_VALUE < config.SWING_MAX_TRADE_VALUE   # a minimum above the cap would block every swing buy


def test_entries_skips_a_small_position_after_sizing_and_before_the_order():
    src = _src("swing", "live.py")
    i_qty, i_min, i_order = src.index("qty = lane.entry_qty("), src.index("lane.below_min_value(qty, limit"), src.index("evaluate_manual_order(")
    assert i_qty < i_min < i_order
    assert 'SWING_MIN_TRADE_VALUE' in src and "below minimum swing value" in src


# ---- 5. Real Trade only OR switch ----
def _set(**kw):
    old = {k: getattr(config, k, None) for k in kw}
    for k, v in kw.items():
        setattr(config, k, v)
    return old


def _restore(old):
    for k, v in old.items():
        setattr(config, k, v)


def test_rt_switch_unset_follows_the_shared_switch():
    old = _set(RT_ENTRY_GATE_OR_MODE="", ENTRY_GATE_OR_MODE="live")
    try:
        assert gate_or.mode() == "live" and gate_or.active()
        config.ENTRY_GATE_OR_MODE = "off"
        assert gate_or.mode() == "off" and not gate_or.active()      # nothing changes for an existing .env
    finally:
        _restore(old)


def test_rt_switch_off_stops_real_trade_only():
    old = _set(RT_ENTRY_GATE_OR_MODE="off", ENTRY_GATE_OR_MODE="live")
    try:
        assert gate_or.mode() == "off" and not gate_or.active()
        ps = (ROOT.parent / "position-stocks-service" / "orders" / "gate_or.py").read_text(encoding="utf-8")
        assert "RT_ENTRY_GATE_OR_MODE" not in ps                      # Position Stocks keeps reading ENTRY_GATE_OR_MODE alone
        assert 'getattr(config, "ENTRY_GATE_OR_MODE"' in ps
    finally:
        _restore(old)


def test_rt_switch_live_wins_over_a_shared_off_and_junk_is_ignored():
    old = _set(RT_ENTRY_GATE_OR_MODE="live", ENTRY_GATE_OR_MODE="off")
    try:
        assert gate_or.mode() == "live"
        config.RT_ENTRY_GATE_OR_MODE = "maybe"
        assert gate_or.mode() == "off"                                # junk = not set = follow the shared switch
    finally:
        _restore(old)


def test_rt_switch_config_reads_the_env():
    tree = ast.parse(_src("config.py"))
    names = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    assert "RT_ENTRY_GATE_OR_MODE" in names
    assert config.RT_ENTRY_GATE_OR_MODE in ("", "live", "off")
    assert "RT_ENTRY_GATE_OR_MODE" in (ROOT.parent.parent / ".env.example").read_text(encoding="utf-8")


# ---- 2. broker reject reason on a dead SELL ----
def _reject_fn():
    """reconcile.py imports SQLAlchemy models, so take the pure helper out of the source and run it on its own."""
    tree = ast.parse(_src("execution", "reconcile.py"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_reject_reason_text")
    ns = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "reconcile_helper", "exec"), ns)
    return ns["_reject_reason_text"]


def test_reject_reason_text_cases():
    f = _reject_fn()
    assert f("Insufficient holding", "DH-906") == " | broker reason: Insufficient holding [DH-906]"
    assert f("RMS: not allowed", None) == " | broker reason: RMS: not allowed"
    assert f(None, "DH-906") == " | broker reason code: [DH-906] (no text)"
    t = f(None, None, {"orderStatus": "REJECTED", "orderId": "1"})
    assert "none in the order row" in t and "orderId,orderStatus" in t      # field names listed so the text can be found next time
    assert f(None, None, None) == "" and f(None, None, {}) == ""
    assert len(f("x" * 500, None)) < 260


def test_dead_sell_logs_and_notes_the_reason():
    src = _src("execution", "reconcile.py")
    assert "came back {status.lower()} with zero fill\" + _reject_reason_text(rejection_reason, rejection_code, broker_row)" in src
    i_log, i_status = src.index("every dead SELL logs the broker's reason"), src.index("order.status = dead_status")
    assert i_log < i_status                                           # logged for every dead SELL, not only the tracked failure path


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
