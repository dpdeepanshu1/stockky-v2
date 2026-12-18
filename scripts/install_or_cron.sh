#!/usr/bin/env bash
# round 735: keep the day's ENTRY_GATE_OR log lines safe from a container restart. docker logs vanish when a container is recreated (15 Dec: a 16:11 restart
# lost the day's OR lines, so the OR split counted 22 trades as "no OR line"). scripts/save_or_lines.sh already copies them to gates_out/; this puts it on a
# weekday 15:35 IST schedule so the copy exists before any later restart. Read-only: the job only runs `docker compose logs`.
# 18 Dec: the first version relied on CRON_TZ=Asia/Kolkata and this VM's cron ignores it (the 15:50 log dump below it also ran at 15:50 UTC), so the job would have run at 21:05 IST.
# The line now uses the VM's OWN clock: 15:35 IST converted to local time with `date` (10:05 on a UTC VM), no CRON_TZ. Only when that conversion lands on another calendar day
# (a zone like UTC+14) does it fall back to the CRON_TZ block and say so.
#
#   bash scripts/install_or_cron.sh            # PRINT the crontab line and what would change; nothing is installed
#   bash scripts/install_or_cron.sh --install  # add it to the current user's crontab (idempotent: one marked block "stockky-or-save", appended last)
#   bash scripts/install_or_cron.sh --remove   # take that line out again
#
# Run from ~/stockky-v2 on the VM as the user that runs docker (ubuntu). Test hooks: CRONTAB_BIN, REPO_DIR.
set -u
REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
CRONTAB_BIN="${CRONTAB_BIN:-crontab}"
MARK="stockky-or-save"
MODE="${1:-print}"
CMD="cd \"$REPO_DIR\" && bash scripts/save_or_lines.sh >> gates_out/or_cron.log 2>&1"
_day="$(TZ=Asia/Kolkata date +%F)"
_loc="$(date -d "TZ=\"Asia/Kolkata\" $_day 15:35" '+%M %H %F' 2>/dev/null)"
read -r _lm _lh _ld <<< "$_loc"
if [ -n "$_loc" ] && [ "$_ld" = "$_day" ]; then
  USE_TZ=0
  LINE="$((10#$_lm)) $((10#$_lh)) * * 1-5 $CMD"
  BEGIN="# $MARK begin (15:35 IST written in this VM's own clock, $(date '+%Z %z'); no CRON_TZ needed)"
else
  USE_TZ=1
  LINE="35 15 * * 1-5 $CMD"
  BEGIN="# $MARK begin (CRON_TZ below applies to every line after it: keep this block last in the crontab; needs a cron that supports CRON_TZ)"
  echo "note: 15:35 IST is another calendar day on this VM's clock, so the CRON_TZ form is used" >&2
fi
END="# $MARK end"
tzline() { [ "$USE_TZ" -eq 1 ] && echo "CRON_TZ=Asia/Kolkata"; return 0; }
strip() { sed "/# $MARK begin/,/# $MARK end/d"; }
case "$REPO_DIR" in *%*|*$'\n'*) echo "REPO_DIR contains % or a newline, which cron cannot take: $REPO_DIR" >&2; exit 1;; esac
# the current crontab, or nothing when the user has none. Any OTHER read error stops us: writing back after a failed read would wipe the user's jobs.
read_cron() {
  local out rc
  out="$("$CRONTAB_BIN" -l 2>&1)"; rc=$?
  if [ "$rc" -ne 0 ]; then
    case "$out" in *"no crontab"*) return 0;; *) echo "could not read the crontab ($out); nothing changed" >&2; return 1;; esac
  fi
  printf '%s\n' "$out"
}
case "$MODE" in
  print|--print)
    echo "Crontab lines (weekdays 15:35 IST; save_or_lines.sh merges and de-duplicates, so a re-run is safe):"
    echo "$BEGIN"
    tzline
    echo "$LINE"
    echo "$END"
    echo "This VM's clock: $(date '+%Z %z'). After --install check with: crontab -l"
    echo "Install with: bash scripts/install_or_cron.sh --install"
    ;;
  --install)
    mkdir -p "$REPO_DIR/gates_out"
    cur="$(read_cron)" || exit 1
    cur="$(printf '%s\n' "$cur" | strip)"
    { printf '%s\n%s\n' "$cur" "$BEGIN"; tzline; printf '%s\n%s\n' "$LINE" "$END"; } | sed '/^$/d' | "$CRONTAB_BIN" - || { echo "could not write the crontab" >&2; exit 1; }
    echo "installed: $LINE"
    ;;
  --remove)
    cur="$(read_cron)" || exit 1
    cur="$(printf '%s\n' "$cur" | strip)"
    printf '%s\n' "$cur" | sed '/^$/d' | "$CRONTAB_BIN" - || { echo "could not write the crontab" >&2; exit 1; }
    echo "removed the $MARK lines"
    ;;
  *)
    echo "usage: bash scripts/install_or_cron.sh [--install | --remove]" >&2
    exit 2
    ;;
esac
