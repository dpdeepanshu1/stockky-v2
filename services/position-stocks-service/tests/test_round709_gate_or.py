"""Round 709 (E731): the OR group over time_machine / order_flow / structure on the LONG entry. Plain runner: python3 tests/test_round709_gate_or.py (service folder)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from orders import gate_or


def setcfg(**kw):
    old = {k: getattr(config, k, None) for k in kw}
    for k, v in kw.items():
        setattr(config, k, v)
    return old


def restore(old):
    for k, v in old.items():
        setattr(config, k, v)


def test_defaults():
    assert gate_or.mode() == "live" and gate_or.group() == ("time_machine", "order_flow", "structure") and gate_or.min_pass() == 1 and gate_or.active()


def test_outvoted_refusals_add_points_not_a_block():
    b, hit, pts, why = gate_or.evaluate({"order_flow": "ORDER_FLOW:x"})
    assert (b, hit, why) == (False, ["order_flow"], "") and pts == 0.5
    b, hit, pts, why = gate_or.evaluate({"structure": "STRUCTURE_BEARISH", "time_machine": "TIME_MACHINE: no"})
    assert not b and hit == ["time_machine", "structure"] and pts == 1.0


def test_all_three_block_and_the_reason_starts_with_the_first_gate_text():
    b, hit, pts, why = gate_or.evaluate({"structure": "STRUCTURE_BEARISH: b", "order_flow": "ORDER_FLOW: a", "time_machine": "TIME_MACHINE: c"})
    assert b and pts == 0.0 and hit == ["time_machine", "order_flow", "structure"]
    assert why.startswith("TIME_MACHINE: c") and "OR_GATE_GROUP" in why and "3 of 3" in why and "STRUCTURE_BEARISH" in why


def test_nothing_refused_is_a_plain_pass():
    assert gate_or.evaluate({}) == (False, [], 0.0, "")


def test_min_pass_two_blocks_on_two_refusals():
    old = setcfg(ENTRY_GATE_OR_MIN_PASS=2)
    try:
        assert gate_or.evaluate({"order_flow": "a"})[0] is False
        assert gate_or.evaluate({"order_flow": "a", "structure": "b"})[0] is True
    finally:
        restore(old)


def test_off_or_single_gate_group_is_the_old_behaviour():
    for kw in ({"ENTRY_GATE_OR_MODE": "off"}, {"ENTRY_GATE_OR_GROUP": "structure"}):
        old = setcfg(**kw)
        try:
            assert not gate_or.active() and not gate_or.defers("structure") and not gate_or.defers("time_machine")
        finally:
            restore(old)


def test_bad_values_never_raise():
    old = setcfg(ENTRY_GATE_OR_PEN_POINTS="x", ENTRY_GATE_OR_GROUP=None, ENTRY_GATE_OR_MODE="weird")
    try:
        assert gate_or.mode() == "live" and gate_or.points(2) >= 0.0
        assert gate_or.evaluate({"order_flow": "a"})[0] in (True, False)
    finally:
        restore(old)


def test_entry_py_wiring_is_present_and_in_order():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "orders", "entry.py")).read()
    for needle in ('gate_or.defers("time_machine")', 'gate_or.defers("order_flow")', 'gate_or.defers("structure")', "gate_or.evaluate(_or_ref)", '_penalties["or_gate"]'):
        assert needle in src, needle
    assert src.index('gate_or.defers("time_machine")') < src.index('gate_or.defers("order_flow")') < src.index('gate_or.defers("structure")') < src.index("gate_or.evaluate(_or_ref)")
    assert src.index("gate_or.evaluate(_or_ref)") < src.index("_late_pen = {k: v for k, v in _penalties.items() if k not in _pen_early}")


if __name__ == "__main__":
    n = 0
    for k, v in list(globals().items()):
        if k.startswith("test_") and callable(v):
            v(); n += 1
    print(f"{n} passed")
