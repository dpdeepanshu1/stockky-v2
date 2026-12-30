"""Step 6: after-tax view of an Invest Guide replay. Usage: python3 sim_tax.py trades.csv START_CAPITAL FINAL_RULES [FINAL_NEVERSELL FINAL_NIFTYBEES]"""
import pandas as pd, sys
t = pd.read_csv(sys.argv[1], parse_dates=['date']); s = t[t.side == 'SELL'].copy()
start = float(sys.argv[2]); fr = float(sys.argv[3])
s['fy'] = s.date.apply(lambda d: d.year if d.month >= 4 else d.year - 1); s['longterm'] = s.days >= 365
tax = 0
for fy, g in s.groupby('fy'):
    st = g[~g.longterm].pnl.sum(); lt = g[g.longterm].pnl.sum()
    if st < 0 < lt: lt += st; st = 0
    elif lt < 0 < st: st += lt; lt = 0
    tx = (0.20 * max(0, st) + 0.125 * max(0, lt - 125000)) * 1.04; tax += tx
    print(f"FY{fy}: short-term {st:9.0f} long-term {lt:9.0f} tax {tx:8.0f}")
yrs = (s.date.max() - t.date.min()).days / 365.25
cg = lambda x: 100 * ((x / start) ** (1 / yrs) - 1)
ltx = lambda f: 0.125 * 1.04 * max(0, f - start - 125000)
print(f"\nrealised pnl {s.pnl.sum():.0f}, total tax {tax:.0f}")
print(f"Rules: pre-tax {cg(fr):.1f}%  after-tax {cg(fr-tax):.1f}%")
for lab, v in zip(("Never-sell", "NIFTYBEES"), sys.argv[4:6]):
    v = float(v); print(f"{lab}: pre-tax {cg(v):.1f}%  after-tax {cg(v-ltx(v)):.1f}%")
