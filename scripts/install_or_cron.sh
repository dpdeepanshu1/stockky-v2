#!/usr/bin/env bash
# round 735: keep the day's ENTRY_GATE_OR log lines safe from a container restart. docker logs vanish when a container is recreated (15 Dec: a 16:11 restart
# lost the day's OR lines, so the OR split counted 22 trades as "no OR line"). scripts/save_or_lines.sh already copies them to gates_out/; this puts it on a
# weekday 15:35 IST schedule so the copy exists before any later restart. Read-only: the job only runs `docker compose logs`.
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
LINE="35 15 * * 1-5 cd \"$REPO_DIR\" && bash scripts/save_or_lines.sh >> gates_out/or_cron.log 2>&1"
BEGIN="# $MARK begin (CRON_TZ below applies to every line after it: keep this block last in the crontab)"
END="# $MARK end"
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
    echo "CRON_TZ=Asia/Kolkata"
    echo "$LINE"
    echo "$END"
    echo "This VM's clock: $(date '+%Z %z'). CRON_TZ needs the Debian / Ubuntu cron (3.0pl1 or newer); after --install check with: crontab -l"
    echo "Install with: bash scripts/install_or_cron.sh --install"
    ;;
  --install)
    mkdir -p "$REPO_DIR/gates_out"
    cur="$(read_cron)" || exit 1
    cur="$(printf '%s\n' "$cur" | strip)"
    printf '%s\n%s\nCRON_TZ=Asia/Kolkata\n%s\n%s\n' "$cur" "$BEGIN" "$LINE" "$END" | sed '/^$/d' | "$CRONTAB_BIN" - || { echo "could not write the crontab" >&2; exit 1; }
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
