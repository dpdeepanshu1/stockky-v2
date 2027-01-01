"""Round 746: POSITION_STOCKS_AUTO_ENTRIES (config.AUTO_ENTRIES_ENABLED): code default and catalog row. Cycle behaviour is in test_main.py; the compose default is in tests/test_round746_compose_auto_entries.py."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


def test_code_default_is_on():
    assert config.AUTO_ENTRIES_ENABLED is True


def test_catalog_row_is_live_and_targets_the_config_name():
    from control import catalog
    rows = [f for f in catalog.CATALOG if f.key == "POSITION_STOCKS_AUTO_ENTRIES"]
    assert len(rows) == 1 and rows[0].live
    assert ("config", "AUTO_ENTRIES_ENABLED") in tuple(rows[0].targets)
