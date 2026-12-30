"""Replay the Invest Guide rules on past daily data. Read only: it never touches the live database.

    python backtest.py /path/to/eod2_data/daily            (data: github.com/BennyThadikaran/eod2_data)

What is replayed, with the app's own functions: scoring (with 12-month strength against NIFTYBEES) and buy range (score_series), portfolio plan with
ETF share, caps, weak-market rule and correlation check (plan), stop moves (update_levels), exits and the
2-week rule (exit_signal). Signals use the day's close; orders fill at the NEXT day's open.

What is NOT replayed: fundamentals and news (no history for them), so the score is trend + risk only and the
"fundamentals unknown" cap is off. SWITCH is a sell, the next buy day re-invests. HOLD / ADD is never acted on.
Dividends and tax are left out, idle cash earns nothing.

Bias: the data set has very few delisted companies, so results look better than they would have been."""
import argparse, array, bisect, csv, os, sys, tempfile
from datetime import date, datetime

os.environ["INVEST_DATA_DIR"] = tempfile.mkdtemp()  # set before main opens its database
import main

ETFS = ("NIFTYBEES", "GOLDBEES")
NOT_STOCKS = ("bees", "etf", "liquid", "gold", "silver")  # same filter as make_universe.py
UNIVERSE_SIZE, SHORTLIST_SIZE, UNIVERSE_EVERY, BARS = 500, 60, 63, 252


class Series:
    def __init__(self):
        self.days = array.array("i")
        self.o, self.h, self.l, self.c, self.v = (array.array("f") for _ in range(5))  # float32: fits a small VM

    def upto(self, day):
        """Index of the last bar on or before `day`, else -1."""
        return bisect.bisect_right(self.days, day) - 1

    def on(self, day):
        i = self.upto(day)
        return i if i >= 0 and self.days[i] == day else None


