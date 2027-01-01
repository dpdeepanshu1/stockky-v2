#!/usr/bin/env bash
# Runs every simulation. Read only: nothing here touches the live database or containers.
# Usage:  bash scripts/sims/run_all.sh [REPO_DIR]     (default REPO_DIR=$HOME/stockky-v2)
# Needs: python3 with pandas numpy scipy; git. Takes ~15 minutes (the Invest replay is ~2 min each, 1-2 GB RAM).
# Do NOT run it during market hours on a small VM: it is CPU heavy (use `nice` or run after 15:45 IST).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="${1:-$HOME/stockky-v2}"
DATA="$HOME/eod2_data"; WORK="$HOME/sim_work"; OUT="$HOME/sim_out"
mkdir -p "$WORK" "$OUT"
python3 -c "import pandas, numpy, scipy" 2>/dev/null || python3 -m pip install --user --break-system-packages pandas numpy scipy
if [ -d "$DATA/.git" ]; then git -C "$DATA" pull --ff-only -q; else git clone -q --depth 1 https://github.com/BennyThadikaran/eod2_data.git "$DATA"; fi
DAILY="$DATA/daily"; [ -d "$DAILY" ] || DAILY="$DATA/data/daily"
echo "data: $DAILY ($(ls "$DAILY" | wc -l) files)"
cd "$HERE"
nice python3 sim_load.py "$DAILY" "$WORK"
nice python3 sim_intraday.py "$WORK" | tee "$OUT/1_intraday.txt"
nice python3 sim_momentum.py "$WORK" "$DAILY" | tee "$OUT/2_momentum.txt"
nice python3 sim_realtrades.py "$REPO/rt_records_120d.json" | tee "$OUT/3_realtrades.txt"
# Invest Guide replays: backtest.py imports the service's main.py (fastapi), which the host Python does not have, so they run inside the
# invest-service image (no network, data read-only, 1 CPU, 3 GB). Falls back to the host Python when fastapi is installed there.
IV="$REPO/services/invest-service"
IMAGE="${INVEST_IMAGE:-stockky-v2-invest-service}"
if python3 -c "import fastapi" 2>/dev/null; then
  run_py() { (cd "$IV" && nice python3 "$@"); }
  EODDIR="$DAILY"; BTX="$HERE/bt_exp.py"; BTX_RUN() { (cd "$IV" && cp "$BTX" bt_exp.py && PYTHONPATH=. python3 bt_exp.py "$EODDIR"; rm -f bt_exp.py); }
else
  command -v docker >/dev/null || { echo "need docker or a Python with fastapi for the Invest replays"; exit 1; }
  D="docker run --rm --network none --cpus 1 --memory 3g -v $DAILY:/eod:ro -v $OUT:/out"
  run_py() { $D --entrypoint python "$IMAGE" "$@"; }
  BTX_RUN() { $D -v "$HERE/bt_exp.py":/app/bt_exp.py:ro -e BUY_AT -e GAP --entrypoint python "$IMAGE" bt_exp.py /eod; }
  EODDIR=/eod
  TR=/out/base_trades.csv
fi
TR="${TR:-$OUT/base_trades.csv}"
run_py backtest.py "$EODDIR" --trades "$TR" | tee "$OUT/4_invest_base.txt"
run_py backtest.py "$EODDIR" --buy-every 10 | tee "$OUT/4_invest_every10.txt"
run_py backtest.py "$EODDIR" --capital 1000000 | tee "$OUT/4_invest_10lakh.txt"
BUY_AT=close BTX_RUN | tee "$OUT/4_invest_buy_at_close.txt"
BUY_AT=gapclose GAP=0.01 BTX_RUN | tee "$OUT/4_invest_gap_defer.txt"
# after-tax view from the baseline: the three final values are on the 'Final value' line (Rules, Never sell, NIFTYBEES)
read -r R N B < <(awk '/^Final value/ {gsub(",",""); print $3, $4, $5}' "$OUT/4_invest_base.txt")
echo
echo "=== after-tax view of the baseline ==="
python3 "$HERE/sim_tax.py" "$OUT/base_trades.csv" 100000 "$R" "$N" "$B" | tee "$OUT/5_tax.txt"
echo "All results are in $OUT"
