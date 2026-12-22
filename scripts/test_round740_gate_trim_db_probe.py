"""round 740: (1) gate_rule_summary outlier check (f) and one-share-affordable check (g), (2) db_probe.py / db_probe.sh. No docker, no network, no database."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import db_probe as p  # noqa: E402
import gate_rule_summary as g  # noqa: E402


def _args(**kw):
    class A:
        charges, stop, min_days, min_names, min_ran_pct, cash = 0.25, 1.5, 3, 60, 15.0, 0
    for k, v in kw.items():
        setattr(A, k, v)
    return A


def _rows(closes, prices=None, ran_every=5):
    out = []
    for i, c in enumerate(closes):
        ran = i % ran_every == 0
        out.append(dict(day=f"2026-12-{15 + i % 4:02d}", gate="cap_cash_available_cap", symbol=f"S{i}", block="10:00", price=(prices[i] if prices else 100.0),
                        best=2.5 if ran else 0.5, worst=-0.3, close=c, label="RAN" if ran else "NO_MOVE", event=False, waits=1))
    return out


def test_parse_keeps_the_price_column():
    txt = ("################ gate liquidity  day 2026-12-22 ################\nBLOCKED NAMES  day 2026-12-22  gate liquidity  (1 symbols)\n\n"
           "symbol       waits 1st block  source_tab              label\nAARVI           10     10:13  watchlist               BUY NOW\n\n"
           "symbols by source_tab: watchlist 1\n\n---- Dhan outcome, part 1 of 1 ----\n"
           "symbol       1st block     price   best %  worst %  close %  label\nAARVI            10:13    120.00     2.07    -2.49    -1.25  SPIKE\n")
    r = g.parse(txt)
    assert len(r) == 1 and r[0]["price"] == 120.0


def test_one_big_name_cannot_make_a_candidate():
    closes = [0.20] * 99 + [10.75]           # one name carries the mean: 0.3055 with it, 0.20 without it
    s = g.stats(_rows(closes), 0.25, 1.5)
    s["days"] = 8
    assert s["mean_close"] > 0.25 and abs(s["mean_ex_best"] - 0.20) < 1e-9
    v, fails = g.verdict(s, _args())
    assert v == "KEEP" and any(f.startswith("(f)") and "one name carries it" in f for f in fails)


def test_a_broad_gain_still_passes_the_outlier_check():
    closes = [0.5] * 100
    s = g.stats(_rows(closes), 0.25, 1.5)
    s["days"] = 8
    v, fails = g.verdict(s, _args())
    assert v == "CANDIDATE" and not fails


def test_single_priced_name_has_no_trim_and_no_crash():
    s = g.stats(_rows([1.0]), 0.25, 1.5)
    assert s["mean_ex_best"] is None
    s["days"] = 8
    assert not any(f.startswith("(f)") for f in g.verdict(s, _args())[1])


def test_unaffordable_names_are_the_reason_for_check_g():
    # 100 names, close +0.5 for the 20 that cost 20000 (more than the cash), -0.3 for the 80 that cost 100: whole mean 0.0 -> make the whole mean pass first
    prices = [20000.0] * 20 + [100.0] * 80
    closes = [3.0] * 20 + [0.0] * 80          # whole mean +0.60, affordable mean 0.0
    rows = _rows(closes, prices)
    a = _args(cash=9675.0)
    s = g.with_afford(g.stats(rows, 0.25, 1.5), rows, a)
    s["days"] = 8
    assert s["afford"]["priced"] == 80 and abs(s["afford"]["mean_close"]) < 1e-9
    v, fails = g.verdict(s, a)
    assert v == "KEEP" and any(f.startswith("(g)") and "80 names" in f for f in fails)


def test_check_g_is_off_without_cash_and_needs_five_affordable_names():
    rows = _rows([0.5] * 100, [20000.0] * 100)
    s = g.stats(rows, 0.25, 1.5)
    s["days"] = 8
    assert "afford" not in g.with_afford(s, rows, _args(cash=0))                    # no --cash: nothing added
    s2 = g.with_afford(g.stats(rows, 0.25, 1.5), rows, _args(cash=9675.0))
    s2["days"] = 8
    assert s2["afford"]["priced"] == 0
    assert not any(f.startswith("(g)") for f in g.verdict(s2, _args(cash=9675.0))[1])   # no affordable name at all: too few to judge, the other checks decide


def test_cli_prints_the_trim_and_affordable_lines(tmp_path, capsys):
    f = tmp_path / "gates_2026-12-22.txt"
    f.write_text("################ gate cap_cash_available_cap  day 2026-12-22 ################\nBLOCKED NAMES  day 2026-12-22  gate cap_cash_available_cap  (2 symbols)\n\n"
                 "symbol       waits 1st block  source_tab              label\nJSWHL           1     10:00  risk_engine             cash_available_cap\nBAJAJ           1     10:05  risk_engine             cash_available_cap\n\n"
                 "symbols by source_tab: risk_engine 2\n\n---- Dhan outcome, part 1 of 1 ----\n"
                 "symbol       1st block     price   best %  worst %  close %  label\nJSWHL            10:00  13463.00    12.49    -0.45    10.75  RAN\nBAJAJ            10:05    100.00     0.73    -0.61     0.66  NO_MOVE\n")
    g.main([str(f), "--cash", "9675", "--no-slices"])
    out = capsys.readouterr().out
    assert "mean close without the best name" in out and "one share affordable" in out and "RAN names that cost more than the cash: JSWHL 13463" in out


# ---- db_probe ------------------------------------------------------------------------------------------------------------------------------------------------------------
class _Clock:
    def __init__(self, steps):
        self.steps, self.t, self.i = steps, 0.0, 0

    def __call__(self):
        self.t += self.steps[self.i % len(self.steps)]
        self.i += 1
        return self.t


class _Conn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_probe_counts_percentiles_and_reads_a_slow_connect():
    # every perf_counter() call advances 2.0 s: a connect (t1-t0) takes 2000 ms and so does each ping
    conns = []

    def connect():
        c = _Conn()
        conns.append(c)
        return c
    res = p.run_probe(connect, lambda: None, lambda c: None, lambda c: None, n=3, m=4, gap_s=0, clock=_Clock([2.0]), sleep=lambda s: None)
    by = {r["label"]: r for r in res}
    assert by["new physical connect"]["n"] == 3 and by["new physical connect"]["p50"] == 2000.0
    assert by["warm select 1"]["n"] == 4 and by["read trade_decisions"]["n"] >= 1
    assert all(c.closed for c in conns)                                    # every connection is closed again
    L = "\n".join(p.read_lines(res))
    assert "reaching the database" in L and "round trip is 2000 ms" in L


def test_probe_reports_errors_and_stops_hammering_a_failing_read():
    state = {"n": 0}

    def connect():
        state["n"] += 1
        if state["n"] == 2:
            raise RuntimeError("DPY-4024")
        return _Conn()

    reads = {"n": 0}

    def read(c):
        reads["n"] += 1
        raise RuntimeError("ORA-00942")
    res = p.run_probe(connect, lambda: None, lambda c: None, read, n=3, m=10, gap_s=0, clock=_Clock([0.001]), sleep=lambda s: None)
    by = {r["label"]: r for r in res}
    assert by["new physical connect"]["n"] == 2 and by["new physical connect"]["errors"] == 1
    assert reads["n"] == 1 and by["read trade_decisions"]["errors"] == 1 and by["read trade_decisions"]["n"] == 0


def test_probe_all_connects_failing_says_so():
    res = p.run_probe(lambda: (_ for _ in ()).throw(RuntimeError("x")), lambda: None, lambda c: None, None, n=2, m=3, gap_s=0)
    assert "no connection could be opened" in "\n".join(p.read_lines(res))


def test_probe_fast_database_reads_as_low():
    res = p.run_probe(lambda: _Conn(), lambda: None, lambda c: None, lambda c: None, n=2, m=3, gap_s=0, clock=_Clock([0.001]), sleep=lambda s: None)
    assert "all three timings are low" in "\n".join(p.read_lines(res))


def test_render_is_a_table_with_read_and_main_outside_a_container_exits_2(capsys):
    res = p.run_probe(lambda: _Conn(), lambda: None, lambda c: None, None, n=1, m=1, gap_s=0)
    t = p.render("real-trade-service", res)
    assert "DB PROBE real-trade-service" in t and "p95 ms" in t and "\nREAD\n" in t
    assert p.main() == 2 and "run it inside a service container" in capsys.readouterr().out


def test_env_numbers_are_clamped(monkeypatch):
    monkeypatch.setenv("PROBE_N", "9999")
    assert p._env_num("PROBE_N", 8, 1, p.N_MAX) == p.N_MAX
    monkeypatch.setenv("PROBE_N", "abc")
    assert p._env_num("PROBE_N", 8, 1, p.N_MAX) == 8


def test_db_probe_sh_runs_both_services_and_appends_to_the_day_file():
    with tempfile.TemporaryDirectory() as td:
        repo = Path(td)
        (repo / "scripts").mkdir()
        for f in ("db_probe.sh", "db_probe.py"):
            shutil.copy(HERE / f, repo / "scripts" / f)
        fake = repo / "docker"
        fake.write_text('#!/usr/bin/env bash\necho "FAKE $* PROBE_SERVICE_SEEN"; cat >/dev/null\n')
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        r = subprocess.run(["bash", str(repo / "scripts" / "db_probe.sh")], capture_output=True, text=True, env={**os.environ, "DOCKER_BIN": str(fake)})
        assert r.returncode == 0
        assert "compose exec -T -e PROBE_SERVICE=real-trade-service" in r.stdout and "PROBE_SERVICE=position-stocks-service" in r.stdout
        files = list((repo / "gates_out").glob("db_probe_*.txt"))
        assert len(files) == 1 and files[0].read_text().count("FAKE") == 2


if __name__ == "__main__":
    fails = 0
    for k, v in sorted(globals().items()):
        if k.startswith("test_") and callable(v):
            try:
                if v.__code__.co_argcount:
                    continue
                v()
                print("ok  ", k)
            except Exception as e:  # pragma: no cover
                fails += 1
                print("FAIL", k, repr(e))
    sys.exit(1 if fails else 0)