def read_series(path, since):
    s = Series()
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh):
            try:
                day = date.fromisoformat(r["Date"][:10]).toordinal()
                o, h, low, c = (float(r[k]) for k in ("Open", "High", "Low", "Close"))
                v = float(r.get("Volume") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if day >= since and min(o, h, low, c) > 0:
                for column, value in zip((s.days, s.o, s.h, s.l, s.c, s.v), (day, o, h, low, c, v)):
                    column.append(value)
    return s


def read_folder(folder, since):
    data = {}
    for name in sorted(os.listdir(folder)):
        stem = name[:-4]
        if not name.endswith(".csv") or " " in stem or stem.endswith("_sme"):
            continue
        symbol = stem.upper()
        if symbol not in ETFS and any(x in stem for x in NOT_STOCKS):
            continue
        s = read_series(os.path.join(folder, name), since)
        if s.days:
            data[symbol] = s
    return data


def top_stocks(data, day):
    """The most traded stocks as known on `day` (60 day median turnover), not today's list."""
    ranked = []
    for symbol, s in data.items():
        i = s.upto(day)
        if symbol in ETFS or i < 199 or day - s.days[i] > 7 or s.c[i] < 20:
            continue
        ranked.append((sorted(s.c[j] * s.v[j] for j in range(i - 59, i + 1))[30], symbol))
    return [symbol for _, symbol in sorted(ranked, reverse=True)[:UNIVERSE_SIZE]]


def market_return(data, day):
    s = data.get("NIFTYBEES")
    i = s.upto(day) if s else -1
    return main.year_return(s.c[max(0, i - main.YEAR):i + 1]) if i >= 0 else None


def score(data, symbol, day):
    s = data.get(symbol)
    i = s.upto(day) if s else -1
    if i < 199:
        return None
    lo = max(0, i + 1 - BARS)
    return main.score_series(symbol, s.c[lo:i + 1].tolist(), s.h[lo:i + 1].tolist(), s.l[lo:i + 1].tolist(), "mid", cap_unknown=False,
                             volumes=s.v[lo:i + 1].tolist(), market=None if symbol in ETFS else market_return(data, day))


def moves(data, symbol, day):
    s = data.get(symbol)
    if not s:
        return {}
    i = s.upto(day)
    return main.daily_moves([{"date": s.days[j], "close": s.c[j]} for j in range(max(0, i - main.CORR_DAYS), i + 1)])


def run(data, start, end, capital=100000, buy_every=5, slippage=0.001, with_core=False, exits=True, settings=None):
    """Returns {"equity": [(day, value, cash)], "trades": [...], "held": {...}, "skipped": n}."""
    calendar = [d for d in data["NIFTYBEES"].days if start <= d <= end]
    cash, held, sells, buys, trades, equity, skipped = float(capital), {}, {}, [], [], [], 0
    today, returns_today, universe = 0, {}, []

    def returns(symbol):
        if symbol not in returns_today:
            returns_today[symbol] = moves(data, symbol, today)
        return returns_today[symbol]

    state = {"holdings": held, "settings": settings or {}, "ledger": []}
    saved = main.load, main.ranked, main.returns, main.today
    main.load, main.returns = lambda key, default: state.get(key, default), returns
    main.today = lambda: date.fromordinal(today)
    try:
        for n, today in enumerate(calendar):
            returns_today.clear()

            # 1. yesterday's decisions fill at today's open: sells first
            for symbol, (qty, reason) in list(sells.items()):
                s, h = data[symbol], held[symbol]
                i = s.on(today)
                if i is None:
                    if today - s.days[s.upto(today)] <= 10:
                        continue  # no trade today, try again
                    price = s.c[s.upto(today)]  # data stopped: get out at the last price
                else:
                    price = s.o[i] * (1 - slippage)
                charge = main.fee("SELL", qty * price)
                pnl = qty * (price - h["avg"]) - charge
                cash += qty * price - charge
                trades.append({"date": today, "symbol": symbol, "side": "SELL", "qty": qty, "price": price, "fee": charge, "reason": reason,
                               "pnl": pnl, "ret": pnl / (qty * h["avg"]), "days": today - h["since"]})
                main.after_target_sale(h, price)
                h["qty"] -= qty
                if not h["qty"]:
                    del held[symbol]
                del sells[symbol]
            for row, qty in buys:
                symbol = row["symbol"]
                i = data[symbol].on(today)
                if i is None:
                    skipped += 1
                    continue
                _m = os.environ.get("BUY_AT", "open"); _o, _c = data[symbol].o[i], data[symbol].c[i]
                _pc = data[symbol].c[data[symbol].upto(today - 1)] if data[symbol].upto(today - 1) >= 0 else _o
                _gap = _o / _pc - 1 if _pc else 0.0
                _base = _c if (_m == "close" or (_m == "gapclose" and _gap >= float(os.environ.get("GAP", "0.01")))) else _o
                price = _base * (1 + slippage)
                # opened above the buy range or below the stop: the user would not buy
                if symbol not in ETFS and (price > row["buy_high"] * 1.005 or price <= row["stop"]):
                    skipped += 1
                    continue
                qty = min(qty, int(cash // price))
                while qty and qty * price + main.fee("BUY", qty * price) > cash:
                    qty -= 1
                if not qty:
                    skipped += 1
                    continue
                charge = main.fee("BUY", qty * price)
                cash -= qty * price + charge
                h = held.get(symbol) or {"qty": 0, "avg": 0, "since": today, **main.start_levels(row, price, "mid")}
                h["avg"] = (h["avg"] * h["qty"] + price * qty) / (h["qty"] + qty)
                h["qty"] += qty
                held[symbol] = h
                filled = datetime.combine(date.fromordinal(today), datetime.min.time(), main.IST).timestamp()
                state["ledger"].append({"ts": filled, "side": "BUY", "qty": qty, "price": price})
                trades.append({"date": today, "symbol": symbol, "side": "BUY", "qty": qty, "price": price, "fee": charge, "reason": "PLAN"})
            buys = []

            # 2. review at the close
            week = "{}-{:02d}".format(*date.fromordinal(today).isocalendar()[:2])
            for symbol, h in held.items():
                if not exits or symbol in sells or data[symbol].on(today) is None:
                    continue
                price = data[symbol].c[data[symbol].on(today)]
                a = score(data, symbol, today)
                main.update_levels(h, price)
                signal = main.exit_signal(symbol, h, price, a["score"] if a else None, week)
                if signal == "STOP":
                    sells[symbol] = (h["qty"], "STOP (profit protected)" if h["stop"] >= h["avg"] else "STOP (loss)")
                elif signal == "TARGET":
                    sells[symbol] = (max(1, h["qty"] // 2), "TARGET (book half)")
                elif signal == "WEAK_CONFIRMED":
                    sells[symbol] = (h["qty"], "WEAK 2 weeks")

            # 3. put spare cash to work
            if n % UNIVERSE_EVERY == 0:
                universe = top_stocks(data, today)
            if n % buy_every == 0 and cash >= 1500:
                state["sector_stats"] = None
                seen = [a for a in (score(data, symbol, today) for symbol in universe) if a]
                stats = state["sector_stats"] = main.sector_table(seen) if main.cfg()["sector_rules"] else None
                found = [(main.shortlist_key(a, stats), a["symbol"]) for a in seen if not a["weak"]]
                core = [s for s in main.CORE if s not in ETFS] if with_core else []
                state["shortlist"] = {"count": sum(1 for x in universe if x in data), "up": len(found)}  # the score needed follows breadth, as in the app
                symbols = dict.fromkeys(list(ETFS) + core + list(held) + [s for _, s in sorted(found, reverse=True)[:SHORTLIST_SIZE]])
                rows = [a for a in (score(data, s, today) for s in symbols if s in data and today - data[s].days[data[s].upto(today)] <= 7) if a]
                rows.sort(key=lambda r: -r["score"])
                main.ranked = lambda horizon: rows
                buys = [(p, p["qty"]) for p in main.plan(cash, "mid")["positions"]]

            value = cash + sum(h["qty"] * data[s].c[data[s].upto(today)] for s, h in held.items())
            equity.append((today, value, cash))
    finally:
        main.load, main.ranked, main.returns, main.today = saved
    return {"equity": equity, "trades": trades, "held": held, "skipped": skipped}


def performance(points, start_value):
    """points: [(day, value)]. Total, yearly (CAGR), worst fall and each calendar year."""
    peak, worst, years, previous = start_value, 0, {}, start_value
    for day, value in points:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
        year = date.fromordinal(day).year
        years.setdefault(year, [previous, value])[1] = value
        previous = value
    span = max(points[-1][0] - points[0][0], 1) / 365.25
    final = points[-1][1]
    return {"final": final, "total": final / start_value - 1, "cagr": (final / start_value) ** (1 / span) - 1, "drawdown": worst,
            "years": {y: b / a - 1 for y, (a, b) in years.items()}}


def buy_and_hold(series, days, capital):
    first = series.c[series.upto(days[0])]
    return [(d, capital * series.c[series.upto(d)] / first) for d in days]


def report(results, benchmarks, capital, start_day, end_day):
    columns = {name: performance([(d, v) for d, v, _ in r["equity"]], capital) for name, r in results.items()}
    columns.update({name: performance(points, capital) for name, points in benchmarks.items()})
    print(f"\n{date.fromordinal(start_day)} to {date.fromordinal(end_day)}, starting Rs {capital:,.0f}\n")
    print(f"{'':18}" + "".join(f"{n:>16}" for n in columns))
    print(f"{'Final value':18}" + "".join(f"{c['final']:>16,.0f}" for c in columns.values()))
    for label, key in (("Per year (CAGR)", "cagr"), ("Worst fall", "drawdown")):
        print(f"{label:18}" + "".join(f"{c[key]:>16.1%}" for c in columns.values()))
    print("\nYear by year")
    for year in sorted(next(iter(columns.values()))["years"]):
        print(f"{year:<18}" + "".join(f"{c['years'].get(year, 0):>16.1%}" for c in columns.values()))

    main_run = results["Rules"]
    sold = [t for t in main_run["trades"] if t["side"] == "SELL"]
    print(f"\nRules: {len(main_run['trades']) - len(sold)} buys, {len(sold)} sells, {main_run['skipped']} buys skipped at the open, "
          f"charges Rs {sum(t['fee'] for t in main_run['trades']):,.0f}, "
          f"average cash {sum(c / v for _, v, c in main_run['equity']) / len(main_run['equity']):.0%}, {len(main_run['held'])} still held")
    print(f"\n{'Exit reason':26}{'count':>7}{'profitable':>12}{'avg return':>12}{'avg days':>10}")
    for reason in sorted({t["reason"] for t in sold}) + (["ALL"] if sold else []):
        group = [t for t in sold if reason in ("ALL", t["reason"])]
        print(f"{reason:26}{len(group):>7}{sum(t['pnl'] > 0 for t in group) / len(group):>12.0%}"
              f"{sum(t['ret'] for t in group) / len(group):>12.1%}{sum(t['days'] for t in group) / len(group):>10.0f}")
    odd = [t for t in sold if t["ret"] < -0.35]
    if odd:
        print("\nLost more than 35% in one position (check for a demerger or unadjusted split): "
              + ", ".join(f"{t['symbol']} {date.fromordinal(t['date'])} {t['ret']:.0%}" for t in odd[:10]))
    print("\nLimits: no fundamentals or news in the score; few delisted companies in the data (results look better than real);\n"
          "no dividends or tax; idle cash earns nothing. Past results do not promise future returns.")


def cli(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("folder", help="eod2_data/daily")
    p.add_argument("--start", default="2016-01-01")
    p.add_argument("--end", default="2099-12-31")
    p.add_argument("--capital", type=float, default=100000)
    p.add_argument("--buy-every", type=int, default=5, help="trading days between buying rounds (5 = weekly)")
    p.add_argument("--slippage", type=float, default=0.001, help="0.001 = 0.1%% on every fill")
    p.add_argument("--with-core", action="store_true", help="add the hand-picked stocks too (chosen with hindsight)")
    p.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="a setting, e.g. max_corr_pct=80")
    p.add_argument("--trades", metavar="FILE", help="write every trade to a CSV")
    a = p.parse_args(argv)
    settings = {}
    for item in a.set:
        key, _, value = item.partition("=")
        if key not in main.cfg() or key == "slots":
            p.error(f"unknown setting {key}")
        settings[key] = float(value)
    start, end = date.fromisoformat(a.start).toordinal(), date.fromisoformat(a.end).toordinal()
    print("Reading data...", file=sys.stderr)
    data = read_folder(a.folder, start - 500)
    if "NIFTYBEES" not in data or not any(start <= d <= end for d in data["NIFTYBEES"].days):
        p.error("niftybees.csv with data in this period is needed")
    options = dict(capital=a.capital, buy_every=max(1, a.buy_every), slippage=a.slippage, with_core=a.with_core, settings=settings)
    results = {}
    for name, exits in (("Rules", True), ("Never sell", False)):
        print(f"Running: {name}...", file=sys.stderr)
        results[name] = run(data, start, end, exits=exits, **options)
    days = [d for d, _, _ in results["Rules"]["equity"]]
    benchmarks = {"NIFTYBEES": buy_and_hold(data["NIFTYBEES"], days, a.capital)}
    index_file = os.path.join(a.folder, "nifty 500.csv")
    if os.path.exists(index_file):
        index = read_series(index_file, start - 30)
        if index.days and index.upto(days[0]) >= 0:
            benchmarks["Nifty 500"] = buy_and_hold(index, days, a.capital)
    report(results, benchmarks, a.capital, days[0], days[-1])
    if a.trades:
        with open(a.trades, "w", newline="") as fh:
            out = csv.DictWriter(fh, ["date", "symbol", "side", "qty", "price", "fee", "reason", "pnl", "ret", "days"])
            out.writeheader()
            out.writerows({**t, "date": date.fromordinal(t["date"])} for t in results["Rules"]["trades"])


if __name__ == "__main__":
    cli()
