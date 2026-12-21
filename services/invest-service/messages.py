"""Every sentence the Invest Guide shows, in English and in Hinglish. `say(code, **values)` returns {"en": ..., "hi": ...}.
The Hinglish lines of the older messages (advice, notes) are kept word for word; the page and Telegram pick the language."""

M = {
    # pipeline stages and activity log
    "stage_prices": ("Price scan: every stock in the list", "Price scan: list ke saare stocks"),
    "stage_deep": ("Deep analysis: fundamentals, news, buy range", "Gehra analysis: fundamentals, khabar, buy range"),
    "stage_advice": ("Advice: what to do today, then Telegram", "Advice: aaj kya karein, phir Telegram"),
    "job_auto": ("Automatic run", "Automatic run"),
    "job_scan": ("Market scan", "Market scan"),
    "job_review": ("Review", "Review"),
    "job_deep": ("Ranking refresh", "Ranking refresh"),
    "log_auto_start": ("Scheduled run {slot} started", "Tay samay ka run {slot} shuru hua"),
    "log_prices_start": ("Price scan started: {total} stocks", "Price scan shuru: {total} stocks"),
    "log_prices_done": ("Price scan done: {got} of {total} stocks had enough data, {up} are in an uptrend", "Price scan poora: {total} me se {got} ka data mila, {up} uptrend me hain"),
    "log_prices_fail": ("Price scan stopped: only {got} of {total} stocks returned data, the old list is kept", "Price scan ruka: sirf {got}/{total} stock ka data mila, purani list rakhi hai"),
    "log_deep_start": ("Deep analysis started: {total} checks ({names} names)", "Gehra analysis shuru: {total} checks ({names} naam)"),
    "log_deep_done": ("Deep analysis done: {rows} stocks scored in {took}", "Gehra analysis poora: {rows} stock ka score bana, {took} me"),
    "log_advice_start": ("Working out today's advice", "Aaj ki advice ban rahi hai"),
    "log_advice_done": ("Advice ready: {n} action(s) for your holdings, {m} buy suggestion(s)", "Advice taiyar: holdings ke liye {n} action, {m} naya kharid suggestion"),
    "log_telegram_ok": ("Telegram message delivered", "Telegram message pahunch gaya"),
    "log_telegram_fail": ("Telegram message NOT delivered: {note}", "Telegram message nahi gaya: {note}"),
    "log_market_closed": ("Market closed today: review skipped", "Aaj market band hai: review nahi hua"),
    "log_error": ("Run failed: {error}", "Run fail hua: {error}"),
    "log_finished": ("Finished in {took}", "{took} me poora hua"),
    # advice for holdings
    "no_price": ("No price found", "Price nahi mila"),
    "stop_hit": ("Stop {stop} was hit", "Stop {stop} toot gaya"),
    "stop_gap": (". The gap is very large: if a split / bonus happened, record it first", ". Bahut bada fark hai: split / bonus hua ho to pehle use record karo"),
    "target_hit": ("Target {target} reached", "Target {target} mil gaya"),
    "weak_once": ("Score {score} is weak. If it is still weak next week, sell", "Score {score} kamzor. Agle hafte bhi aisa raha to bechna"),
    "switch": ("Weak score {score}; {best} ({best_score}) is better", "Kamzor score {score}; {best} ({best_score}) behtar"),
    "weak_sell": ("Score fell to {score}", "Score girkar {score}"),
    "check": ("Score was {old} when you bought, now {score}: look at the news / results", "Kharid ke time score {old} tha, ab {score}: khabar / results dekho"),
    "hold_add": ("Inside the buy range and the score is strong", "Buy range me hai aur score strong"),
    "hold": ("Score {score}, between stop and target", "Score {score}, stop aur target ke beech"),
    "watch_buy": ("Entered the buy range {low}-{high}, score {score}", "Buy range {low}-{high} me aaya, score {score}"),
    "watch_also": (". But it moves with {other} ({corr}), buying both puts the risk in one place", ". Par {other} ke saath chalta hai ({corr}), dono lene se risk ek jagah"),
    # buying plan
    "note_weak_market": ("The market is weak: only {pct:g}% of the money goes in over {days} days, keep cash for now", "Market kamzor hai: {days} din me {pct:g}% paisa hi lagta hai, abhi cash rakho"),
    "note_building": ("The first ranking is still being built in the background. Check again in a few minutes", "Pehli ranking background me ban rahi hai. Kuch minute baad dobara dekho"),
    "note_nothing": ("No new buy right now: the holdings are full or no stock is in its buy range. Keep cash", "Abhi koi naya kharid nahi: hisse poore hain ya koi stock buy shart par nahi. Cash rakho"),
    "corr_partial": ("Correlation could not be fully checked (little data)", "correlation poora check nahi ho saka (data kam)"),
    "skip_corr": ("Skipped: it moves like {other} (correlation {corr}), above your limit of {limit:g}%", "Chhoda: {other} jaisa chalta hai (correlation {corr}), aapki limit {limit:g}% se upar"),
    "r_sector": ("{sector} sector would be {now}% of the portfolio (limit {limit:g}%)", "{sector} sector portfolio ka {now}% hoga (limit {limit:g}%)"),
    "r_size": ("Buy {qty} share(s) = about ₹{amount}; no single stock may pass {cap:g}% of the portfolio", "{qty} share = lagbhag ₹{amount}; ek stock portfolio ke {cap:g}% se zyada nahi"),
    "r_apart": ("Moves differently from what you hold (highest correlation {corr}, limit {limit:g})", "Aapke holdings se alag chalta hai (sabse zyada correlation {corr}, limit {limit:g})"),
    "r_weak_market": ("The market is weak, so this buy is part of the smaller allowance", "Market kamzor hai, isliye ye kharid chhote allowance ka hissa hai"),
    # why a stock is suggested
    "r_returns": ("Price change: 1 week {w}, 1 month {m1}, 3 months {m3}, 6 months {m6}, 1 year {y}", "Price badlaav: 1 hafta {w}, 1 mahina {m1}, 3 mahine {m3}, 6 mahine {m6}, 1 saal {y}"),
    "r_beats": ("Over 6 months it beat {p}% of {peers}", "6 mahine me ye {peers} ke {p}% stocks se aage raha"),
    "r_sector_strong": ("{sector} is one of the leading sectors now", "{sector} abhi aage chalne wale sectors me hai"),
    "r_sector_weak": ("{sector} is one of the weak sectors now, so a higher score is needed", "{sector} abhi kamzor sectors me hai, isliye zyada score chahiye"),
    "r_need": ("Score needed to buy here: {need}", "Yahan kharidne ke liye score chahiye: {need}"),
    "r_spike": ("Very sharp rise this week, unusual for this stock and its sector: wait", "Is hafte bahut tez chadha, is stock aur sector ke hisaab se asaamanya: ruko"),
    "r_knife": ("Very sharp fall this week: wait for it to settle", "Is hafte bahut tez gira: sambhalne ka intezaar karo"),
    "r_jump": ("A huge one-day jump in the last month: such stocks often give it back, wait", "Pichle mahine ek din me bahut bada uchhaal: aise stock aksar wapas dete hain, ruko"),
    "r_lagging": ("Near the bottom of its sector over 3 and 6 months: wait", "3 aur 6 mahine me apne sector me sabse peeche walon me: ruko"),
    "r_above200": ("Price ₹{p} is above its 200-day average (₹{avg}): the long trend is up", "Price ₹{p} 200-din ke average (₹{avg}) se upar hai: lamba trend upar hai"),
    "r_below200": ("Price ₹{p} is below its 200-day average (₹{avg}): the long trend is down", "Price ₹{p} 200-din ke average (₹{avg}) se neeche hai: lamba trend neeche hai"),
    "r_golden": ("50-day average is above the 200-day average: the trend is healthy", "50-din ka average 200-din se upar hai: trend sehatmand hai"),
    "r_nogolden": ("50-day average is below the 200-day average: the trend is not confirmed", "50-din ka average 200-din se neeche hai: trend pakka nahi"),
    "r_up3m": ("Higher than 3 months ago", "3 mahine pehle se upar hai"),
    "r_down3m": ("Lower than 3 months ago", "3 mahine pehle se neeche hai"),
    "r_above50": ("Price is above its 50-day average: short-term trend is up", "Price 50-din ke average se upar hai: chhota trend upar hai"),
    "r_below50": ("Price is below its 50-day average: short-term trend is down", "Price 50-din ke average se neeche hai: chhota trend neeche hai"),
    "r_up1m": ("Up {v}% in the last month: momentum is positive", "Pichle 1 mahine me {v}% upar: momentum achha hai"),
    "r_down1m": ("Down {v}% in the last month: momentum is negative", "Pichle 1 mahine me {v}% neeche: momentum kamzor hai"),
    "r_short_rule": ("Short-term trade (weeks): tighter stop, nearer targets, sell if the score stays weak for one week", "Short term trade (kuch hafte): chhota stop, paas ke target, score ek hafta kamzor rahe to bech do"),
    "r_dd_small": ("Fell only {dd}% from its peak in the last year: steady", "Pichle saal peak se sirf {dd}% gira: sthir"),
    "r_dd_big": ("Fell {dd}% from its peak in the last year: volatile", "Pichle saal peak se {dd}% gira: utaar-chadhaav zyada"),
    "r_roe_good": ("Return on equity {v:g}%: the company earns well on shareholder money", "Return on equity {v:g}%: company shareholder ke paise par accha kamati hai"),
    "r_roe_bad": ("Return on equity only {v:g}%", "Return on equity sirf {v:g}%"),
    "r_roce_good": ("Return on capital employed {v:g}%: strong", "Return on capital employed {v:g}%: mazboot"),
    "r_roce_bad": ("Return on capital employed only {v:g}%", "Return on capital employed sirf {v:g}%"),
    "r_debt_good": ("Low debt (debt/equity {v:g})", "Kam karz (debt/equity {v:g})"),
    "r_debt_bad": ("High debt (debt/equity {v:g})", "Zyada karz (debt/equity {v:g})"),
    "r_sales_good": ("Sales growing {v:g}% a year", "Sales {v:g}% saalana badh rahi hai"),
    "r_sales_bad": ("Sales growth only {v:g}%", "Sales growth sirf {v:g}%"),
    "r_profit_good": ("Profit growing {v:g}% a year", "Profit {v:g}% saalana badh raha hai"),
    "r_profit_bad": ("Profit growth only {v:g}%", "Profit growth sirf {v:g}%"),
    "r_pe_good": ("Fair valuation (P/E {v:g})", "Theek valuation (P/E {v:g})"),
    "r_pe_bad": ("Expensive valuation (P/E {v:g})", "Mehenga valuation (P/E {v:g})"),
    "r_pe_peer_good": ("P/E {v:g} against {group} median {m:g} ({n} stocks): fair or cheap", "P/E {v:g}, {group} ka median {m:g} ({n} stocks): theek ya sasta"),
    "r_pe_peer_mid": ("P/E {v:g} against {group} median {m:g} ({n} stocks): a little above peers", "P/E {v:g}, {group} ka median {m:g} ({n} stocks): peers se thoda upar"),
    "r_pe_peer_bad": ("P/E {v:g} against {group} median {m:g} ({n} stocks): expensive for its group", "P/E {v:g}, {group} ka median {m:g} ({n} stocks): apne group me mehenga"),
    "r_high_ok": ("Near its {years}-year high and passed the growth, returns, valuation and volume checks", "{years} saal ke high ke paas hai aur growth, return, valuation, volume ke check pass hain"),
    "r_high_no": ("Near its {years}-year high without enough proof (failed: {what}): do not chase", "{years} saal ke high ke paas hai par saboot kam hai (fail: {what}): peeche mat bhaago"),
    "r_breakout": ("Strong stock near its high: only half size, keep the stop", "High ke paas mazboot stock: aadha hi lagao, stop zaroor rakho"),
    "r_red_flags": ("Business health check failed ({what}): do not buy now", "Business health check fail ({what}): abhi mat kharido"),
    "r_leads": ("Did {gap}% better than Nifty over 12 months", "12 mahine me Nifty se {gap}% aage"),
    "r_trails": ("Did {gap}% worse than Nifty over 12 months", "12 mahine me Nifty se {gap}% peeche"),
    "skip_etf_weak": ("Skipped {sym}: it is below its 200-day average", "Chhoda {sym}: 200-din average se neeche hai"),
    "r_falling": ("Still falling (below its 5-day average and lower than 3 days ago): wait for it to turn", "Abhi gir raha hai (5-din average se neeche aur 3 din pehle se kam): palatne ka intezaar karo"),
    "r_pledge_bad": ("Promoters have pledged {v:g}% of their shares", "Promoters ne {v:g}% shares girvi rakhe hain"),
    "r_news_good": ("Recent news is positive (news score {v:g})", "Haal ki khabar achhi hai (news score {v:g})"),
    "r_news_bad": ("Recent news is negative (news score {v:g})", "Haal ki khabar buri hai (news score {v:g})"),
    "r_capped": ("Fundamentals are unknown, so the score is held at 60 at most", "Fundamentals pata nahi, isliye score 60 se upar nahi jaata"),
    "r_buy_zone": ("Price is inside the buy range ₹{low}-{high}", "Price buy range ₹{low}-{high} ke andar hai"),
    "r_wait": ("Price is above the buy range ₹{low}-{high}: wait for a dip", "Price buy range ₹{low}-{high} se upar hai: girne ka intezaar karo"),
    "r_wait_weak": ("Wait: this app does not buy a stock in a downtrend", "Ruko: downtrend wala stock ye app nahi kharidta"),
    "r_levels": ("Stop ₹{stop} risks about {risk}% from the middle of the buy range; first target ₹{t1}, second ₹{t2}", "Stop ₹{stop}: buy range ke beech se lagbhag {risk}% risk; pehla target ₹{t1}, doosra ₹{t2}"),
    "r_etf": ("Core holding: index / gold ETF, kept near {pct:g}% of the portfolio", "Core holding: index / gold ETF, portfolio ka lagbhag {pct:g}%"),
}


