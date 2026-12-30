"""Step 3: higher-risk portfolio ideas (monthly momentum etc.). Usage: python3 sim_momentum.py WORK_DIR DAILY_DIR
Survivorship bias: only symbols that exist today are in the data, so momentum looks better than it was."""
import pandas as pd, numpy as np, sys, warnings
warnings.filterwarnings('ignore')
W = sys.argv[1].rstrip('/') + '/'; DD = sys.argv[2].rstrip('/') + '/'
C = pd.read_pickle(W + 'C.pkl'); TV = pd.read_pickle(W + 'TV.pkl')
R = C.pct_change().clip(-0.4, 0.4)
IDX = pd.read_csv(DD + 'nifty 500.csv', parse_dates=['Date']).set_index('Date').Close.reindex(C.index).ffill()
regime = IDX > IDX.rolling(200).mean()
def stats(r, name):
    r = r.dropna(); eq = (1 + r).cumprod(); yrs = len(r) / 250
    sub = lambda a, b: (lambda x: (1 + x).prod() ** (250 / len(x)) - 1)(r[(r.index.year >= a) & (r.index.year <= b)])
    print(f"{name:46s} CAGR {(eq.iloc[-1]**(1/yrs)-1)*100:5.1f}% maxDD {((eq/eq.cummax()-1).min())*100:6.1f}% Sharpe {r.mean()/r.std()*np.sqrt(250):4.2f} | 16-21 {sub(2016,2021)*100:5.1f}% 22-26 {sub(2022,2026)*100:5.1f}%")
def port(score, N, hold, filt=None, cost=0.0035, lev=1.0, cash_r=0.065 / 250, tvmin=2e8):
    dates = C.index; W_ = {}
    for i in range(260, len(dates) - 2, hold):
        sel = score.iloc[i].where(TV.iloc[i] >= tvmin).dropna().nlargest(N).index
        nw = pd.Series(0.0, index=C.columns)
        if (filt is None or bool(filt.iloc[i])) and len(sel): nw[sel] = 1.0 / N
        W_[i + 1] = nw
    pos = pd.Series(0.0, index=C.columns); out = {}
    for i in range(260, len(dates) - 1):
        t = 0
        if i in W_: t = (W_[i] - pos).abs().sum(); pos = W_[i]
        day = (C.iloc[i + 1] / C.iloc[i] - 1).clip(-0.4, 0.4).fillna(0)
        out[dates[i + 1]] = (pos * day).sum() * lev + (1 - pos.sum() * lev) * cash_r - t * cost * lev
    return pd.Series(out)
mom12 = C.shift(21) / C.shift(252) - 1; mom6 = C / C.shift(126) - 1; mom3 = C / C.shift(63) - 1
hi52 = C / C.rolling(252).max(); vol = R.rolling(60).std()
stats(IDX.pct_change().loc[C.index[261]:], "Nifty500 buy&hold")
for N in (10, 20):
    stats(port(mom12, N, 21), f"mom12-1 top{N} monthly")
    stats(port(mom12, N, 21, regime), f"mom12-1 top{N} monthly +200DMA filter")
stats(port(mom6, 10, 21), "mom6 top10 monthly")
stats(port(mom6, 10, 21, regime), "mom6 top10 +filter")
stats(port(mom3, 10, 10, regime), "mom3 top10 10d +filter")
stats(port(mom6 / vol, 10, 21, regime), "mom6/vol top10 +filter")
stats(port(hi52.where(hi52 >= 0.97) * mom6, 10, 21, regime), "near-52wk-high x mom6 top10 +filter")
stats(port(mom12, 10, 21, regime, lev=1.5), "mom12-1 top10 +filter 1.5x leverage")
stats(port(mom12, 5, 21, regime), "mom12-1 top5 +filter (concentrated)")
print("-- liquidity / cost stress (the edge sits in smaller names) --")
stats(port(mom12, 10, 21, regime, tvmin=1e9), "mom12-1 top10 +filter, >100cr turnover")
stats(port(mom12, 10, 21, regime, tvmin=5e8), "mom12-1 top10 +filter, >50cr turnover")
stats(port(mom12, 10, 21, regime, tvmin=5e8, cost=0.006), "  same, cost 0.6%")
stats(port(mom12, 10, 21, regime, tvmin=5e8, lev=1.5), "  same, 1.5x leverage")
