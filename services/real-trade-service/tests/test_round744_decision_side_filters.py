"""Round 744: the newest-decision lookup carries mode and created_at on the DECISION table, so the (mode, decision_type, created_at) index can be used.
Same result as the round 743 version on realistic data (a decision is created after its candidate)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import config
import models
from candidate_engine import candidates as cd

_engine = create_engine("sqlite://", connect_args={"check_same_thread": False})


@pytest.fixture()
def db():
    models.Base.metadata.drop_all(_engine)
    models.Base.metadata.create_all(_engine)
    s = sessionmaker(bind=_engine)()
    yield s
    s.close()


def _statements(db, fn):
    seen = []
    ev = lambda conn, cur, stmt, *a: seen.append(stmt)
    event.listen(_engine, "before_cursor_execute", ev)
    try:
        fn()
    finally:
        event.remove(_engine, "before_cursor_execute", ev)
    return [x for x in seen if "FROM trade_decisions" in x]


def test_every_decision_read_filters_mode_and_created_at(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 15)
    now = datetime.now(timezone.utc)
    c = models.TradeCandidate(mode="REAL", symbol="AAA", received_at=now - timedelta(hours=2))
    db.add(c); db.commit()
    db.add(models.TradeDecision(mode="REAL", symbol="AAA", candidate_id=c.id, decision_type="ENTRY", action="WAIT", reasoning="composite quality score", created_at=now - timedelta(minutes=60)))
    db.commit()
    stmts = _statements(db, lambda: cd._recently_candidated_symbols(db, "REAL"))
    assert len(stmts) >= 2
    for x in stmts:
        where = x.split("WHERE", 1)[1].lower()
        assert "trade_decisions.mode" in where and "trade_decisions.created_at >=" in where


def test_decision_of_other_mode_or_older_than_window_does_not_count(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 15)
    now = datetime.now(timezone.utc)
    c = models.TradeCandidate(mode="REAL", symbol="BBB", received_at=now - timedelta(hours=1))
    db.add(c); db.commit()
    # the only Gate 6 row is a DEMO row of the same symbol: it must not release the REAL cooldown
    db.add(models.TradeDecision(mode="DEMO", symbol="BBB", candidate_id=c.id, decision_type="ENTRY", action="WAIT", reasoning="composite quality score", created_at=now - timedelta(minutes=40)))
    db.add(models.TradeDecision(mode="REAL", symbol="BBB", candidate_id=c.id, decision_type="ENTRY", action="WAIT", reasoning="risk check failed", created_at=now - timedelta(minutes=30)))
    db.commit()
    assert cd._recently_candidated_symbols(db, "REAL") == {"BBB"}


def test_gate6_row_still_releases_the_symbol(db, monkeypatch):
    monkeypatch.setattr(config, "ENTRY_GATE6_REQUEUE_MINUTES", 15)
    now = datetime.now(timezone.utc)
    c = models.TradeCandidate(mode="REAL", symbol="CCC", received_at=now - timedelta(hours=1))
    db.add(c); db.commit()
    db.add(models.TradeDecision(mode="REAL", symbol="CCC", candidate_id=c.id, decision_type="ENTRY", action="WAIT", reasoning="rejected by composite quality score ranking", created_at=now - timedelta(minutes=40)))
    db.commit()
    assert cd._recently_candidated_symbols(db, "REAL") == set()