def say(code, **values):
    en, hi = M[code]
    return {"en": en.format(**values), "hi": hi.format(**values)}


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x else None


def explain(r, limits=None):
    """Why a row of the scan looks the way it does: [{"tone": "good" | "warn" | "info", "en", "hi"}], best news first.
    Uses only what the row carries; a row without a field simply skips that line."""
    out = []

    def add(tone, code, **v):
        out.append({"tone": tone, **say(code, **v)})

    sig, f, news = r.get("sig") or {}, r.get("facts") or {}, r.get("news") or {}
    if "above200" in sig and r.get("sma200"):
        add("good" if sig["above200"] else "warn", "r_above200" if sig["above200"] else "r_below200", p=r.get("price"), avg=r["sma200"])
    if r.get("horizon") == "short":
        if "above50" in sig:
            add("good" if sig["above50"] else "warn", "r_above50" if sig["above50"] else "r_below50")
        mom = _num((r.get("parts") or {}).get("mom"))
        if mom is not None and abs(mom - 50) >= 5:
            add("good" if mom > 50 else "warn", "r_up1m" if mom > 50 else "r_down1m", v=round(abs(mom - 50) / 4, 1))
    if "golden" in sig:
        add("good" if sig["golden"] else "warn", "r_golden" if sig["golden"] else "r_nogolden")
    if "up3m" in sig:
        add("good" if sig["up3m"] else "warn", "r_up3m" if sig["up3m"] else "r_down3m")
    dd = _num(r.get("dd"))
    if dd is not None and (dd <= 15 or dd >= 30):
        add("good" if dd <= 15 else "warn", "r_dd_small" if dd <= 15 else "r_dd_big", dd=round(dd))
    for key, good, bad, hi_good, lo_bad, code in (("roe", 15, 10, True, True, "roe"), ("roce", 15, 10, True, True, "roce"),
                                                   ("revenue_growth", 10, 3, True, True, "sales"), ("earnings_growth", 10, 3, True, True, "profit")):
        v = _num(f.get(key))
        if v is not None and v >= good:
            add("good", f"r_{code}_good", v=round(v, 1))
        elif v is not None and v < bad:
            add("warn", f"r_{code}_bad", v=round(v, 1))
    v = _num(f.get("debt_to_equity"))
    if v is not None and v <= 0.5:
        add("good", "r_debt_good", v=round(v, 2))
    elif v is not None and v > 1.5:
        add("warn", "r_debt_bad", v=round(v, 2))
    v, m = _num(f.get("pe_ratio")), _num(f.get("peer_pe"))
    if v is not None and v > 0 and m:
        group = f.get("peer_name") or "market"
        tone, code = ("good", "r_pe_peer_good") if v <= 1.1 * m else ("warn", "r_pe_peer_bad") if v > 1.5 * m else ("info", "r_pe_peer_mid")
        add(tone, code, v=round(v, 1), m=m, n=f.get("peer_count"), group=group)
    elif v is not None and 0 < v <= 25:
        add("good", "r_pe_good", v=round(v, 1))
    elif v is not None and v > 50:
        add("warn", "r_pe_bad", v=round(v, 1))
    v = _num(f.get("promoter_pledging"))
    if v is not None and v > 20:
        add("warn", "r_pledge_bad", v=round(v, 1))
    v = _num(news.get("score"))
    if v is not None and news.get("count"):
        if v >= 60:
            add("good", "r_news_good", v=round(v))
        elif v <= 40:
            add("warn", "r_news_bad", v=round(v))
    if r.get("capped"):
        add("warn", "r_capped")
    if r.get("near_high"):
        if r.get("high_failed"):
            add("warn", "r_high_no", years=r.get("years", 1), what=", ".join(r["high_failed"]))
        else:
            add("good", "r_high_ok", years=r.get("years", 1))
    if r.get("red_flags"):
        add("warn", "r_red_flags", what=", ".join(r["red_flags"]))
    lead = r.get("lead")
    if lead is not None and abs(lead) >= 10:
        add("good" if lead > 0 else "warn", "r_leads" if lead > 0 else "r_trails", gap=abs(lead))
    if r.get("breakout"):
        add("warn", "r_breakout")
    if r.get("falling") and not r.get("allocation"):
        add("warn", "r_falling")
    if r.get("allocation"):
        pass  # no entry timing for a fixed ETF share
    elif r.get("state") == "BUY" and "buy_low" in r and "buy_high" in r:
        add("good", "r_buy_zone", low=r["buy_low"], high=r["buy_high"])
    elif r.get("weak"):
        add("warn", "r_wait_weak")
    elif "buy_low" in r and "buy_high" in r and not r.get("falling") and not r.get("high_failed") and not r.get("waits"):
        add("info", "r_wait", low=r["buy_low"], high=r["buy_high"])
    if not r.get("allocation") and all(k in r for k in ("stop", "buy_low", "buy_high", "target1", "target2")):
        mid = (r["buy_low"] + r["buy_high"]) / 2
        if mid > 0 and r["stop"] < mid:
            add("info", "r_levels", stop=r["stop"], risk=round(100 * (mid - r["stop"]) / mid, 1), t1=r["target1"], t2=r["target2"])
    if r.get("horizon") == "short":
        add("info", "r_short_rule")
    if r.get("sector") == "ETF" and limits and limits.get("etf_pct") is not None:
        add("info", "r_etf", pct=limits["etf_pct"])
    rets = r.get("returns") or {}
    if rets:
        show = lambda k: f"{rets[k]:+g}%" if k in rets else "-"
        add("info", "r_returns", w=show("r1w"), m1=show("r1m"), m3=show("r3m"), m6=show("r6m"), y=show("r1y"))
    beat = _num((r.get("beats") or {}).get("r6m"))
    if beat is not None and (beat >= 60 or beat <= 40):
        add("good" if beat >= 60 else "warn", "r_beats", p=round(beat), peers=f'{r.get("sector")} sector' if r.get("peers_in") == "sector" else "market")
    strength = _num(r.get("sector_strength"))
    if strength is not None and (strength > 66 or strength < 33):
        add("good" if strength > 66 else "warn", "r_sector_strong" if strength > 66 else "r_sector_weak", sector=r.get("sector"))
    for code in r.get("waits") or []:
        add("warn", f"r_{code}")
    if r.get("need") and r["need"] != 65:
        add("info", "r_need", need=r["need"])
    order = {"good": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda x: order[x["tone"]])
