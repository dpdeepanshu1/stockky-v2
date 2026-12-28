#!/usr/bin/env bash
# round 742: background DB stall watcher for real-trade-service and position-stocks-service (read-only; see scripts/db_stall_watch.py).
#   bash scripts/db_stall_watch.sh start      start both watchers in the background (nohup, pid files in gates_out/)
#   bash scripts/db_stall_watch.sh status     alive / dead + last lines
#   bash scripts/db_stall_watch.sh stop       stop both
#   bash scripts/db_stall_watch.sh report     print the stall report for today's file (IST day)
# Output: gates_out/db_stall_<DAY>.txt (one file for both services). Env passed through: WATCH_SECONDS (default 23400), WATCH_INTERVAL_S, WATCH_STALL_MS, WATCH_CONNECT_EVERY.
# No restart, no write to the database. Test hook: DOCKER_BIN.
set -u
cd "$(dirname "$0")/.." || exit 1
DOCKER_BIN="${DOCKER_BIN:-docker}"
DAY="$(TZ=Asia/Kolkata date +%F)"
OUT="gates_out/db_stall_${DAY}.txt"
mkdir -p gates_out
SERVICES="real-trade-service position-stocks-service"
cmd="${1:-status}"

case "$cmd" in
  start)
    for svc in $SERVICES; do
      pf="gates_out/db_stall_${svc}.pid"
      if [ -f "$pf" ] && kill -0 "$(cat "$pf" 2>/dev/null)" 2>/dev/null; then
        echo "$svc: already running (pid $(cat "$pf"))"; continue
      fi
      nohup "$DOCKER_BIN" compose exec -T -e WATCH_SERVICE="$svc" -e WATCH_SECONDS="${WATCH_SECONDS:-23400}" -e WATCH_INTERVAL_S="${WATCH_INTERVAL_S:-5}" \
        -e WATCH_STALL_MS="${WATCH_STALL_MS:-1000}" -e WATCH_CONNECT_EVERY="${WATCH_CONNECT_EVERY:-12}" "$svc" python3 - < scripts/db_stall_watch.py >> "$OUT" 2>&1 &
      echo $! > "$pf"
      echo "$svc: started (pid $(cat "$pf")) -> $OUT"
    done
    ;;
  stop)
    for svc in $SERVICES; do
      pf="gates_out/db_stall_${svc}.pid"
      if [ -f "$pf" ]; then
        pid="$(cat "$pf" 2>/dev/null)"
        kill "$pid" 2>/dev/null && echo "$svc: stopped (pid $pid)" || echo "$svc: not running"
        rm -f "$pf"
      else
        echo "$svc: no pid file"
      fi
    done
    ;;
  status)
    for svc in $SERVICES; do
      pf="gates_out/db_stall_${svc}.pid"
      if [ -f "$pf" ] && kill -0 "$(cat "$pf" 2>/dev/null)" 2>/dev/null; then echo "$svc: running (pid $(cat "$pf"))"; else echo "$svc: NOT running"; fi
    done
    [ -f "$OUT" ] && { echo "--- last lines of $OUT"; tail -n 6 "$OUT"; } || echo "(no $OUT yet)"
    ;;
  report)
    [ -f "$OUT" ] || { echo "no $OUT"; exit 1; }
    python3 scripts/db_stall_watch.py --report "$OUT"
    ;;
  *)
    echo "usage: bash scripts/db_stall_watch.sh start|stop|status|report"; exit 2
    ;;
esac
