"""round 712 (E734): the round 709 OR group end to end through entry.evaluate_mode (same harness as group 351): a structure refusal alone no longer stops a long."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import config
import models
from entry_engine import entry, structure_gate
from tests.test_entry_evaluate_mode import approve_all, db, make_candidate, pin, quotes, run, tick  # noqa: F401  (fixtures)


def _sum(**kw):
    s = {"ms_quality": "ok", "ms_ver": "1.0.0", "ms_asof": datetime.now(timezone.utc).isoformat(), "ms_trend": "bullish",
         "ms_price": 100.0, "ms_atr": 2.0, "ms_chase_atr": 0.2, "ms_stretch_atr": 1.0, "ms_room_atr": 3.0, "ms_stop": 96.0,
         "ms_target": 108.0, "ms_rr_flags": []}
    s.update(kw)
    return s


def _cand(db, summary, symbol="GOODCO"):
    c = make_candidate(db, symbol=symbol, conviction=80.0)
    c.raw_payload = json.dumps({"structure_summary": summary})
    db.commit()
    return c


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    # round 709: these tests judge the structure gate alone, so the OR group (order_flow / structure / time_machine) is off here; test_round709_gate_or.py covers the group
    for k, v in (("ENTRY_GATE_OR_MODE", "live"), ("ENTRY_GATE_OR_GROUP", "order_flow,structure,time_machine"), ("ENTRY_GATE_OR_MIN_PASS", 1), ("STRUCTURE_GATE_MODE", "enforce"), ("STRUCTURE_GATE_DEMO_MODE", "enforce"), ("STRUCTURE_REQUIRE_DATA", False),
                 ("STRUCTURE_STOP_MODE", "off"), ("STRUCTURE_MAX_CHASE_ATR", 1.5), ("STRUCTURE_MAX_STRETCH_ATR", 3.0),
                 ("STRUCTURE_MIN_ROOM_ATR", 0.5), ("STRUCTURE_MIN_RR", 1.2), ("STRUCTURE_BEARISH_BLOCK", True),
                 ("STRUCTURE_REJECT_STOP_WIDE", True), ("STRUCTURE_MAX_AGE_DAYS", 7.0), ("STRUCTURE_MAX_PRICE_DEV_PCT", 15.0),
                 ("STRUCTURE_BEARISH_BOS_BARS", 5), ("STRUCTURE_STOP_MAX_RISK_MULT", 1.6), ("STRUCTURE_STOP_MIN_RISK_MULT", 0.5)):
        monkeypatch.setattr(config, k, v, raising=False)
    structure_gate.reset()


def _dec(db, symbol="GOODCO"):
    return db.query(models.TradeDecision).filter_by(symbol=symbol).one()


def _go(db, monkeypatch):
    _cand(db, _sum(ms_trend="bearish"))
    quotes(monkeypatch, {"GOODCO": tick(100.0, symbol="GOODCO")})
    approve_all(monkeypatch)
    return run(entry.evaluate_mode(db, "DEMO", gate_armed=True))


def test_structure_alone_refusing_no_longer_blocks_the_entry(db, monkeypatch):
    tally = _go(db, monkeypatch)
    assert tally["entered"] == 1 and tally["waited"] == 0


def test_or_off_restores_the_structure_wait(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE_OR_MODE", "off")
    tally = _go(db, monkeypatch)
    assert tally["entered"] == 0 and tally["waited"] == 1
    assert _dec(db).gate_tag == "structure"


def test_single_gate_group_is_the_old_behaviour(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE_OR_GROUP", "structure")
    tally = _go(db, monkeypatch)
    assert tally["entered"] == 0 and tally["waited"] == 1


def _refuse_flow_and_tm(monkeypatch, flow=True, tm=True):
    async def _flow(decision, symbol, side):
        return "ORDER_FLOW: tape against (test)" if flow else None
    monkeypatch.setattr(entry.flow_gate, "check", _flow)
    monkeypatch.setattr(entry.tm_gate, "mode", lambda: "live")
    monkeypatch.setattr(entry.tm_gate, "evaluate", lambda *a, **k: ("TIME_MACHINE: against (test)" if tm else None, {"verdict": "against" if tm else "ok"}))


def test_all_three_refusing_blocks_with_the_first_gate_tag(db, monkeypatch):
    _refuse_flow_and_tm(monkeypatch)
    tally = _go(db, monkeypatch)
    assert tally["entered"] == 0 and tally["waited"] == 1
    d = _dec(db)
    assert d.action == "WAIT" and d.gate_tag == "order_flow"
    assert "OR gate group: 3 of 3" in (d.reasoning or "")


def test_two_of_three_refusing_still_enters_by_default(db, monkeypatch):
    _refuse_flow_and_tm(monkeypatch, flow=True, tm=False)
    tally = _go(db, monkeypatch)
    assert tally["entered"] == 1


def test_min_pass_two_blocks_when_two_refuse(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE_OR_MIN_PASS", 2)
    _refuse_flow_and_tm(monkeypatch, flow=True, tm=False)
    tally = _go(db, monkeypatch)
    assert tally["entered"] == 0 and tally["waited"] == 1
