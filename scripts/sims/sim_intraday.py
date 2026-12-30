"""Step 2: intraday / next-day effects on liquid NSE stocks. Usage: python3 sim_load.py ... then python3 sim_intraday.py WORK_DIR"""
import pandas as pd, numpy as np, sys, warnings
warnings.filterwarnings('ignore')
W = sys.argv[1].rstrip('/') + '/'
d = pd.read_pickle(W + 'all.pkl').sort_values(['sym', 'Date']).reset_index(drop=True)
d['yr'] = d.Date.dt.year
print("=== 1. Open->close by opening-gap bucket (liquid: turnover>2cr, price>20, no split artefacts) ===")
a = d[(d.tv20 > 2e7) & (d.Close > 20) & d.gap.notna() & (d.gap.abs() < 0.2) & (d.oc.abs() < 0.25)].copy()
print("stock-days", len(a), "| mean open->close %.3f%% | close->open %.3f%%" % (100 * a.oc.mean(), 100 * a.co.mean()))
a['gb'] = pd.cut(a.gap, [-.2, -.04, -.02, -.01, -.003, .003, .01, .02, .04, .2])
t = a.groupby('gb', observed=True).agg(n=('oc', 'size'), oc_mean=('oc', 'mean'), up=('oc', lambda x: (x > 0).mean()))
t['oc_mean'] *= 100; t['up'] *= 100
print(t.round(3).to_string())
print("\n=== 2. Gap-fade net of cost (short gap>=+2%, long gap<=-2%), by turnover tier ===")
for tier in (1e8, 5e8, 2e9):
    s = a[a.tv20 >= tier]
    up = s[s.gap >= .02]; dn = s[s.gap <= -.02]
    for cost in (.004, .006, .008):
        r = np.concatenate([-up.oc.values, dn.oc.values])
        print(f"turnover>={tier/1e7:.0f}cr cost {cost*100:.1f}%: n={len(r)} gross {r.mean()*100:+.2f}% net {(r.mean()-cost)*100:+.2f}%")
print("\n=== 3. Previous-day signals, short next open->close (EQ, price>20, bootstrap by day) ===")
g = d.groupby('sym')
d['pos'] = (g.Close.shift(1) - g.Low.shift(1)) / (g.High.shift(1) - g.Low.shift(1))
d['pret'] = g.Close.shift(1) / g.Close.shift(2) - 1
b = d.dropna(subset=['pos', 'pret', 'oc'])
b = b[(b.Series == 'EQ') & (b.Open > 20) & (b.oc.abs() < 0.2)]
rng = np.random.default_rng(1)
def run(name, m, thr):
    s = b[m & (b.tv20 >= thr)]
    if len(s) < 100: print(name, "too few"); return
    r = -s.oc.values
    days = [x.values for _, x in (-s.oc).groupby(s.Date)]
    bs = [np.concatenate([days[i] for i in rng.choice(len(days), len(days))]).mean() for _ in range(500)]
    tr, te = s[s.yr <= 2021], s[s.yr >= 2022]
    print(f"{name} turnover>={thr/1e7:.0f}cr n={len(s)} gross {r.mean()*100:+.2f}% win {np.mean(r>0)*100:.0f}% CI95low {np.percentile(bs,2.5)*100:+.2f}% | 2016-21 {-tr.oc.mean()*100:+.2f}% 2022-26 {-te.oc.mean()*100:+.2f}% | net@0.3% {(r.mean()-.003)*100:+.2f}% net@0.5% {(r.mean()-.005)*100:+.2f}%")
for thr in (1e8, 5e8, 2e9):
    run('A: prev day up>=3%, closed bottom 30% of range', (b.pret >= .03) & (b.pos <= .3), thr)
    run('B: prev day down>=3%, closed top 30% of range ', (b.pret <= -.03) & (b.pos >= .7), thr)
print("\n=== 4. Swing reversal: buy after a 3-day drop >=6%, hold N days, cost 0.35% ===")
d['r3'] = d.Close / g.Close.shift(3) - 1
for hold in (1, 3, 5):
    d['fw'] = g.Close.shift(-hold) / d.Open.shift(-1) - 1
    s = d[(d.r3 <= -.06) & (d.tv20 > 1e8) & (d.Series == 'EQ') & d.fw.notna() & (d.fw.abs() < .5)]
    tr, te = s[s.yr <= 2021], s[s.yr >= 2022]
    print(f"hold {hold}d: n={len(s)} gross {s.fw.mean()*100:+.2f}% net {(s.fw.mean()-.0035)*100:+.2f}% | 2016-21 net {(tr.fw.mean()-.0035)*100:+.2f}% 2022-26 net {(te.fw.mean()-.0035)*100:+.2f}%")
