"""Rebuild universe.json (500 most traded NSE stocks, 60 day median turnover):
python make_universe.py /path/to/eod2_data/daily ../position-stocks-service/feed/sector_map.py
Data: github.com/BennyThadikaran/eod2_data. Re-run every few months."""
import ast, csv, json, os, sys

folder, sector_file = sys.argv[1:3]

def rows(name):
    with open(os.path.join(folder, name), newline="") as fh:
        return [r for r in csv.DictReader(fh) if r["Date"] >= "2025-06-01"]

last = rows("nifty 500.csv")[-1]["Date"]
ranked = []
for n in os.listdir(folder):
    s = n[:-4]
    if not n.endswith(".csv") or " " in s or s.endswith("_sme") or any(x in s for x in ("bees", "etf", "liquid", "gold", "silver")):
        continue
    r = rows(n)
    if len(r) < 200 or r[-1]["Date"] != last or float(r[-1]["Close"]) < 20:
        continue
    ranked.append((sorted(float(x["Close"]) * float(x["Volume"] or 0) for x in r[-60:])[30], s.upper()))
sectors = {}
for node in ast.walk(ast.parse(open(sector_file).read())):
    target = getattr(node, "target", None) or (getattr(node, "targets", None) or [None])[0]
    if getattr(target, "id", "") == "_SECTORS":
        sectors = {s: k for k, v in ast.literal_eval(node.value).items() for s in v.split()}
top = [s for _, s in sorted(ranked, reverse=True)[:500]]
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "universe.json"), "w") as fh:
    json.dump({"date": last, "stocks": {s: sectors.get(s, "Other") for s in top}}, fh)
print(last, len(top), sum(s in sectors for s in top))
