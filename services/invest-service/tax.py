"""Capital-gains ESTIMATE from the ledger, for a resident individual, FY 2025-26 onwards. Pure functions, no I/O.

Listed equity / equity ETF: held 12 months or less 20%, more than 12 months 12.5% above Rs 1.25 lakh a year.
Gold / silver / overseas ETF: 12 months or less slab rate, more than 12 months 12.5%, no Rs 1.25 lakh exemption.
Liquid / gilt / bond ETF: slab rate whatever the holding period.
FIFO lots. Surcharge, 87A, unused basic exemption, brokerage deduction and losses of earlier years are NOT handled."""
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
FIRST_FY, EXEMPT, CESS = 2025, 125000, 1.04
OTHER_ETF = {"HDFCGOLD", "SBIGOLD", "SETFGOLD", "AXISGOLD", "KOTAKGOLD", "BSLGOLDETF", "GOLD1", "TATAGOLD", "HDFCSILVER", "SBISILVER",
             "SILVER1", "TATSILV", "MON100", "MAFANG", "MASPTOP50", "HNGSNGBEES", "MAHKTECH"}
TRADES = ("BUY", "SELL")


def kind(symbol):
    if symbol.startswith(("LIQUID", "EBBETF")) or (symbol.endswith(("BEES", "IETF")) and "GILT" in symbol):
        return "debt"
    if symbol in OTHER_ETF or (symbol.endswith(("BEES", "IETF", "ETF")) and ("GOLD" in symbol or "SILVER" in symbol)):
        return "other"
    return "equity"


def day_of(ts):
    return datetime.fromtimestamp(ts, IST).date()


def long_term(bought, sold):
    try:
        anniversary = bought.replace(year=bought.year + 1)
    except ValueError:  # 29 Feb
        anniversary = date(bought.year + 1, 2, 28)
    return sold > anniversary


def match(entries):
    """FIFO over one stock's entries. Returns (sales, intraday, open_lots); ValueError if a sale has no purchase."""
    lots, sales, intraday, group = [], [], [], []

    def flush():
        if not group:
            return
        d = day_of(group[0]["ts"])
        bq, sq = (sum(e["qty"] for e in group if e["side"] == s) for s in TRADES)
        bv, sv = (sum(e["qty"] * e["price"] for e in group if e["side"] == s) for s in TRADES)
        same = min(bq, sq)  # bought and sold the same day: intraday, not a capital gain
        if same:
            intraday.append({"date": d, "qty": same, "pnl": (sv / sq - bv / bq) * same})
        if bq > same:
            lots.append([d, bq - same, bv / bq])
        left = sq - same
        while left:
            if not lots:
                raise ValueError("sale without a purchase")
            lot = lots[0]
            q = min(left, lot[1])
            sales.append({"bought": lot[0], "sold": d, "qty": q, "buy": lot[2], "sell": sv / sq})
            lot[1] -= q; left -= q
            if not lot[1]:
                lots.pop(0)
        group.clear()

    for e in sorted(entries, key=lambda x: x["ts"]):
        if e["side"] in TRADES:
            if group and day_of(group[0]["ts"]) != day_of(e["ts"]):
                flush()
            group.append(e)
            continue
        flush()
        total = sum(lot[1] for lot in lots)
        new = int(total * e["factor"] + 1e-9)
        if e["side"] == "BONUS":  # nil cost, held from the allotment date
            if new > total:
                lots.append([day_of(e["ts"]), new - total, 0.0])
        elif lots:  # split: cost and purchase date stay with the lot
            qtys = [int(lot[1] * e["factor"] + 1e-9) for lot in lots]
            qtys[-1] += new - sum(qtys)
            lots[:] = [[lot[0], q, lot[1] * lot[2] / q] for lot, q in zip(lots, qtys) if q]
    flush()
    return sales, intraday, lots


