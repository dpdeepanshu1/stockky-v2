"""Round 709 (E731): the OR group over order_flow / structure / time_machine. Plain runner: python3 tests/test_round709_gate_or.py (service folder)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from entry_engine import gate_or


def setcfg(**kw):
    old = {k: getattr(config, k, None) for k in kw}
    for k, v in kw.items():
        setattr(config, k, v)
    return old


def restore(old):
    for k, v in old.items():
        setattr(config, k, v)


def test_default_is_live_three_gates_one_pass_needed():
    assert gate_or.mode() == "live"
    assert gate_or.group() == ("order_flow", "structure", "time_machine")
    assert gate_or.min_pass() == 1 and gate_or.active()


def test_one_or_two_refusals_do_not_block_and_shrink_size():
    b, hit, pen, why = gate_or.evaluate({"order_flow": "a"})
    assert (b, hit, why) == (False, ["order_flow"], "") and abs(pen - 0.8) < 1e-9
    b, hit, pen, why = gate_or.evaluate({"order_flow": "a", "time_machine": "c"})
    assert not b and hit == ["order_flow", "time_machine"] and abs(pen - 0.64) < 1e-9


def test_all_three_refusals_block_with_every_reason():
    b, hit, pen, why = gate_or.evaluate({"time_machine": "c", "structure": "b", "order_flow": "a"})
    assert b and hit == ["order_flow", "structure", "time_machine"] and pen is None
    assert "3 of 3" in why and "a" in why and "b" in why and "c" in why


def test_no_refusal_is_a_plain_pass():
    assert gate_or.evaluate({}) == (False, [], None, "")
    assert gate_or.evaluate({"order_flow": ""}) == (False, [], None, "")


def test_min_pass_two_means_two_refusals_block():
    old = setcfg(ENTRY_GATE_OR_MIN_PASS=2)
    try:
        assert gate_or.evaluate({"order_flow": "a"})[0] is False
        assert gate_or.evaluate({"order_flow": "a", "structure": "b"})[0] is True
    finally:
        restore(old)


def test_min_pass_is_clamped_to_the_group_size():
    old = setcfg(ENTRY_GATE_OR_MIN_PASS=9)
    try:
        assert gate_or.min_pass() == 3
    finally:
        restore(old)


def test_off_and_single_gate_group_change_nothing():
    old = setcfg(ENTRY_GATE_OR_MODE="off")
    try:
        assert not gate_or.active() and not gate_or.defers("order_flow")
    finally:
        restore(old)
    old = setcfg(ENTRY_GATE_OR_GROUP="structure")
    try:
        assert not gate_or.active() and not gate_or.defers("structure")
    finally:
        restore(old)


def test_a_two_gate_group_leaves_the_third_gate_as_before():
    old = setcfg(ENTRY_GATE_OR_GROUP="order_flow,time_machine")
    try:
        assert gate_or.defers("order_flow") and gate_or.defers("time_machine") and not gate_or.defers("structure")
        assert gate_or.evaluate({"order_flow": "a", "time_machine": "c"})[0] is True
        assert gate_or.evaluate({"order_flow": "a"})[0] is False
    finally:
        restore(old)


def test_bad_values_never_raise():
    old = setcfg(ENTRY_GATE_OR_PEN_PER_REFUSAL="x", ENTRY_GATE_OR_GROUP=None, ENTRY_GATE_OR_MODE="weird")
    try:
        assert gate_or.mode() == "live"
        assert gate_or.penalty(1) == 1.0 or 0.3 <= gate_or.penalty(1) <= 1.0
        assert gate_or.evaluate({"order_flow": "a"})[0] in (True, False)
    finally:
        restore(old)


def test_entry_py_wiring_is_present():
    src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "entry_engine", "entry.py")).read()
    for needle in ('gate_or.defers("order_flow")', 'gate_or.defers("structure")', 'gate_or.defers("time_machine")', "gate_or.evaluate(_or_ref)", '_soft_pen["or_gate"]', "not _sg_deferred"):
        assert needle in src, needle
    # the OR decision must come after the time machine gate and before the reward:risk floor
    assert src.index("gate_or.evaluate(_or_ref)") > src.index("tm_gate.evaluate, cand.symbol") and src.index("gate_or.evaluate(_or_ref)") < src.index("# ── Gate 5: reward:risk floor")


if __name__ == "__main__":
    n = 0
    for k, v in list(globals().items()):
        if k.startswith("test_") and callable(v):
            v(); n += 1
    print(f"{n} passed")
