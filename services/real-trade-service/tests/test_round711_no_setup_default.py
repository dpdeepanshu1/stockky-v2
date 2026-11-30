"""round 711 (E733): the matched-setup-only rule ends at 09:45 by default (was 15:30); the opening guard is unchanged."""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
from entry_engine import setup_live

NO_SETUP = {"id": None, "skip": "NO_SETUP"}


def _at(h, m):
    return datetime(2026, 12, 1, h, m)


def test_default_end_is_0945():
    assert config.OPENING_NO_SETUP_UNTIL_IST == "09:45"
    assert config.OPENING_NO_SETUP_SINCE_IST == "09:20"


def _r(h, m):
    return setup_live.window_no_setup_refusal(NO_SETUP, now=_at(h, m), exempt=False, until=config.OPENING_NO_SETUP_UNTIL_IST, since=config.OPENING_NO_SETUP_SINCE_IST)


def test_opening_still_waits_and_later_does_not():
    assert _r(9, 16) and "WINDOW_WAIT" in _r(9, 16)
    assert _r(9, 30) and "WINDOW_NO_SETUP" in _r(9, 30)
    assert _r(9, 44) is not None
    assert _r(9, 50) is None and _r(11, 0) is None and _r(13, 30) is None


def test_matched_setup_unaffected():
    assert setup_live.window_no_setup_refusal({"id": "S1_CATALYST_UP"}, now=_at(9, 30), exempt=False, until="09:45", since="09:20") is None