def compute(gains, slab):
    """gains: net profit per bucket. Set-off (long-term loss only against long-term gain), then tax before cess."""
    left = dict(gains)
    stcl = -sum(min(0, left[k]) for k in ("st_eq", "st_other", "debt"))
    ltcl = -sum(min(0, left[k]) for k in ("lt_other", "lt_eq"))
    left = {k: max(0, v) for k, v in left.items()}
    for k in ("lt_other", "lt_eq"):
        used = min(ltcl, left[k]); left[k] -= used; ltcl -= used
    exempt = min(EXEMPT, left["lt_eq"])
    slices = [["st_eq", left["st_eq"], 20], ["st_other", left["st_other"], slab], ["debt", left["debt"], slab],
              ["lt_other", left["lt_other"], 12.5], ["lt_eq", left["lt_eq"] - exempt, 12.5], ["lt_eq", exempt, 0]]
    for part in sorted(slices, key=lambda p: -p[2]):  # short-term loss goes against the costliest gain first
        used = min(stcl, part[1]); part[1] -= used; stcl -= used
    tax = sum(amount * rate / 100 for _, amount, rate in slices)
    return {"tax": tax, "exemption_left": EXEMPT - slices[5][1], "carry_short": stcl, "carry_long": ltcl}


def report(ledger, holdings, fy, slab):
    start, end = date(fy, 4, 1), date(fy + 1, 3, 31)
    gains = dict.fromkeys(("st_eq", "lt_eq", "st_other", "lt_other", "debt"), 0.0)
    rows, skipped, notes, intraday = [], [], set(), 0.0
    for s in sorted({e["symbol"] for e in ledger if e["side"] in ("BUY", "SELL", "SPLIT", "BONUS")}):
        mine = [e for e in ledger if e["symbol"] == s and e["side"] in ("BUY", "SELL", "SPLIT", "BONUS")]
        try:
            sales, same_day, lots = match(mine)
            if sum(lot[1] for lot in lots) != holdings.get(s, {}).get("qty", 0):
                raise ValueError("ledger does not match holding")
        except ValueError:
            skipped.append(s)
            continue
        intraday += sum(x["pnl"] for x in same_day if start <= x["date"] <= end)
        k = kind(s)
        for x in sales:
            if not start <= x["sold"] <= end:
                continue
            is_long = k != "debt" and long_term(x["bought"], x["sold"])
            bucket = "debt" if k == "debt" else ("lt_" if is_long else "st_") + ("eq" if k == "equity" else "other")
            pnl = (x["sell"] - x["buy"]) * x["qty"]
            gains[bucket] += pnl
            rows.append({"symbol": s, "qty": x["qty"], "bought": x["bought"].isoformat(), "sold": x["sold"].isoformat(),
                         "term": "long" if is_long else "short", "pnl": round(pnl, 2)})
            if k == "equity" and x["bought"] < date(2018, 2, 1):
                notes.add(f"{s}: 31 Jan 2018 se pehle ki kharid par grandfathering lagta hai, wo yahan nahi joda")
            if k == "other" and date(2023, 4, 1) <= x["bought"] < date(2025, 4, 1):
                notes.add(f"{s}: Apr 2023 - Mar 2025 me kharide gold / overseas ETF ka treatment CA se confirm karein")
    dividends = sum(e["price"] for e in ledger if e["side"] == "DIVIDEND" and start <= day_of(e["ts"]) <= end)
    c = compute(gains, slab)
    gains_tax, dividend_tax = c["tax"] * CESS, dividends * slab / 100 * CESS
    return {"fy": f"{fy}-{(fy + 1) % 100:02d}", "slab_pct": slab, "gains": {k: round(v, 2) for k, v in gains.items()},
            "gains_tax": round(gains_tax, 2), "dividends": round(dividends, 2), "dividend_tax": round(dividend_tax, 2),
            "total_tax": round(gains_tax + dividend_tax, 2), "exemption_left": round(c["exemption_left"], 2),
            "carry_short": round(c["carry_short"], 2), "carry_long": round(c["carry_long"], 2), "intraday": round(intraday, 2),
            "rows": sorted(rows, key=lambda r: r["sold"]), "skipped": skipped, "notes": sorted(notes)}
