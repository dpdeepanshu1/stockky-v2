"""round 733: every binding risk check (entry cap, position cap, cash) gets its names priced; the cap rows stay out of the all-blocked totals."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_rule_summary as g  # noqa: E402


def _fake_run():
    t = tempfile.mkdtemp()
    r = Path(t) / "repo"
    (r / "scripts").mkdir(parents=True)
    (r / "services" / "real-trade-service").mkdir(parents=True)
    sh = (HERE / "gates_daily.sh").read_text()
    (r / "scripts" / "gates_daily.sh").write_text(sh)
    for n in ("blocked_sources.py", "risk_rejections.py", "gate_outcome_dhan.py", "blocked_outcome.py", "gate_rule_summary.py", "save_or_lines.sh"):
        (r / "scripts" / n).write_text("")
    bd = Path(t) / "bin"
    bd.mkdir()
    fd = bd / "docker"
    fd.write_text("""#!/usr/bin/env bash
# fake docker: log the --names-for check, answer with one name for 2 of the 3 checks and none for the third
echo "$*" >> "$FAKE_LOG"
args="$*"
if [[ "$args" == *"--names-for max_concurrent_positions"* ]]; then
  echo 'BLOCKED NAMES  day X  turned down by max_concurrent_positions  (1 symbols)'; echo '--syms "AAA:10:12"'
elif [[ "$args" == *"--names-for max_entries_per_day"* ]]; then
  echo 'no names turned down by max_entries_per_day on X'
elif [[ "$args" == *"--names-for cash_available_cap"* ]]; then
  echo 'BLOCKED NAMES  day X  turned down by cash_available_cap  (1 symbols)'; echo '--syms "BBB:09:56"'
elif [[ "$args" == *"--syms"* ]]; then
  echo "PRICED $args" | grep -o 'PRICED.*--syms [^ ]*'
else
  echo "(fake) $args"
fi
exit 0
""")
    fd.chmod(0o755)
    log = Path(t) / "log.txt"
    env = dict(os.environ, PATH=str(bd) + os.pathsep + os.environ["PATH"], FAKE_LOG=str(log), GATES="no_such_gate", GATES_DAILY_INNER="1", CHUNK="15")
    p = subprocess.run(["bash", str(r / "scripts" / "gates_daily.sh"), "2026-12-10"], capture_output=True, text=True, env=env, cwd=str(r))
    return p, log.read_text()


def test_each_binding_check_gets_its_own_gate_block_and_pricing_call():
    p, log = _fake_run()
    o = p.stdout
    assert "################ gate cap_max_entries  day 2026-12-10" in o and "################ gate cap_max_concurrent_positions  day 2026-12-10" in o and "################ gate cap_cash_available_cap  day 2026-12-10" in o
    assert "(no names turned down by max_entries_per_day: nothing to price)" in o         # the cap that did not bind prices nothing and does not stop the next two
    assert "--syms AAA:10:12" in o and "--syms BBB:09:56" in o
    assert log.count("--names-for") == 5 and "--top 40" in log
    assert "gate cap_loss_streak_pause  day 2026-12-10" in o and "gate cap_capital_share_cap  day 2026-12-10" in o
    assert "--names-for loss_streak_pause" in log and "--names-for capital_share_cap" in log


def test_cap_checks_can_be_narrowed_with_the_env_var():
    sh = (HERE / "gates_daily.sh").read_text()
    assert 'CAP_CHECKS="${CAP_CHECKS:-' in sh


def test_the_three_cap_gates_are_separate_rows_and_out_of_the_totals():
    def blk(gate, sym, close):
        return (f"################ gate {gate}  day 2026-12-10 ################\nBLOCKED NAMES  day 2026-12-10  turned down by x  (1 symbols)\n\nsymbol       waits 1st block  source_tab              label\n"
                f"{sym:<12}{3:>5} {'10:12':>9}  {'risk_engine':<22}  x\n\nsymbols by source_tab: risk_engine 1\n\nDhan outcome (run in market-data container, <= 25 names per call):\n--syms \"{sym}:10:12\"\n\n"
                f"symbol       1st block     price   best %  worst %  close %  label\n{sym:<12} 10:12    100.00     2.50    -0.20     {close:.2f}  RAN\n")
    text = blk("cap_max_entries", "AAA", 1.0) + blk("cap_max_concurrent_positions", "BBB", 2.0) + blk("cap_cash_available_cap", "CCC", 0.5)
    rows = g.parse(text)
    assert sorted({r["gate"] for r in rows}) == ["cap_cash_available_cap", "cap_max_concurrent_positions", "cap_max_entries"]
    f = HERE / "_r733_tmp.txt"
    f.write_text(text)
    import contextlib
    import io
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            g.main([str(f), "--no-slices"])
    finally:
        f.unlink()
    o = buf.getvalue()
    for name in ("cap_max_entries", "cap_max_concurrent_positions", "cap_cash_available_cap"):
        assert f"== gate {name} ==" in o
    assert "== all blocked names (one row per name and day) ==\n  sessions 0" in o or "rows 0" in o


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
