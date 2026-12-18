"""round 735: (1) the shadow reads of daily_trade_report.py, (2) the partial-day gates path in the eod_review.sh SUMMARY, (3) install_or_cron.sh. No docker, no network.
Plain asserts or pytest (bash is required)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daily_trade_report as d  # noqa: E402
import test_round720_eod_review_and_or_save as T  # noqa: E402


def _rt(pid, sym, o, c, net, ret, reason="stop_hit"):
    return {"position_id": pid, "symbol": sym, "opened_at": o, "closed_at": c, "net_pnl": net, "gross_pnl": net + 5, "return_pct": ret, "exit_reason": reason, "quantity": 10, "origin": "system"}


# IST = UTC + 5:30: 04:15Z = 09:45, 04:35Z = 10:05, 05:10Z = 10:40, 06:00Z = 11:30
RECS = {"records": [
    _rt(1, "A", "2026-12-16T03:50:00Z", "2026-12-16T04:20:00Z", -50.0, -1.2),     # 09:20
    _rt(2, "B", "2026-12-16T04:35:00Z", "2026-12-16T05:00:00Z", -80.0, -1.5),     # 10:05
    _rt(3, "C", "2026-12-16T04:40:00Z", "2026-12-16T05:30:00Z", -20.0, -0.1),     # 10:10
    _rt(4, "D", "2026-12-16T05:10:00Z", "2026-12-16T06:00:00Z", 60.0, 0.8),       # 10:40
    _rt(5, "E", "2026-12-16T06:00:00Z", "2026-12-16T06:30:00Z", 10.0, 0.1),       # 11:30
]}


def _rows():
    return d.rows_from_rt(RECS)


def test_shadow_cut_table_counts_removed_and_kept_trades():
    L = "\n".join(d.shadow_section(_rows(), min_n=2))
    assert "SHADOW READS" in L and "Entries by 30-minute slice" in L
    cut = L.split("What if no trade")[1].splitlines()
    line = {c: next(x for x in cut if x.startswith(c + " ")) for c in ("09:45", "10:00", "10:30", "11:00")}
    assert line["09:45"].split()[1:3] == ["1", "-50"]          # only A is earlier than 09:45
    assert line["10:00"].split()[1:3] == ["1", "-50"]          # B is 10:05, so still kept
    assert line["10:30"].split()[1:3] == ["3", "-150"]         # A, B, C removed: -50 -80 -20
    assert line["11:00"].split()[1:3] == ["4", "-90"]          # D (+60) is removed too
    assert "(all trades)" in L


def test_shadow_cut_removed_plus_kept_always_equals_the_total():
    rows = _rows()
    tot = d.stats(rows)["net"]
    for c in d.SHADOW_CUTS:
        cm = int(c[:2]) * 60 + int(c[3:5])
        gone = sum(r["pnl"] for r in rows if d._entry_min(r) < cm)
        kept = sum(r["pnl"] for r in rows if d._entry_min(r) >= cm)
        assert abs(gone + kept - tot) < 1e-9


def test_return_zones_put_every_trade_in_exactly_one_zone_and_mark_the_charge_zone():
    rows = _rows()
    zones = [d._ret_zone(r["ret"]) for r in rows]
    assert zones == ["<= -1.0", "<= -1.0", "-0.3..+0.3 *", "+0.3..+1.0", "-0.3..+0.3 *"]
    assert d._ret_zone(-1.0) == "<= -1.0" and d._ret_zone(-0.3) == "-1.0..-0.3" and d._ret_zone(0.3) == "-0.3..+0.3 *" and d._ret_zone(1.0) == "+0.3..+1.0"
    L = "\n".join(d.shadow_section(rows, min_n=2))
    assert "-0.3..+0.3 *" in L and "charges decides" in L


def test_shadow_section_empty_and_missing_returns():
    assert d.shadow_section([]) == []
    rows = _rows()
    rows[0]["ret"] = None
    L = "\n".join(d.shadow_section(rows, 2))
    assert "1 trade(s) without a return %" in L


def test_shadow_is_in_the_full_report_and_changes_no_total():
    rows = _rows()
    text = d.build_report(rows, 5, 2)
    assert "SHADOW READS" in text and "TOTAL: 5 trades" in text and "never changes live trading by itself" in text


def test_eod_summary_names_partial_file_before_1545_and_gates_file_after():
    with tempfile.TemporaryDirectory() as t:
        repo = T._fake_repo(Path(t))
        base = {"SKIP": "trades scorecard exits", "EOD_TODAY": "2026-12-04"}
        early = T._run_eod(repo, ["2026-12-04"], dict(base, EOD_HHMM="1130"))
        assert "gates: ok (saved gates_out/partial_2026-12-04.txt)" in early.stdout, early.stdout
        assert "gates_2026-12-04.txt" not in early.stdout.split("SUMMARY")[1]
        late = T._run_eod(repo, ["2026-12-04"], dict(base, EOD_HHMM="1600"))
        assert "gates: ok (saved gates_out/gates_2026-12-04.txt)" in late.stdout, late.stdout
        past = T._run_eod(repo, ["2026-12-03"], dict(base, EOD_HHMM="1130"))
        assert "gates: ok (saved gates_out/gates_2026-12-03.txt)" in past.stdout, past.stdout


def _fake_crontab(d_: Path) -> Path:
    return T._exe(d_ / "crontab", r'''#!/usr/bin/env bash
f="$(dirname "$0")/store"
if [ "${1:-}" = "-l" ]; then [ -f "$f" ] && cat "$f" || { echo "no crontab for user" >&2; exit 1; }; else cat > "$f"; fi
''')


def _cron(args, d_: Path, tz="UTC"):
    env = dict(os.environ, CRONTAB_BIN=str(d_ / "crontab"), REPO_DIR=str(d_ / "repo"), TZ=tz)
    return subprocess.run(["bash", str(HERE / "install_or_cron.sh"), *args], capture_output=True, text=True, env=env)


def test_install_or_cron_print_changes_nothing_install_is_idempotent_and_remove_keeps_other_jobs():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / "repo").mkdir()
        _fake_crontab(t)
        (t / "store").write_text("0 1 * * * echo keep\n")
        r = _cron([], t)
        assert r.returncode == 0 and "5 10 * * 1-5" in r.stdout and "CRON_TZ" not in r.stdout.replace("no CRON_TZ needed", "")   # UTC VM: 15:35 IST = 10:05
        assert (t / "store").read_text() == "0 1 * * * echo keep\n"                 # print mode wrote nothing
        assert _cron(["--install"], t).returncode == 0 and _cron(["--install"], t).returncode == 0
        s = (t / "store").read_text()
        assert s.count("save_or_lines.sh") == 1 and "CRON_TZ=Asia/Kolkata" not in s and "echo keep" in s
        assert any(x.startswith("5 10 * * 1-5 ") for x in s.splitlines())
        assert s.index("echo keep") < s.index("save_or_lines")                        # our block is last
        assert (t / "repo" / "gates_out").is_dir()
        assert _cron(["--remove"], t).returncode == 0
        s = (t / "store").read_text()
        assert "save_or_lines" not in s and "stockky-or-save" not in s and "echo keep" in s
        assert _cron(["--bogus"], t).returncode == 2


def test_install_or_cron_converts_to_the_vm_clock_and_falls_back_to_cron_tz_only_when_the_day_differs():
    for tz, want in (("UTC", "5 10 * * 1-5 "), ("Asia/Kolkata", "35 15 * * 1-5 "), ("America/New_York", None), ("Pacific/Auckland", None)):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            (t / "repo").mkdir()
            _fake_crontab(t)
            assert _cron(["--install"], t, tz).returncode == 0
            s = (t / "store").read_text()
            line = next(x for x in s.splitlines() if "save_or_lines.sh" in x)
            if want:
                assert line.startswith(want) and "CRON_TZ=" not in s, (tz, line)
            else:
                assert "CRON_TZ=" not in s and line.split()[2:5] == ["*", "*", "1-5"], (tz, line)
    with tempfile.TemporaryDirectory() as t:                                         # UTC+14: 10:05 UTC is 00:05 of the NEXT day -> CRON_TZ form
        t = Path(t)
        (t / "repo").mkdir()
        _fake_crontab(t)
        r = _cron(["--install"], t, "Pacific/Kiritimati")
        s = (t / "store").read_text()
        assert r.returncode == 0 and "CRON_TZ=Asia/Kolkata" in s and "35 15 * * 1-5 " in s and "CRON_TZ form" in r.stderr


def test_install_or_cron_works_when_the_user_has_no_crontab_yet():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / "repo").mkdir()
        _fake_crontab(t)
        assert _cron(["--install"], t).returncode == 0
        assert "save_or_lines.sh" in (t / "store").read_text()


def test_install_or_cron_never_writes_back_after_a_failed_read_and_refuses_percent_paths():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / "repo").mkdir()
        T._exe(t / "crontab", "#!/usr/bin/env bash\nif [ \"${1:-}\" = \"-l\" ]; then echo 'crontab: permission denied' >&2; exit 1; fi\ncat > \"$(dirname \"$0\")/written\"\n")
        r = _cron(["--install"], t)
        assert r.returncode == 1 and "nothing changed" in r.stderr and not (t / "written").exists()
        r = _cron(["--remove"], t)
        assert r.returncode == 1 and not (t / "written").exists()
        env = dict(os.environ, CRONTAB_BIN=str(t / "crontab"), REPO_DIR=str(t / "re%po"))
        r = subprocess.run(["bash", str(HERE / "install_or_cron.sh"), "--install"], capture_output=True, text=True, env=env)
        assert r.returncode == 1 and "%" in r.stderr and not (t / "written").exists()


def test_install_or_cron_quotes_a_path_with_spaces():
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        (t / "my repo").mkdir()
        _fake_crontab(t)
        env = dict(os.environ, CRONTAB_BIN=str(t / "crontab"), REPO_DIR=str(t / "my repo"))
        assert subprocess.run(["bash", str(HERE / "install_or_cron.sh"), "--install"], capture_output=True, text=True, env=env).returncode == 0
        line = next(x for x in (t / "store").read_text().splitlines() if "save_or_lines" in x)
        assert f'cd "{t / "my repo"}" &&' in line


def test_shadow_ignores_non_finite_returns():
    rows = _rows()
    rows[0]["ret"] = float("nan")
    rows[1]["ret"] = float("inf")
    L = "\n".join(d.shadow_section(rows, 2))
    assert "Closes by return %" in L and ">= +1.0" not in L.split("Closes by return %")[1]


def test_new_and_changed_scripts_parse():
    for n in ("install_or_cron.sh", "eod_review.sh", "save_or_lines.sh"):
        assert subprocess.run(["bash", "-n", str(HERE / n)], capture_output=True, text=True).returncode == 0, n
    assert subprocess.run([sys.executable, "-m", "py_compile", str(HERE / "daily_trade_report.py")], capture_output=True).returncode == 0


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
