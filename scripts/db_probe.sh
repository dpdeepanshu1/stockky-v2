#!/usr/bin/env bash
# round 740: run scripts/db_probe.py inside real-trade-service and position-stocks-service and append both reports to gates_out/db_probe_<DAY>.txt (day = today IST).
# Read-only: a few short fresh connections from a throwaway process in each container, no write, no restart. Run once in the open window (09:30-10:30 IST) and once at night, then
# compare p50 / p95 of "new physical connect" (see the READ lines). Test hook: DOCKER_BIN.
#   bash scripts/db_probe.sh            PROBE_N=8 PROBE_M=20 PROBE_GAP_S=1 are passed through
set -u
cd "$(dirname "$0")/.." || exit 1
DOCKER_BIN="${DOCKER_BIN:-docker}"
DAY="$(TZ=Asia/Kolkata date +%F)"
OUT="gates_out/db_probe_${DAY}.txt"
mkdir -p gates_out
rc=0
for svc in real-trade-service position-stocks-service; do
  res=$("$DOCKER_BIN" compose exec -T -e PROBE_SERVICE="$svc" -e PROBE_N="${PROBE_N:-8}" -e PROBE_M="${PROBE_M:-20}" -e PROBE_GAP_S="${PROBE_GAP_S:-1}" "$svc" python3 - < scripts/db_probe.py 2>&1); r=$?
  [ "$r" -ne 0 ] && rc=1
  printf '%s\n\n' "$res" | tee -a "$OUT"
done
echo "(appended to $OUT)"
exit $rc
