import csv, os, random, sys, tempfile
from datetime import date, timedelta
import pytest
os.environ.setdefault("INVEST_DATA_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main
_data_dir = os.environ["INVEST_DATA_DIR"]
import backtest
os.environ["INVEST_DATA_DIR"] = _data_dir

DAYS = [d for d in (date(2021, 1, 1) + timedelta(days=i) for i in range(1000)) if d.weekday() < 5]

def write(folder, symbol, days, seed, start=200.0):
    """A random walk with up and down phases, in eod2 format."""
    rng, price, drift = random.Random(seed), start, .002
    with open(os.path.join(folder, symbol.lower() + ".csv"), "w", newline="") as fh:
        out = csv.writer(fh)
        out.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for i, d in enumerate(days):
            if i % 90 == 0:
                drift = rng.choice((.004, .002, -.003))
            opened = price * (1 + rng.gauss(0, .004))
            price *= 1 + drift + rng.gauss(0, .015)
            out.writerow([d, round(opened, 2), round(max(opened, price) * 1.01, 2), round(min(opened, price) * .99, 2), round(price, 2), 100000 + seed])

@pytest.fixture(scope="module")
def data():
    folder = tempfile.mkdtemp()
    for i in range(30):
        write(folder, f"STK{i}", DAYS, i)
    write(folder, "NIFTYBEES", DAYS, 101)
    write(folder, "GOLDBEES", DAYS, 102, 60)
    write(folder, "LATE", DAYS[400:], 103)
    write(folder, "LIQUIDBEES", DAYS, 104)
    return backtest.read_folder(folder, DAYS[0].toordinal())

def go(data, end=DAYS[-1], **options):
    return backtest.run(data, DAYS[260].toordinal(), end.toordinal(), **options)

def test_universe_is_point_in_time(data):
    assert "LIQUIDBEES" not in data
    assert "LATE" not in backtest.top_stocks(data, DAYS[500].toordinal())  # not yet 200 bars of history
    assert "LATE" in backtest.top_stocks(data, DAYS[650].toordinal())

def test_no_look_ahead(data):
    """Removing the future must not change anything that happened before it."""
    cut = DAYS[500]
    short, full = go(data, cut), go(data)
    assert short["trades"] and short["trades"] == [t for t in full["trades"] if t["date"] <= cut.toordinal()]
    assert short["equity"] == full["equity"][:len(short["equity"])]

def test_fills_at_next_open_and_money_adds_up(data):
    r = go(data, capital=200000)
    sold = [t for t in r["trades"] if t["side"] == "SELL"]
    assert sold and r["trades"]
    for t in r["trades"]:
        s = data[t["symbol"]]
        slip = 1.001 if t["side"] == "BUY" else .999
        assert t["price"] == pytest.approx(s.o[s.on(t["date"])] * slip)
    cash = 200000
    for t in r["trades"]:
        cash += (-1 if t["side"] == "BUY" else 1) * t["qty"] * t["price"] - t["fee"]
        assert cash >= -.01
    last, value, left = r["equity"][-1]
    assert left == pytest.approx(cash)
    assert value == pytest.approx(cash + sum(h["qty"] * data[s].c[data[s].upto(last)] for s, h in r["held"].items()))

def test_never_sell_variant_and_app_functions_restored(data):
    before = main.load, main.ranked, main.returns, main.today
    r = go(data, exits=False)
    assert r["trades"] and all(t["side"] == "BUY" for t in r["trades"])
    assert (main.load, main.ranked, main.returns, main.today) == before

def test_report_from_command_line(data, capsys, tmp_path):
    for symbol, s in data.items():
        with open(tmp_path / (symbol.lower() + ".csv"), "w", newline="") as fh:
            out = csv.writer(fh)
            out.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
            out.writerows([date.fromordinal(d), *values] for d, *values in zip(s.days, s.o, s.h, s.l, s.c, s.v))
    backtest.cli([str(tmp_path), "--start", str(DAYS[260]), "--trades", str(tmp_path / "t.out"), "--set", "max_corr_pct=80"])
    text = capsys.readouterr().out
    assert "Never sell" in text and "NIFTYBEES" in text and "Exit reason" in text and (tmp_path / "t.out").stat().st_size > 100
    with pytest.raises(SystemExit):
        backtest.cli([str(tmp_path), "--set", "galat=1"])
