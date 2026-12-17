#!/usr/bin/env bash
# round 720: the whole end-of-day review in ONE command. Run from ~/stockky-v2 on the VM after 15:45 IST (or any later day for that day):
#
#   bash scripts/eod_review.sh [YYYY-MM-DD]          # default day: see below
#   DAYS=5 SKIP="scorecard exits" bash scripts/eod_review.sh
#   ADMIN_USERNAME=admin bash scripts/eod_review.sh  # logs in once (silent password prompt; ADMIN_PASSWORD makes it non-interactive)
#
# Steps, in order; a step that fails prints why and the next one still runs:
#   gates      scripts/gates_daily.sh DAY       blocked-name read per gate + Dhan outcomes + risk-engine rejections + the P2 rule check (saves gates_out/gates_DAY.txt
#                                               and, since round 720, the day's OR log lines even for a past day)
#   trades     scripts/daily_trade_report.py    both services' closed trades, by day / hour / hold / reason, failed entries, OR split   -> eod_out/trades_DAY.txt
#   scorecard  scripts/gate_scorecard.py        position-stocks gates: did they block winners or losers (inside its container)       -> eod_out/scorecard_DAY.txt
#   exits      scripts/exit_outcome_report.py   what the price did AFTER every early exit (HELPED / COST per exit reason)            -> eod_out/exit_outcome_DAY.txt
# SKIP="gates trades ..." leaves steps out. DAYS (default 5) = number of TRADING days (weekends and NSE holidays from tz_utils.py do not count) ending at the end of DAY, the same
# window for trades, scorecard and exits (rounds 725 / 726); the header prints it. A run for today before 15:45 IST is flagged as a partial day (round 729).
# Default DAY = today IST, or the last trading day when today is a weekend or an NSE holiday (round 724).
# Read-only: GET requests, `docker compose exec` of read-only scripts and local python. Nothing is changed, no order is placed. The login token lives in this
# shell only (never printed, never written). Paste the printed output (or the eod_out files) back. Test hooks: PYTHON_BIN, DOCKER_BIN, CURL_BIN.
set -uo pipefail
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR" || exit 1
PYTHON_BIN="${PYTHON_BIN:-python3}"
DOCKER_BIN="${DOCKER_BIN:-docker}"
CURL_BIN="${CURL_BIN:-curl}"
DAYS="${DAYS:-5}"
SKIP="${SKIP:-}"
OUT_DIR="${OUT_DIR:-$REPO_DIR/eod_out}"

today="${EOD_TODAY:-$(TZ=Asia/Kolkata date +%F)}"      # EOD_TODAY is a test hook
DAY="${1:-}"
if [ -z "$DAY" ]; then
  # round 723: step back to the last trading day: a weekend (Sat / Sun) AND an NSE holiday that falls on a weekday (25 Dec 2026 is a Friday) have no session, and
  # gates_daily.sh refuses both (exit 3), so the default day used to land on an empty review. Holidays are read from tz_utils.py like gates_daily.sh does.
  DAY="$today"
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if [ "$(date -d "$DAY" +%u)" -ge 6 ] || grep -E "^\s+\"$DAY\"," services/real-trade-service/tz_utils.py >/dev/null 2>&1; then DAY="$(date -d "$DAY -1 day" +%F)"; else break; fi
  done
