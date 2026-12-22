import main
import quality
import sector_rules as sr
from messages import explain


def bars(step, n=250):
    return [100 * (1 + step) ** i * (1 + (.004 if i % 2 else -.004)) for i in range(n)]


def table(sector="IT", n=10):
    rows = [(sector, sr.metrics(c, c), True) for c in (bars(.0002 * i) for i in range(n))]
    rows += [(s, sr.metrics(bars(d), bars(d)), True) for s, d in (("Banks", .0001), ("Auto", .003)) for _ in range(10)]
    return sr.build_stats(rows)


def test_one_year_of_bars_gives_every_window():
    m = sr.metrics(bars(.001), bars(.001))
    assert all(m[k] is not None for k in sr.WINDOWS) and sr.metrics(bars(.001, 150), bars(.001, 150)) is None


def test_rank_is_against_the_sector_and_falls_back_to_the_market():
    stats = table()
    assert sr.group(stats, "IT", "r6m")[1] == "sector" and sr.group(stats, "Cement", "r6m")[1] == "market"
    assert sr.rank(stats, "IT", "r6m", 9) == 1 and sr.rank(stats, "IT", "r6m", -9) == 0
    assert sr.need_score(65, stats, "Auto") < sr.need_score(65, stats, "Banks")


def test_timing_and_weak_share():
    stats = table()
    calm = bars(.001)
    spiked = calm[:-5] + [calm[-6] * (1 + .03 * i) for i in range(1, 6)]
    assert "spike" in sr.timing(sr.metrics(spiked, spiked), stats, "IT")
    assert sr.weak_share(35, .1) < 35 < sr.weak_share(35, .6)


def test_switch_changes_the_live_score():
    main.save("sector_stats", table())
    cl = bars(.001)
    args = ("TCS", cl, [x + 1 for x in cl], [x - 1 for x in cl])
    try:
        on = main.score_series(*args)
        assert on["peers_in"] == "sector" and "momentum" in on["parts"] and "risk" not in on["parts"]
        assert on["need"] == sr.need_score(65, main.load("sector_stats", None), "IT")
        text = " ".join(x["en"] for x in explain(on))
        assert "1 week" in text and "6 months" in text
        main.save("settings", {"sector_rules": 0})
        off = main.score_series(*args)
        assert "need" not in off and "risk" in off["parts"]
    finally:
        main.save("settings", {})


def test_business_limits_follow_the_sector():
    assert quality.red_flags({"debt_to_equity": 3}, False) == ["debt"]
    assert quality.red_flags({"debt_to_equity": 3}, False, {"debt_to_equity": 1.6}) == []
    assert quality.red_flags({"earnings_growth": -18}, False, {"earnings_growth": -10}) == []


def test_round740_metrics_without_any_high_is_none_not_an_error():
    import sector_rules
    closes = [100 + i * 0.1 for i in range(260)]
    assert sector_rules.metrics(closes, [], [1000] * 126) is None
    assert sector_rules.metrics(closes, closes, [1000] * 126) is not None
