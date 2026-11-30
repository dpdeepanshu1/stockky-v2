"""round 713 (E735): the round 709 OR group end to end through orders.entry.attempt_entry (same fake broker / DB as tests/test_entry.py)."""
from __future__ import annotations

import pytest

import config
from orders import entry
from tests.test_entry import cand, env  # noqa: F401  (env is a fixture)

REASONS = {"time_machine": "TIME_MACHINE: against (test)", "order_flow": "FLOW: tape against (test)", "structure": "STRUCTURE: bearish (test)"}


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    for k, v in (("ENTRY_GATE_OR_MODE", "live"), ("ENTRY_GATE_OR_GROUP", "time_machine,order_flow,structure"), ("ENTRY_GATE_OR_MIN_PASS", 1), ("ENTRY_GATE_OR_PEN_POINTS", 0.5)):
        monkeypatch.setattr(config, k, v, raising=False)


def _refuse(monkeypatch, which):
    monkeypatch.setattr(entry.tm_gate, "entry_check", lambda sym, side, sp, tp, ltp, snap: (REASONS["time_machine"] if "time_machine" in which else None, snap))
    monkeypatch.setattr(entry.flow_gate, "entry_check", lambda sym, side, snap: (REASONS["order_flow"] if "order_flow" in which else None, snap))
    monkeypatch.setattr(entry.structure_gate, "check", lambda sym, ltp, capture=None, penalties=None: (REASONS["structure"] if "structure" in which else None, None))


def test_baseline_nothing_refusing_enters(env, monkeypatch):
    _refuse(monkeypatch, ())
    assert entry.attempt_entry(env[0], cand("ABC")) is not None


@pytest.mark.parametrize("gate", ["time_machine", "order_flow", "structure"])
def test_one_refusal_no_longer_ends_the_entry(env, monkeypatch, gate):
    _refuse(monkeypatch, (gate,))
    entry.reset_last_skip()
    assert entry.attempt_entry(env[0], cand("ABC")) is not None


def test_two_refusals_still_enter_by_default(env, monkeypatch):
    _refuse(monkeypatch, ("time_machine", "structure"))
    assert entry.attempt_entry(env[0], cand("ABC")) is not None


def test_all_three_refusing_skips_and_the_reason_starts_with_the_first_gate(env, monkeypatch):
    _refuse(monkeypatch, ("time_machine", "order_flow", "structure"))
    entry.reset_last_skip()
    assert entry.attempt_entry(env[0], cand("ABC")) is None
    r = entry.last_skip_reason() or ""
    assert r.startswith(REASONS["time_machine"]) and "OR_GATE_GROUP: 3 of 3" in r


def test_min_pass_two_skips_on_two_refusals(env, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE_OR_MIN_PASS", 2)
    _refuse(monkeypatch, ("time_machine", "structure"))
    entry.reset_last_skip()
    assert entry.attempt_entry(env[0], cand("ABC")) is None


def test_off_restores_the_first_refusal_ending_the_entry(env, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE_OR_MODE", "off")
    _refuse(monkeypatch, ("order_flow",))
    entry.reset_last_skip()
    assert entry.attempt_entry(env[0], cand("ABC")) is None
    assert (entry.last_skip_reason() or "").startswith(REASONS["order_flow"])