fi
if ! [[ "$DAY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || ! date -d "$DAY" +%F >/dev/null 2>&1; then
  echo "bad day '$DAY' (want YYYY-MM-DD)" >&2
  exit 2
fi
if ! [[ "$DAYS" =~ ^[0-9]+$ ]] || [ "$DAYS" -lt 1 ]; then DAYS=5; fi
# round 724: the trade window of `trades` / `exits` was "DAYS x 24 h back from the moment of the run", so a run at 16:00 dropped the oldest day's trades (exits before 15:30 are
# earlier than 16:00 - 5 days), a Monday run with DAYS=5 saw 3 trading days, and a catch-up run for a past DAY included trades after DAY. The window is now DAYS TRADING days
# (weekends and tz_utils.py holidays do not count) ending at the END of DAY: WIN_DAYS calendar days back from DAY 23:59:59 IST (--as-of).
AS_OF="${DAY}T23:59:59+05:30"
_d="$DAY"; _n=1
for _ in $(seq 1 60); do
  [ "$_n" -ge "$DAYS" ] && break
  _d="$(date -d "$_d -1 day" +%F)"
  if [ "$(date -d "$_d" +%u)" -lt 6 ] && ! grep -E "^\s+\"$_d\"," services/real-trade-service/tz_utils.py >/dev/null 2>&1; then _n=$((_n+1)); fi
done
START_DAY="$_d"
WIN_DAYS=$(( ( $(date -d "$DAY" +%s) - $(date -d "$_d" +%s) ) / 86400 + 1 ))
mkdir -p "$OUT_DIR"
declare -a STATUS=()
skipped() { [[ " $SKIP " == *" $1 "* ]]; }
hr() { echo; echo "=================== $*"; }
record() { STATUS+=("$1: $2"); }

# one login for the two Python steps (they read TOKEN); only when a step needs it and no token is set
need_token=0
for s in trades exits; do skipped "$s" || need_token=1; done
if [ "$need_token" -eq 1 ] && [ -z "${TOKEN:-}" ] && [ -n "${ADMIN_USERNAME:-}" ]; then
  pw="${ADMIN_PASSWORD:-}"
  if [ -z "$pw" ] && [ -t 0 ]; then read -rsp "Admin password for $ADMIN_USERNAME: " pw; echo >&2; fi
  if [ -n "$pw" ]; then
    payload="$(U="$ADMIN_USERNAME" PW="$pw" "$PYTHON_BIN" -c 'import json,os; print(json.dumps({"username": os.environ["U"], "password": os.environ["PW"]}))')"
    lbody="$(printf '%s' "$payload" | "$CURL_BIN" -s -m 30 -w '\n%{http_code}' -X POST -H 'Content-Type: application/json' -d @- "localhost:8005/auth/login" 2>&1)"
    tok="$(printf '%s' "$lbody" | sed '$d' | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin).get("token",""))' 2>/dev/null)"
    if [ -n "$tok" ]; then export TOKEN="$tok"; echo "login ok" >&2; else echo "login failed: real-trade trades will be skipped by the reports (position-stocks still read)" >&2; fi
  else
    echo "no password given: real-trade trades will be skipped by the reports (position-stocks still read)" >&2
  fi
  unset pw payload lbody tok
elif [ "$need_token" -eq 1 ] && [ -z "${TOKEN:-}" ]; then
  echo "note: no TOKEN and no ADMIN_USERNAME: real-trade trades are skipped by the reports. Set ADMIN_USERNAME=<admin user> to log in once." >&2
fi

echo "EOD REVIEW  day $DAY  window $DAYS day(s)  (today IST $today)"
# round 729: gates_daily.sh already saves a pre-15:45 read as partial_<DAY>.txt, but trades / exits / scorecard of the same run did not say the day was unfinished: trades still open
# are missing and the exits after the read have no later candles (+60m n/a), so those numbers look final and are not. EOD_HHMM is a test hook.
if [ "$DAY" = "$today" ] && [ "${EOD_HHMM:-$(TZ=Asia/Kolkata date +%H%M)}" -lt 1545 ]; then
  echo "WARNING: it is before 15:45 IST, so $DAY is not finished: open trades are missing, late exits have no +60m price, and the gates read is saved as partial_$DAY.txt (not counted as a session). Run again after 15:45 for the real review." >&2
  PARTIAL_NOTE="partial day (before 15:45 IST)"
fi
echo "trade window: $DAYS trading day(s) = $WIN_DAYS calendar day(s) ending $DAY 23:59 IST (scorecard: IST days $START_DAY .. $DAY)"

if skipped gates; then record gates "skipped"; else
  hr "gates: scripts/gates_daily.sh $DAY"
  bash scripts/gates_daily.sh "$DAY"; rc=$?
  # round 735: a partial day is saved as partial_<DAY>.txt by gates_daily.sh, so the summary names that file (it used to say gates_<DAY>.txt, which does not exist then)
  _gf="gates_out/gates_$DAY.txt"; [ -n "${PARTIAL_NOTE:-}" ] && _gf="gates_out/partial_$DAY.txt"
  case "$rc" in 0) record gates "ok (saved $_gf)";; 3) record gates "no session on $DAY (weekend / holiday), nothing saved";; *) record gates "FAILED (exit $rc)";; esac
fi

if skipped trades; then record trades "skipped"; else
  hr "trades: scripts/daily_trade_report.py"
  "$PYTHON_BIN" scripts/daily_trade_report.py --days "$WIN_DAYS" --as-of "$AS_OF" --or-split --out "$OUT_DIR/trades_$DAY.txt"; rc=$?
  case "$rc" in 0) record trades "ok ($OUT_DIR/trades_$DAY.txt)";; 1) record trades "no closed trades in the window";; *) record trades "FAILED (exit $rc)";; esac
fi

if skipped scorecard; then record scorecard "skipped"; else
  hr "scorecard: scripts/gate_scorecard.py (position-stocks container)"
  "$DOCKER_BIN" compose exec -T position-stocks-service python - --from-day "$START_DAY" --to-day "$DAY" --direction auto < scripts/gate_scorecard.py 2>&1 | tee "$OUT_DIR/scorecard_$DAY.txt"
  rc=${PIPESTATUS[0]}
  if [ "$rc" -eq 0 ]; then record scorecard "ok ($OUT_DIR/scorecard_$DAY.txt)"; else record scorecard "FAILED (exit $rc)"; fi
fi

if skipped exits; then record exits "skipped"; else
  hr "exits: scripts/exit_outcome_report.py (Dhan 1-minute candles, about 2 s per name)"
  "$PYTHON_BIN" scripts/exit_outcome_report.py --days "$WIN_DAYS" --as-of "$AS_OF" --out "$OUT_DIR/exit_outcome_$DAY.txt"; rc=$?
  case "$rc" in 0) record exits "ok ($OUT_DIR/exit_outcome_$DAY.txt)";; 1) record exits "no closed trades to price";; *) record exits "FAILED (exit $rc)";; esac
fi

hr "SUMMARY"
for line in "${STATUS[@]}"; do echo "  $line"; done
[ -n "${PARTIAL_NOTE:-}" ] && echo "  NOTE: $PARTIAL_NOTE - do not use these numbers for a rule decision"
echo "Gate rules change only when gate_rule_summary says CANDIDATE; exit rules only when exit_outcome reads HELPED / COST over several sessions."
