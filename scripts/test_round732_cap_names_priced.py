"""round 732: the names the entry cap (max_entries_per_day) turned down are priced like a gate's blocked names and judged by the same P2 rule."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_rule_summary as g  # noqa: E402
import risk_rejections as r  # noqa: E402

D = datetime(2026, 12, 8, 5, 0)          # 10:30 IST


def _t(mins):
    return D + timedelta(minutes=mins)


ROWS = [
    ("AAA", "max_entries_per_day", "rejected", "", _t(0)),
    ("AAA", "max_entries_per_day", "rejected", "", _t(30)),
    ("BBB", "max_entries_per_day", "rejected", "", _t(-5)),
    ("BBB", "cash_available_cap", "rejected", "", _t(-9)),
    ("CCC", "max_entries_per_day", "rejected", "", _t(10)),
    ("CCC", "cash_available_cap", "approved", "", _t(-60)),      # CCC was let through earlier that day: entered, not kept out by the cap
    ("DDD", "cash_available_cap", "rejected", "", _t(3)),         # a different check
    ("bad sym", "max_entries_per_day", "rejected", "", _t(1)),
]


def test_cap_names_first_rejection_time_count_and_exclusions():
    assert r.cap_names(ROWS) == [("BBB", "10:25", 1), ("AAA", "10:30", 2)]
    assert r.cap_names(ROWS, top=1) == [("BBB", "10:25", 1)]
    assert r.cap_names(ROWS, "cash_available_cap") == [("BBB", "10:21", 1), ("DDD", "10:33", 1)]


def test_cap_block_has_the_shape_the_rule_check_and_the_price_script_read():
    lines = r.cap_block("2026-12-08", r.cap_names(ROWS))
    txt = "\n".join(lines)
    assert txt.splitlines()[0].startswith("BLOCKED NAMES  day 2026-12-08") and '--syms "BBB:10:25 AAA:10:30"' in txt
    assert [l for l in lines if l.startswith("--syms ")] == ['--syms "BBB:10:25 AAA:10:30"']
    assert r.cap_block("2026-12-08", []) == ["no names turned down by max_entries_per_day on 2026-12-08"]


def _day_file(day, gate, rows):
    out = [f"################ gate {gate}  day {day} ################"] + r.cap_block(day, r.cap_names(rows))[:-0 or None]
    out += ["", "---- Dhan outcome, part 1 of 1 ----", "DHAN 1-MIN OUTCOMES day %s (percent of price at first block; RAN = best >= +2.0%% and close above)" % day, "",
            "symbol       1st block     price   best %  worst %  close %  label", "BBB              10:25    100.00     3.10    -0.20     2.40  RAN", "AAA              10:30     50.00     0.50    -0.90    -0.30  NO_MOVE"]
    return "\n".join(out)


def test_rule_check_reads_the_cap_block_as_its_own_gate_and_keeps_it_out_of_the_totals():
    text = _day_file("2026-12-08", "cap_max_entries", ROWS) + "\n################ gate liquidity  day 2026-12-08 ################\nBLOCKED NAMES  day 2026-12-08  gate liquidity  (1 symbols)\n\nsymbol       waits 1st block  source_tab              label\nZZZ              2     10:40  watchlist               BUY NOW\n\nsymbols by source_tab: watchlist 1\n\nDhan outcome (run in market-data container, <= 25 names per call):\n--syms \"ZZZ:10:40\"\n\nsymbol       1st block     price   best %  worst %  close %  label\nZZZ              10:40     10.00     0.10    -0.10     0.00  NO_MOVE\n"
    rows = g.parse(text)
    cap = [x for x in rows if x["gate"] == "cap_max_entries"]
    assert [(x["symbol"], x["label"], x["waits"]) for x in cap] == [("BBB", "RAN", 1), ("AAA", "NO_MOVE", 2)]
    import io
    import contextlib
    f = Path(HERE / "_r732_tmp.txt")
    f.write_text(text)
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            g.main([str(f), "--no-slices"])
    finally:
        f.unlink()
    o = buf.getvalue()
    assert "== gate cap_max_entries ==" in o and "== gate liquidity ==" in o
    assert "== all blocked names (one row per name and day) ==\n  sessions 1   rows 1   priced 1" in o     # only liquidity's ZZZ, not the cap names


def test_gates_daily_prices_the_cap_names_inside_the_saved_read():
    sh = (HERE / "gates_daily.sh").read_text()
    assert 'gate $gname  day $DAY' in sh and '--names-for "$chk"' in sh and 'CAP_TOP="${CAP_TOP:-40}"' in sh
    assert "max_entries_per_day:cap_max_entries" in sh and "max_concurrent_positions:cap_max_concurrent_positions" in sh and "cash_available_cap:cap_cash_available_cap" in sh
    assert sh.index("risk_rejections.py 2>&1") < sh.index("gate $gname") and sh.index("gate $gname") > sh.index("GATES_DAILY_INNER")


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
