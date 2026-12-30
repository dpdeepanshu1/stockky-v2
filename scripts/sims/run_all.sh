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
# Invest Guide replays (repo's own backtest.py; bt_exp.py is a copy with BUY_AT=close|gapclose switch)
IV="$REPO/services/invest-service"
cd "$IV"
nice python3 backtest.py "$DAILY" --trades "$OUT/base_trades.csv" | tee "$OUT/4_invest_base.txt"
nice python3 backtest.py "$DAILY" --buy-every 10 | tee "$OUT/4_invest_every10.txt"
nice python3 backtest.py "$DAILY" --capital 1000000 | tee "$OUT/4_invest_10lakh.txt"
cp "$HERE/bt_exp.py" "$IV/bt_exp.py"
BUY_AT=close PYTHONPATH=. nice python3 bt_exp.py "$DAILY" | tee "$OUT/4_invest_buy_at_close.txt"
BUY_AT=gapclose GAP=0.01 PYTHONPATH=. nice python3 bt_exp.py "$DAILY" | tee "$OUT/4_invest_gap_defer.txt"
rm -f "$IV/bt_exp.py"
echo "Tax step: read the 'Rules' final value from 4_invest_base.txt, then run:"
echo "  python3 $HERE/sim_tax.py $OUT/base_trades.csv 100000 <RULES_FINAL> <NEVERSELL_FINAL> <NIFTYBEES_FINAL>"
echo "All results are in $OUT"
