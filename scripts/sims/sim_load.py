"""Step 1: build the working tables from eod2_data/daily. Usage: python3 sim_load.py DAILY_DIR WORK_DIR"""
import pandas as pd, numpy as np, glob, os, sys
D, W = sys.argv[1].rstrip('/') + '/', sys.argv[2].rstrip('/') + '/'
os.makedirs(W, exist_ok=True)
frames = []
for f in glob.glob(D + '*.csv'):
    s = os.path.basename(f)[:-4]
    if 'nifty' in s or s.endswith('bees') or s.endswith('etf') or ' ' in s: continue
    try:
        df = pd.read_csv(f, usecols=['Date','Open','High','Low','Close','Volume','Series'], parse_dates=['Date'])
    except Exception:
        continue
    df = df[df.Date >= '2015-06-01']
    if len(df) < 300: continue
    df['sym'] = s
    frames.append(df)
a = pd.concat(frames, ignore_index=True)
a = a[a.Series.isin(['EQ', 'BE', 'BZ']) | a.Series.isna()].sort_values(['sym', 'Date'])
g = a.groupby('sym')
a['pc'] = g.Close.shift(1)
a['gap'] = a.Open / a.pc - 1
a['oc'] = a.Close / a.Open - 1
a['co'] = a.Open / a.pc - 1
a['tv'] = a.Close * a.Volume
a['tv20'] = g.tv.transform(lambda x: x.rolling(20).mean().shift(1))
a = a[a.Date >= '2016-01-01']
a.to_pickle(W + 'all.pkl')
e = a[a.Series == 'EQ']
for name, col in (('C', 'Close'), ('O', 'Open'), ('TV', 'tv20')):
    e.pivot_table(index='Date', columns='sym', values=col).sort_index().to_pickle(W + name + '.pkl')
print('rows', a.shape, 'symbols', a.sym.nunique(), a.Date.min().date(), a.Date.max().date())
