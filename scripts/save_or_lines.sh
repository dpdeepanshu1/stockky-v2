#!/usr/bin/env bash
# round 720: save the ENTRY_GATE_OR log lines of ONE trading day to gates_out/or_<service>_<DAY>.txt. Run from ~/stockky-v2 on the VM:
#
#   bash scripts/save_or_lines.sh [YYYY-MM-DD] [OUT_DIR]       (default day = today IST, default OUT_DIR = gates_out)
#
# gates_daily.sh (round 717) only saved these lines for TODAY, so a read taken on a Saturday for Friday (or any later run for a past day) saved none, and the lines vanish
# the moment a container is recreated. This does the same save for any day whose docker logs are still there (IST 08:30-16:30 window, `--since/--until`). It merges with
# an existing file and de-duplicates, so a re-run is safe. A service with no OR line writes NO file ("no file = unknown, not zero"); a docker error is printed, never turned
# into "none". If a container was recreated during that day the lines before the recreate are gone: the file then holds only what the log still had.
# Read-only (docker compose logs). Test hook: DOCKER_BIN.
set -u
cd "$(dirname "$0")/.." || exit 1
DOCKER_BIN="${DOCKER_BIN:-docker}"
DAY="${1:-$(TZ=Asia/Kolkata date +%F)}"
OUT_DIR="${2:-gates_out}"
if ! [[ "$DAY" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || ! date -d "$DAY" +%F >/dev/null 2>&1; then
  echo "bad day '$DAY' (want YYYY-MM-DD)" >&2
  exit 2
fi
if [[ "$DAY" > "$(TZ=Asia/Kolkata date +%F)" ]]; then
  echo "DAY=$DAY is after today: no log lines yet" >&2
  exit 2
fi
mkdir -p "$OUT_DIR"
rc_all=0
for svc in real-trade-service position-stocks-service; do
  of="$OUT_DIR/or_${svc}_${DAY}.txt"
  tmp=$(mktemp)
  logs=$("$DOCKER_BIN" compose logs --no-color --timestamps --since "${DAY}T03:00:00Z" --until "${DAY}T11:00:00Z" "$svc" 2>&1); rc=$?
  printf '%s\n' "$logs" | grep ENTRY_GATE_OR > "$tmp"
  n=$(wc -l < "$tmp" | tr -d ' ')
  if [ "$rc" -ne 0 ]; then
    echo "OR lines: could not read the $svc log (docker exit $rc): $(printf '%s' "$logs" | head -c 120)"
    rc_all=1
  elif [ "$n" -gt 0 ]; then
    [ -f "$of" ] && cat "$of" >> "$tmp"
    sort -u "$tmp" > "$of"
    echo "OR lines: $(wc -l < "$of" | tr -d ' ') saved in $of ($n read now)"
  else
    echo "OR lines: none in the $svc log for $DAY (nothing saved: no file means unknown, not zero)"
  fi
  rm -f "$tmp"
done
exit $rc_all
