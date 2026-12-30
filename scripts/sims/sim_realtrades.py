"""Step 4: what the real-trade ledger says. Usage: python3 sim_realtrades.py rt_records_120d.json"""
import json, sys, numpy as np, pandas as pd
r = pd.DataFrame(json.load(open(sys.argv[1]))['records'])
r = r[r['mode'] == 'REAL']
print("records", len(r), "| gross Rs %.0f  charges Rs %.0f  net Rs %.0f | win %.1f%%" % (r.gross_pnl.sum(), r.charges.sum(), r.net_pnl.sum(), 100 * (r.net_pnl > 0).mean()))
r['notional'] = r.entry_price * r.quantity
print("average notional Rs %.0f" % r.notional.mean())
for k, g in r.groupby('hold_bucket'):
    n = g.notional.sum()
    print(f"{k:10s} n={len(g):3d} gross {100*g.gross_pnl.sum()/n:+.2f}% of notional, charges {100*g.charges.sum()/n:.2f}%, net {100*g.net_pnl.sum()/n:+.2f}%, win {100*(g.net_pnl>0).mean():.0f}%")
s = r[r.hold_bucket == 'same_day']
w = s[s.return_pct > 0].return_pct.mean(); l = s[s.return_pct <= 0].return_pct.mean()
print("same-day avg win %.2f%% avg loss %.2f%% -> break-even win rate %.0f%%" % (w, l, 100 * -l / (w - l)))
from scipy.stats import spearmanr
for col in ('conviction', 'entry_slippage_pct'):
    x = r[[col, 'return_pct']].dropna()
    print(f"spearman({col}, return) = {spearmanr(x[col], x.return_pct)[0]:+.2f} (n={len(x)})")
hi = r[r.entry_slippage_pct > 0.12].return_pct.mean(); lo = r[r.entry_slippage_pct <= 0.12].return_pct.mean()
print("entries with slippage >0.12%%: avg return %+.2f%% | others %+.2f%%" % (hi, lo))
print(r.groupby('exit_reason').net_pnl.agg(['count', 'sum']).sort_values('sum').head(8).round(0).to_string())
