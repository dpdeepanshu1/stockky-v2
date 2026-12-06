"""round 720: save_or_lines.sh (OR log lines of any past day), the gates_daily.sh hook for a past day, eod_review.sh orchestration. No docker, no network:
the scripts run against a fake `docker` and stub scripts in a temp copy of the repo layout. Plain asserts or pytest (bash is required)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _exe(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _fake_docker(d: Path) -> Path:
    # `docker compose logs ... <service>`: real-trade prints two OR lines (one twice), position-stocks prints none unless FAKE_PS_OR is set, FAKE_RC_PS makes it fail.
    return _exe(d / "docker", r'''#!/usr/bin/env bash
case "$*" in
  *"logs"*"real-trade-service"*) printf 'INFO entry_engine: REAL AAA ENTRY_GATE_OR: passed\nINFO other line\nINFO entry_engine: REAL AAA ENTRY_GATE_OR: passed\nINFO entry_engine: REAL BBB ENTRY_GATE_OR: passed\n';;
  *"logs"*"position-stocks-service"*)
     if [ -n "${FAKE_RC_PS:-}" ]; then echo "Error response from daemon: no such service"; exit "$FAKE_RC_PS"; fi
     if [ -n "${FAKE_PS_OR:-}" ]; then echo "position-stocks entry: PPP ENTRY_GATE_OR passed"; else echo "INFO nothing relevant"; fi;;
  *"exec"*"position-stocks-service"*) cat >/dev/null; echo "FAKE SCORECARD days=$*";;
esac
exit 0
''')


def _run_save(args, env_extra=None, out_dir=None):
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        fd = _fake_docker(t)
        out = out_dir or (t / "out")
        env = dict(os.environ, DOCKER_BIN=str(fd), **(env_extra or {}))
        r = subprocess.run(["bash", str(HERE / "save_or_lines.sh"), *args, str(out)], capture_output=True, text=True, env=env, cwd=str(ROOT))
        files = {p.name: p.read_text() for p in out.glob("*")} if out.exists() else {}
        return r, files


def test_save_or_lines_writes_one_deduped_file_per_service_with_lines_and_none_otherwise():
    r, files = _run_save(["2026-12-04"])
    assert r.returncode == 0, r.stderr
    f = files["or_real-trade-service_2026-12-04.txt"].splitlines()
    assert len(f) == 2 and all("ENTRY_GATE_OR" in x for x in f)                 # the repeated AAA line is de-duplicated, the non-OR line dropped
    assert "or_position-stocks-service_2026-12-04.txt" not in files              # no OR line -> NO file (unknown, not zero)
    assert "none in the position-stocks-service log for 2026-12-04" in r.stdout and "2 saved in" in r.stdout


def test_save_or_lines_merges_with_an_existing_file_and_a_docker_error_is_not_none():
    with tempfile.TemporaryDirectory() as t:
        out = Path(t) / "gates_out"
        out.mkdir()
        (out / "or_real-trade-service_2026-12-04.txt").write_text("INFO entry_engine: REAL OLD ENTRY_GATE_OR: earlier\n")
        r, files = _run_save(["2026-12-04"], {"FAKE_RC_PS": "1"}, out_dir=out)
        assert r.returncode == 1                                                  # a service whose log could not be read makes the run exit 1
        assert "could not read the position-stocks-service log (docker exit 1)" in r.stdout and "no such service" in r.stdout
        assert "or_position-stocks-service_2026-12-04.txt" not in files
        merged = files["or_real-trade-service_2026-12-04.txt"]
        assert "OLD" in merged and "AAA" in merged and "BBB" in merged and len(merged.splitlines()) == 3
        r2, files2 = _run_save(["2026-12-04"], out_dir=out)                       # a re-run changes nothing
        assert files2["or_real-trade-service_2026-12-04.txt"] == merged


def test_save_or_lines_position_stocks_lines_and_bad_days():
    r, files = _run_save(["2026-12-03"], {"FAKE_PS_OR": "1"})
    assert r.returncode == 0 and "PPP" in files["or_position-stocks-service_2026-12-03.txt"]
    for bad in (["2026-13-45"], ["tomorrow"], ["2099-01-01"]):
        rb, _ = _run_save(bad)
        assert rb.returncode == 2, (bad, rb.stdout, rb.stderr)


def test_gates_daily_calls_save_or_lines_for_a_past_day_only_and_still_before_the_rule_check():
    sh = (HERE / "gates_daily.sh").read_text(encoding="utf-8")
    i = sh.index("# round 720")
    blk = sh[i: sh.index("\n  fi\n", i)]
    assert 'if [ "$DAY" != "$(TZ=Asia/Kolkata date +%F)" ]' in blk and 'save_or_lines.sh" "$DAY"' in blk and "|| echo" in blk      # a failure never stops the read
    assert sh.index("# round 717 (E737)") < i < sh.index("python3 scripts/gate_rule_summary.py", i)
    assert sh.index('echo "saved: $f"') < i


# ---- eod_review.sh ------------------------------------------------------------------------------------------------------------------------------------
def _fake_repo(t: Path, gates_rc=0, report_rc=0):
    sd = t / "repo" / "scripts"
    sd.mkdir(parents=True)
    shutil.copy(HERE / "eod_review.sh", sd / "eod_review.sh")
    _exe(sd / "gates_daily.sh", f'#!/usr/bin/env bash\necho "STUB gates_daily $1"\nexit {gates_rc}\n')
    (sd / "daily_trade_report.py").write_text(
        "import sys,os\nout=sys.argv[sys.argv.index('--out')+1]\nopen(out,'w').write('STUB TRADES '+' '.join(sys.argv[1:])+' TOKEN='+('yes' if os.environ.get('TOKEN') else 'no'))\nprint('STUB trades report')\nsys.exit(%d)\n" % report_rc)
    (sd / "exit_outcome_report.py").write_text("import sys\nout=sys.argv[sys.argv.index('--out')+1]\nopen(out,'w').write('STUB EXITS '+' '.join(sys.argv[1:]))\nprint('STUB exit outcome')\n")
    (sd / "gate_scorecard.py").write_text("print('stub scorecard source')\n")
    return t / "repo"


def _run_eod(repo: Path, args, env_extra=None):
    fd = _fake_docker(repo.parent)
    env = dict(os.environ, DOCKER_BIN=str(fd), PYTHON_BIN=sys.executable, **(env_extra or {}))
    env.pop("TOKEN", None) if "TOKEN" not in (env_extra or {}) else None
    return subprocess.run(["bash", str(repo / "scripts" / "eod_review.sh"), *args], capture_output=True, text=True, env=env, cwd=str(repo))


def test_eod_review_runs_every_step_writes_the_files_and_summarises():
    with tempfile.TemporaryDirectory() as t:
        repo = _fake_repo(Path(t))
        r = _run_eod(repo, ["2026-12-04"], {"TOKEN": "abc", "DAYS": "7"})
        assert r.returncode == 0, r.stderr
        o = r.stdout
        assert "EOD REVIEW  day 2026-12-04  window 7 day(s)" in o
        assert "STUB gates_daily 2026-12-04" in o and "STUB trades report" in o and "FAKE SCORECARD" in o and "STUB exit outcome" in o
        out = repo / "eod_out"
        assert "--days 9 --as-of 2026-12-04T23:59:59+05:30 --or-split" in (out / "trades_2026-12-04.txt").read_text() and "TOKEN=yes" in (out / "trades_2026-12-04.txt").read_text()
        assert "--days 9 --as-of 2026-12-04T23:59:59+05:30" in (out / "exit_outcome_2026-12-04.txt").read_text()
        assert "FAKE SCORECARD" in (out / "scorecard_2026-12-04.txt").read_text() and "--from-day 2026-11-26 --to-day 2026-12-04" in (out / "scorecard_2026-12-04.txt").read_text()
        summary = o.split("SUMMARY")[1]
        for k in ("gates: ok", "trades: ok", "scorecard: ok", "exits: ok"):
            assert k in summary, summary


def test_eod_review_a_failing_step_does_not_stop_the_next_and_skip_works():
    with tempfile.TemporaryDirectory() as t:
        repo = _fake_repo(Path(t), gates_rc=1, report_rc=2)
        r = _run_eod(repo, ["2026-12-04"], {"SKIP": "scorecard"})
        s = r.stdout.split("SUMMARY")[1]
        assert "gates: FAILED (exit 1)" in s and "trades: FAILED (exit 2)" in s and "scorecard: skipped" in s and "exits: ok" in s, s
        assert "FAKE SCORECARD" not in r.stdout and not (repo / "eod_out" / "scorecard_2026-12-04.txt").exists()
        repo2 = _fake_repo(Path(t) / "b", gates_rc=3)
        assert "gates: no session on 2026-12-04" in _run_eod(repo2, ["2026-12-04"]).stdout


def test_eod_review_bad_day_and_the_weekend_default_is_a_friday():
    with tempfile.TemporaryDirectory() as t:
        repo = _fake_repo(Path(t))
        assert _run_eod(repo, ["nonsense"]).returncode == 2
        r = _run_eod(repo, [], {"SKIP": "gates trades scorecard exits"})
        day = r.stdout.splitlines()[0].split("day ")[1].split()[0]
        import datetime as dt
        assert dt.date.fromisoformat(day).weekday() < 5, day                      # whatever today is, the default day is a weekday


def test_eod_review_default_day_skips_weekends_and_nse_holidays_round723():
    with tempfile.TemporaryDirectory() as td:
        repo = _fake_repo(Path(td))
        tz = repo / "services" / "real-trade-service"
        tz.mkdir(parents=True)
        (tz / "tz_utils.py").write_text('_H = {\n    "2026-12-25",  # Christmas\n    "2026-12-24",  # made-up neighbour: two holidays in a row\n}\n')

        def day_for(today):
            r = _run_eod(repo, [], {"SKIP": "gates trades scorecard exits", "EOD_TODAY": today})
            return r.stdout.splitlines()[0].split("day ")[1].split()[0]
        assert day_for("2026-12-25") == "2026-12-23"      # Friday holiday + Thursday holiday -> Wednesday
        assert day_for("2026-12-27") == "2026-12-23"      # Sunday -> Sat -> Fri holiday -> Thu holiday -> Wed
        assert day_for("2026-12-22") == "2026-12-22"      # an ordinary weekday is untouched
        assert day_for("2026-12-26") == "2026-12-23"
        (tz / "tz_utils.py").unlink()
        assert day_for("2026-12-25") == "2026-12-25"      # no holiday file: weekday stays (gates_daily still refuses the holiday itself)
        assert _run_eod(repo, ["2026-12-25"], {"SKIP": "gates trades scorecard exits", "EOD_TODAY": "2026-12-25"}).stdout.startswith("EOD REVIEW  day 2026-12-25")   # an explicit day is never changed


def test_eod_review_window_counts_trading_days_and_ends_at_the_end_of_day_round724():
    with tempfile.TemporaryDirectory() as td:
        repo = _fake_repo(Path(td))
        tz = repo / "services" / "real-trade-service"
        tz.mkdir(parents=True)
        (tz / "tz_utils.py").write_text('_H = {\n    "2026-11-24",  # Guru Nanak Jayanti\n}\n')

        def win(day, days):
            r = _run_eod(repo, [day], {"TOKEN": "x", "DAYS": str(days), "SKIP": "gates scorecard"})
            return (repo / "eod_out" / f"trades_{day}.txt").read_text()
        assert "--days 5 --as-of 2026-12-04T23:59:59+05:30" in win("2026-12-04", 5)    # Mon 30 Nov .. Fri 4 Dec = 5 trading days = 5 calendar days
        assert "--days 7 --as-of 2026-12-07T23:59:59+05:30" in win("2026-12-07", 5)    # Mon: Mon + Fri Thu Wed Tue, the weekend is not counted
        assert "--days 1 --as-of 2026-12-04T23:59:59+05:30" in win("2026-12-04", 1)
        assert "--days 7 --as-of 2026-11-26T23:59:59+05:30" in win("2026-11-26", 4)    # Thu 26, Wed 25, (Tue 24 holiday), Mon 23, Fri 20 = 4 trading days over 7 calendar days


def test_eod_review_warns_when_the_day_is_not_finished_round729():
    with tempfile.TemporaryDirectory() as td:
        repo = _fake_repo(Path(td))
        base = {"SKIP": "gates trades scorecard exits", "EOD_TODAY": "2026-12-04"}
        early = _run_eod(repo, ["2026-12-04"], dict(base, EOD_HHMM="1130"))
        assert "before 15:45 IST" in early.stderr and "do not use these numbers" in early.stdout
        late = _run_eod(repo, ["2026-12-04"], dict(base, EOD_HHMM="1600"))
        assert "before 15:45" not in late.stderr and "do not use these numbers" not in late.stdout
        past = _run_eod(repo, ["2026-12-03"], dict(base, EOD_HHMM="1130"))                 # a past day is finished whatever the clock says
        assert "before 15:45" not in past.stderr and "do not use these numbers" not in past.stdout


def test_every_new_shell_script_parses():
    for n in ("save_or_lines.sh", "eod_review.sh", "gates_daily.sh"):
        assert subprocess.run(["bash", "-n", str(HERE / n)], capture_output=True, text=True).returncode == 0, n


if __name__ == "__main__":
    for k, v in list(globals().items()):
        if k.startswith("test_"):
            v()
    print("ok")
