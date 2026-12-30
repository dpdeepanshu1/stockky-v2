"""Round 743: _recently_candidated_symbols reads the newest decision per symbol (no text column), not every decision row.
The result must equal the old algorithm (reference copy below) on mixed data; the IN list is chunked; the first read carries no reasoning column."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import config
import models
from candidate_engine import candidates as cd
from tz_utils import as_aware

_engine = create_engine("sqlite://", connect_args={"check_same_thread": False})


@pytest.fixture()
def db():
    models.Base.metadata.drop_all(_engine)
    models.Base.metadata.create_all(_engine)
    s = sessionmaker(bind=_engine)()
    yield s
    s.close()


def _reference(db, mode, hours=None):
    """The pre-743 algorithm, verbatim in behaviour."""
    cooldown = hours if hours is not None else config.CANDIDATE_DEDUPE_COOLDOWN_HOURS
    cutoff = datetime.now(timezone.utc) - timedelta(hours=cooldown)
    excluded = {r[0] for r in db.query(models.TradeCandidate.symbol).filter(models.TradeCandidate.mode == mode, models.TradeCandidate.received_at >= cutoff).all()}
    if not excluded:
        return excluded
    g6 = datetime.now(timezone.utc) - timedelta(minutes=config.ENTRY_GATE6_REQUEUE_MINUTES)
    rows = (db.query(models.TradeDecision.symbol, models.TradeDecision.action, models.TradeDecision.reasoning, models.TradeDecision.created_at)
            .join(models.TradeCandidate, models.TradeDecision.candidate_id == models.TradeCandidate.id)
            .filter(models.TradeCandidate.mode == mode, models.TradeDecision.decision_type == "ENTRY", models.TradeDecision.candidate_id.isnot(None),
                    models.TradeDecision.symbol.in_(excluded), models.TradeCandidate.received_at >= cutoff)
            .order_by(models.TradeDecision.symbol, models.TradeDecision.created_at.desc()).all())
    latest = {}
    for sym, action, reasoning, created in rows:
        if sym not in latest:
            latest[sym] = (action, reasoning, created)
    for sym, (action, reasoning, created) in latest.items():
        if action == "WAIT" and reasoning and "composite quality score" in reasoning and as_aware(created) is not None and as_aware(created) < g6:
            excluded.discard(sym)
    return excluded


def _seed(db, n, seed=1):
    rnd = random.Random(seed)
    now = datetime.now(timezone.utc)
    for i in range(n):
        sym = f"S{i:04d}"
        mode = "REAL" if rnd.random() > 0.1 else "DEMO"
        recv = rnd.randint(1, 400)
        cand = models.TradeCandidate(mode=mode, symbol=sym, received_at=now - timedelta(minutes=recv))
        db.add(cand)
        db.flush()
        for _ in range(rnd.randint(0, 4)):
            kind = rnd.choice(["g6", "risk", "enter", "exit", "nullcand"])
            db.add(models.TradeDecision(
                mode=mode, symbol=sym, candidate_id=None if kind == "nullcand" else cand.id,
                decision_type="EXIT" if kind == "exit" else "ENTRY", action="ENTER" if kind == "enter" else "WAIT",
                reasoning={"g6": "rejected by composite quality score ranking", "risk": "risk check failed"}.get(kind, "x"),
                created_at=now - timedelta(minutes=rnd.randint(0, recv))))   # round 744: a decision is always created after its candidate was received
    db.commit()


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_same_result_as_the_old_algorithm(db, seed, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 60)
    _seed(db, 120, seed)
    for hrs in (None, 2.0):
        assert cd._recently_candidated_symbols(db, "REAL", hours=hrs) == _reference(db, "REAL", hrs)


def test_more_than_one_chunk_of_symbols(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 30)
    _seed(db, 950, 7)
    assert cd._recently_candidated_symbols(db, "REAL") == _reference(db, "REAL")


def test_no_reasoning_column_in_the_per_symbol_read(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 30)
    _seed(db, 30, 4)
    seen = []
    ev = lambda conn, cur, stmt, *a: seen.append(stmt)
    event.listen(_engine, "before_cursor_execute", ev)
    try:
        cd._recently_candidated_symbols(db, "REAL")
    finally:
        event.remove(_engine, "before_cursor_execute", ev)
    dec = [x for x in seen if "FROM trade_decisions" in x]
    assert dec and all("trade_decisions.reasoning AS" not in x.split("FROM")[0] for x in dec)
    assert any("max(trade_decisions.created_at)" in x.lower() or "max(" in x.lower() for x in dec)


def test_latest_non_gate6_keeps_symbol_even_if_older_row_was_gate6(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 15)
    now = datetime.now(timezone.utc)
    c = models.TradeCandidate(mode="REAL", symbol="MIX", received_at=now - timedelta(hours=1))
    db.add(c); db.commit()
    db.add(models.TradeDecision(mode="REAL", symbol="MIX", candidate_id=c.id, decision_type="ENTRY", action="WAIT", reasoning="composite quality score", created_at=now - timedelta(minutes=50)))
    db.add(models.TradeDecision(mode="REAL", symbol="MIX", candidate_id=c.id, decision_type="ENTRY", action="WAIT", reasoning="risk check failed", created_at=now - timedelta(minutes=30)))
    db.commit()
    assert cd._recently_candidated_symbols(db, "REAL") == {"MIX"}
