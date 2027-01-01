Read-only simulation suite (Round 744). Nothing here touches the live database, containers or orders.
Run after market hours (CPU heavy, ~15 min):   bash scripts/sims/run_all.sh ~/stockky-v2 2>&1 | tee ~/sim_run.log   (the Invest replays run inside the invest-service image; the after-tax step runs by itself)
Steps: sim_load (build tables from eod2_data) -> sim_intraday (gap buckets, gap-fade cost, short signals with bootstrap, swing reversal)
-> sim_momentum (monthly momentum, filter, leverage, liquidity/cost stress) -> sim_realtrades (rt_records_120d.json audit)
-> Invest Guide replays (backtest.py: base, every 10 days, Rs 10 lakh; bt_exp.py: buy at close / defer buys on a gap) -> sim_tax (after-tax view).
Limits: the data has only symbols listed today (survivorship), no dividends; results are history, not a forecast.
bt_exp.py is a copy of services/invest-service/backtest.py with a BUY_AT=close|gapclose switch (experiment only, copied in and removed by run_all.sh).
