import os, sys, tempfile
import pytest

os.environ.setdefault("INVEST_DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


@pytest.fixture(autouse=True)
def no_saved_sector_table():
    """A sector table or peer row saved by one test must not change another's scores."""
    import main
    main.save("sector_stats", None)
    main.save("peers", {})
    yield
