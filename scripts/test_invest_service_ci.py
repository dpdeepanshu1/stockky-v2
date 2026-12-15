"""Invest Guide: the service has a requirements.txt, its Dockerfile installs from it, and CI runs its tests."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SVC = ROOT / "services" / "invest-service"


def test_requirements_pin_what_the_service_imports():
    txt = (SVC / "requirements.txt").read_text(encoding="utf-8")
    for pkg in ("fastapi", "uvicorn", "pyjwt"):
        assert re.search(rf"^{pkg}==\d+\.\d+\.\d+", txt, re.M), pkg


def test_dockerfile_installs_from_requirements_and_copies_every_module():
    df = (SVC / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY requirements.txt" in df and "pip install --no-cache-dir -r requirements.txt" in df
    copied = re.search(r"^COPY (main\.py.*) \./", df, re.M).group(1).split()
    for module in SVC.glob("*.py"):
        if module.name != "make_universe.py":  # one-off script, not part of the running service
            assert module.name in copied, module.name


def test_workflow_runs_the_invest_service_tests():
    wf = (ROOT / ".github/workflows/service-tests.yml").read_text(encoding="utf-8")
    assert re.search(r"service: invest-service, python-version: \"3\.11\", tests: \"tests\"", wf)


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok 3")
