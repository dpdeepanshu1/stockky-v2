"""Round 746: docker-compose ships position-stocks automatic entries OFF (POSITION_STOCKS_AUTO_ENTRIES, default false)."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_compose_ships_position_stocks_auto_entries_off():
    txt = open(os.path.join(ROOT, "docker-compose.yml")).read()
    i = txt.index("  position-stocks-service:")
    assert "POSITION_STOCKS_AUTO_ENTRIES=${POSITION_STOCKS_AUTO_ENTRIES:-false}" in txt[i:i + 6000]
