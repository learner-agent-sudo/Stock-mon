"""Offline tests for the 13F net-flow logic (parsing + aggregation).

Live SEC/OpenFIGI calls can't run in CI sandboxes, so these exercise the
pure logic against XML fixtures via STOCKMON_USE_FIXTURE=1.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["STOCKMON_USE_FIXTURE"] = "1"

from src.data_layer import holdings_13f as h  # noqa: E402


def _by_cusip(stocks):
    return {s["cusip"]: s for s in stocks}


def test_infotable_parse_skips_options():
    xml = (h.FIXTURE_DIR / "1649339_latest.xml").read_text()
    parsed = h._parse_infotable(xml)
    # AAPL + NVDA equity rows; the NVDA Call row must be skipped.
    assert parsed["037833100"]["shares"] == 10
    assert parsed["67066G104"]["shares"] == 5  # not 5 + 9999
    assert parsed["67066G104"]["value"] == 5000


def test_aggregate_net_flow():
    berk = h.fetch_investor_holdings("Berkshire Hathaway", 1067983, "Warren Buffett")
    scion = h.fetch_investor_holdings("Scion Asset Management", 1649339, "Michael Burry")
    assert berk.status == "ok" and scion.status == "ok"
    assert berk.manager == "Warren Buffett"

    cusip_to_ticker = {
        "037833100": "AAPL", "594918104": "MSFT",
        "67066G104": "NVDA", "191216100": "KO",
    }
    categories = {"AAPL": "HOLDING", "NVDA": "WATCHLIST"}
    stocks = h.aggregate([berk, scion], cusip_to_ticker,
                         watchlist={"AAPL", "NVDA"}, categories=categories)
    s = _by_cusip(stocks)

    # Category marks flow through from the DB categories map.
    assert s["037833100"]["category"] == "HOLDING"
    assert s["67066G104"]["category"] == "WATCHLIST"
    assert s["594918104"]["category"] == ""  # MSFT not tracked

    # AAPL: Berkshire added (+20), Scion trimmed (-10) -> 1 buyer, 1 seller.
    assert s["037833100"]["buyers"] == 1
    assert s["037833100"]["sellers"] == 1
    assert s["037833100"]["net_investors"] == 0
    assert s["037833100"]["net_shares"] == 10
    assert s["037833100"]["net_value"] == 2000
    assert s["037833100"]["in_watchlist"] is True
    # Manager surfaces in the per-investor detail.
    managers = {d["manager"] for d in s["037833100"]["detail"]}
    assert "Warren Buffett" in managers and "Michael Burry" in managers

    # MSFT: new Berkshire position.
    assert s["594918104"]["net_investors"] == 1
    assert s["594918104"]["in_watchlist"] is False  # not in watchlist

    # NVDA: new Scion position (equity only).
    assert s["67066G104"]["net_investors"] == 1
    assert s["67066G104"]["net_shares"] == 5

    # KO: Berkshire exited.
    assert s["191216100"]["net_investors"] == -1
    assert s["191216100"]["net_shares"] == -30


def test_ranking_order():
    berk = h.fetch_investor_holdings("Berkshire Hathaway", 1067983)
    scion = h.fetch_investor_holdings("Scion Asset Management", 1649339)
    stocks = h.aggregate([berk, scion], {}, watchlist=set())
    # Highest net_investors first; ties broken by net_value desc.
    order = [s["cusip"] for s in stocks]
    assert order[0] == "594918104"  # MSFT: +1 investor, +15000
    assert order[1] == "67066G104"  # NVDA: +1 investor, +5000
    assert order[-1] == "191216100"  # KO: -1 investor


def test_estimated_flow_strips_price_moves():
    # Trimmed 10 of 100 shares while the price doubled: reported value went
    # UP (+$8,000) but the investor was a SELLER — flow must be negative.
    prv = {"shares": 100, "value": 10_000}       # $100/share
    cur = {"shares": 90, "value": 18_000}        # $200/share
    assert h.estimated_flow(-10, cur, prv) == -2_000
    # Full exit: priced at the prior filing's price.
    assert h.estimated_flow(-100, {}, prv) == -10_000
    # New position: the whole current value.
    assert h.estimated_flow(50, {"shares": 50, "value": 7_500}, {}) == 7_500
    assert h.estimated_flow(0, cur, prv) == 0


def test_flow_and_pct_in_aggregate():
    inv = h.InvestorHoldings(name="Fund A", cik=1)
    inv.prior = {"C1": {"issuer": "ONE", "shares": 100, "value": 10_000},
                 "C2": {"issuer": "TWO", "shares": 10, "value": 90_000}}
    inv.latest = {"C1": {"issuer": "ONE", "shares": 90, "value": 18_000},
                  "C2": {"issuer": "TWO", "shares": 10, "value": 82_000}}
    stocks = {s["cusip"]: s for s in h.aggregate([inv], {}, watchlist=set())}
    assert "C2" not in stocks                       # HOLD — no share change
    one = stocks["C1"]
    assert one["sellers"] == 1 and one["net_value"] == 8_000   # value rose...
    assert one["net_flow"] == -2_000                            # ...but it was a sale
    # Denominator = max(latest 100k, prior 100k) = 100k -> -2%.
    assert abs(one["conviction"] - (-2.0)) < 1e-9
    assert abs(one["detail"][0]["pct"] - (-2.0)) < 1e-9


def test_normalize_value_units_thousands():
    filed = {"A": {"shares": 1_000, "value": 150},     # $0.15/share -> thousands
             "B": {"shares": 2_000, "value": 80},
             "C": {"shares": 500, "value": 40}}
    fixed, rescaled = h.normalize_value_units(filed)
    assert rescaled and fixed["A"]["value"] == 150_000
    assert filed["A"]["value"] == 150                   # input not mutated
    dollars = {"A": {"shares": 1_000, "value": 150_000}}
    same, rescaled = h.normalize_value_units(dollars)
    assert not rescaled and same is dollars
    # Bond-heavy book (price ~1.0 per $1 principal) must NOT be rescaled.
    bonds = {"A": {"shares": 1_000_000, "value": 1_010_000}}
    assert not h.normalize_value_units(bonds)[1]


def test_mark_stale_and_quarter_label():
    assert h.quarter_label("2026-06-30") == "Q2'26"
    assert h.quarter_label("2025-12-31") == "Q4'25"
    assert h.quarter_label(None) == "" and h.quarter_label("bad") == ""

    def inv(name, as_of, status="ok"):
        i = h.InvestorHoldings(name=name, cik=0, status=status)
        i.as_of = as_of
        return i
    newest, one_behind = inv("A", "2026-09-30"), inv("B", "2026-06-30")
    two_behind, errored = inv("C", "2026-03-31"), inv("D", "2011-12-31", "error")
    flagged = h.mark_stale([newest, one_behind, two_behind, errored])
    assert flagged == [two_behind]
    assert two_behind.status == "stale" and "Q1'26" in two_behind.detail
    assert newest.status == one_behind.status == "ok"
    assert errored.status == "error"                    # untouched
    # Stale investors are excluded from aggregation.
    two_behind.prior = {"C9": {"issuer": "X", "shares": 1, "value": 10}}
    assert h.aggregate([two_behind], {}, watchlist=set()) == []


def test_page_payload_and_render():
    from src.output import holdings_13f_page as page
    berk = h.fetch_investor_holdings("Berkshire Hathaway", 1067983, "Warren Buffett")
    scion = h.fetch_investor_holdings("Scion Asset Management", 1649339, "Michael Burry")
    scion.style, berk.short = "diversified", "Buffett"
    stocks = h.aggregate([berk, scion], {"037833100": "AAPL"}, watchlist={"AAPL"},
                         categories={"AAPL": "HOLDING"})
    stocks[0]["info"] = {"name": "</script><b>x", "sector": "Tech", "fetched_at": 1.0,
                         "website": "javascript:alert(1)"}
    dataset = {
        "generated_at": "2026-11-14T17:00:00+00:00", "as_of": "2026-03-31",
        "investor_count": 2,
        "investors": [
            {"name": i.name, "manager": i.manager, "short": i.short, "style": i.style,
             "status": i.status, "as_of": i.as_of, "prior_as_of": i.prior_as_of,
             "holdings": len(i.latest), "total_value": h.portfolio_value(i.latest)}
            for i in (berk, scion)
        ],
        "stocks": stocks,
    }
    payload = page.build_payload(dataset)
    assert [i["s"] for i in payload["inv"]] == ["Buffett", "Burry"]
    assert payload["inv"][1]["st"] == "diversified" and payload["inv"][0]["q"] == "Q1'26"
    aapl = next(s for s in payload["stk"] if s["c"] == "037833100")
    assert aapl["k"] == "H" and aapl["t"] == "AAPL"
    # [investor, action code, shares delta, flow, pct] per move; ADD=1, TRIM=2.
    assert sorted((m[0], m[1], m[2]) for m in aapl["d"]) == [(0, 1, 20), (1, 2, -10)]
    # Every move carries the prior position weight; a NEW position starts at 0.
    for s in payload["stk"]:
        for m in s["d"]:
            assert len(m) == 7 and (m[5] is None or m[5] >= 0)
            if m[1] == 0:
                assert m[5] == 0
    html = page.render(dataset)
    # The embedded payload can't terminate its <script> early, and an unsafe
    # website URL from third-party data never becomes a link.
    body = html.split('id="payload">', 1)[1].split("</script>", 1)[0]
    assert "</script" not in body and "javascript:alert" not in html
    assert "13F Net Flow" in html and "Stock-pickers (1)" in html and "All (2)" in html
    for chart in ('id="capmap"', 'id="posmap"', 'id="pyr-size"', 'id="pyr-cap"', 'id="invmap"'):
        assert chart in html


def test_prior_weight_and_market_cap():
    from src.output import holdings_13f_page as page
    # Trimmed 25 of 100 shares = -1% of the book -> the position was 4% before.
    assert page._prior_weight({"shares_delta": -25, "shares_prior": 100, "pct": -1.0}) == 4.0
    # Exit: the whole prior position.
    assert page._prior_weight({"shares_delta": -100, "shares_prior": 100, "pct": -2.5}) == 2.5
    assert page._prior_weight({"shares_delta": 50, "shares_prior": 0, "pct": 3.0}) == 0.0
    # Archives from before shares_prior existed, and degenerate rows.
    assert page._prior_weight({"shares_delta": 10, "pct": 1.0}) is None
    assert page._prior_weight({"shares_delta": 0, "shares_prior": 5, "pct": 0.0}) is None
    assert page._prior_weight({"shares_delta": 10, "shares_prior": 5, "pct": -1.0}) is None  # sign mismatch
    assert page._market_cap({"market_cap": 1_234_567_890_123}) == 1.23e12
    for bad in (None, 0, -5, True, float("nan"), float("inf"), "1e9"):
        assert page._market_cap({"market_cap": bad}) is None
    ds = {"investors": [{"name": "A", "status": "ok"}],
          "stocks": [{"cusip": "C1", "ticker": "X", "info": {"market_cap": 5e9},
                      "detail": [{"investor": "A", "action": "TRIM", "shares_delta": -25,
                                  "shares_prior": 100, "flow": -10, "pct": -1.0}]},
                     {"cusip": "C2", "ticker": "Y",   # old archive: no flow / shares_prior
                      "detail": [{"investor": "A", "action": "ADD", "shares_delta": 5,
                                  "value_delta": 7, "pct": 0.5}]}]}
    stk = {s["c"]: s for s in page.build_payload(ds)["stk"]}
    assert stk["C1"]["mc"] == 5e9 and stk["C1"]["d"][0] == [0, 2, -25, -10, -1.0, 4.0, None]
    assert "mc" not in stk["C2"] and stk["C2"]["d"][0] == [0, 1, 5, 7, 0.5, None, None]


def test_history_cost_walk():
    from src.data_layer import holdings_history as hh
    D = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"]
    # New in Q2 (quarter-end prices 10 -> 10: cost 10), doubled in Q3
    # (10 -> 6, bought at the midpoint 8: average cost 9), sold out in Q4
    # (6 -> 4, midpoint 5): about -44%, between -56% and -33%.
    hold = {D[0]: {}, D[1]: {"C": (100, 10.0)}, D[2]: {"C": (200, 6.0)}, D[3]: {}}
    price = {("C", D[0]): 10.0, ("C", D[1]): 10.0, ("C", D[2]): 6.0, ("C", D[3]): 4.0}
    e = hh.estimate(D, hold, "C", price, {})
    assert abs(e["basis"] - 9) < 1e-9 and abs(e["pnl"] - (5 / 9 - 1)) < 1e-9
    assert abs(e["lo"] - (4 / 9 - 1)) < 1e-9 and abs(e["hi"] - (6 / 9 - 1)) < 1e-9
    assert e["since"] == D[1] and e["pre"] is False and e["held_q"] == 2
    # A brand-new position has no cost to compare with.
    assert hh.estimate(D[:2], {D[0]: {}, D[1]: {"C": (5, 1.0)}}, "C", {}, {}) is None
    # Held before the oldest filing we have: that filing's price stands in, flagged.
    held = {D[0]: {"C": (100, 20.0)}, D[1]: {"C": (100, 30.0)}, D[2]: {"C": (40, 40.0)}}
    e = hh.estimate(D[:3], held, "C", {}, {})
    assert e["pre"] is True and e["basis"] == 20.0 and abs(e["pnl"] - 0.75) < 1e-9


def test_history_splits_vs_crashes():
    from src.data_layer import holdings_history as hh
    D = ["2025-03-31", "2025-06-30", "2025-09-30"]
    price = {("C", D[0]): 100.0, ("C", D[1]): 50.0}
    # 2-for-1 split: shares x2, price /2, and the other holders' counts doubled too.
    hold = {D[0]: {"C": (100, 100.0)}, D[1]: {"C": (200, 50.0)}, D[2]: {"C": (150, 60.0)}}
    e = hh.estimate(D, hold, "C", price, {("C", D[1]): [2.0, 2.0, 1.98]})
    assert abs(e["basis"] - 50) < 1e-9 and abs(e["pnl"] - 0.1) < 1e-9   # sold at ~55 vs 50
    # Same numbers, but the other holders' counts didn't move: a crash the
    # investor doubled into (bought at ~75), not a split.
    e = hh.estimate(D, hold, "C", price, {("C", D[1]): [1.0, 1.0, 2.0]})
    assert abs(e["basis"] - 87.5) < 1e-9
    # 1-for-10 reverse split.
    price = {("C", D[0]): 2.0, ("C", D[1]): 20.0}
    hold = {D[0]: {"C": (1000, 2.0)}, D[1]: {"C": (100, 20.0)}, D[2]: {"C": (50, 18.0)}}
    e = hh.estimate(D, hold, "C", price, {("C", D[1]): [0.1]})
    assert abs(e["basis"] - 20) < 1e-9 and abs(e["pnl"] - (19 / 20 - 1)) < 1e-9
    assert hh.split_factor("C", D[0], D[1], {("C", D[0]): 10.0, ("C", D[1]): 9.0}, {}) == 1.0

    def sf(p0, p1, rs):
        return hh.split_factor("C", D[0], D[1], {("C", D[0]): p0, ("C", D[1]): p1}, {("C", D[1]): rs})
    # NVDA 10:1 (Q2'24) in a +37% quarter: one untouched holder at exactly x10,
    # the others traded around the split, so the median says ~1.6.
    assert sf(903.56, 123.54, [690000 / 442000, 214060 / 175943, 9683550 / 968355]) == 10.0
    # AMZN 20:1 (Q2'22) in a -35% quarter.
    assert sf(3259.95, 106.21, [18.0, 20.0, 15.2, 19.7]) == 20.0
    # O'Reilly 15:1 (Q2'25): the only holder also trimmed (x10.9), but the price fits.
    assert sf(911.0, 57.6, [10.893]) == 15.0
    # A stock that more than doubled while the holder halved: not a 1-for-2 reverse split.
    assert sf(173.39, 397.22, [33228 / 67644]) == 1.0
    # A -50% crash that one holder exactly doubled into while another held still.
    assert sf(100.0, 50.0, [2.0, 1.0]) == 1.0
    # Ordinary trading near a 2:1 price move without an exact multiple: only a
    # close price fit counts (the -23%/+54% ambiguity stays "no split").
    assert sf(425.44, 328.59, [0.70, 2.0075, 2.50, 6.3]) == 1.0
    # The best-fitting ratio wins when several fit the price band.
    assert sf(100.0, 11.0, [10.0, 9.7]) == 10.0
    # AAPL 4:1 (Q3'20): Berkshire sold some (x3.85) in a +27% quarter; 3:1 fits
    # the price alone better, 4:1 fits price and shares together.
    assert sf(364.80, 115.81, [944295872 / 245155566]) == 4.0


def test_history_series_and_helpers():
    from src.data_layer import holdings_history as hh
    assert hh.qend_back("2026-09-30", 4) == "2025-09-30"
    assert hh.qend_back("2026-03-31", 1) == "2025-12-31"
    block = {"form": ["13F-HR", "4", "13F-HR", "13F-HR", "13F-HR/A"],
             "accessionNumber": ["a3", "x", "a2", "a2b", "a1"],
             "filingDate": ["2026-08-14", "2026-08-01", "2026-05-15", "2026-05-20", "2026-02-10"],
             "reportDate": ["2026-06-30", "", "2026-03-31", "2026-03-31", "2025-12-31"]}
    f = h.filings_13f(block)
    # One per report date, the later re-filing wins; amendments are ignored.
    assert [(x["report_date"], x["accession"]) for x in f] == [("2026-06-30", "a3"), ("2026-03-31", "a2b")]
    inv = h.InvestorHoldings(name="A", cik=1)
    inv.as_of, inv.prior_as_of = "2026-06-30", "2026-03-31"
    inv.latest = {"C": {"shares": 10, "value": 100}}
    inv.prior = {"C": {"shares": 5, "value": 40}}
    entry = {"q": {"2025-06-30": {"h": {"C": [1, 7]}},            # gap before 2025-12-31
                   "2025-12-31": {"h": {"C": [2, 16]}}}}
    dates, hold = hh.series(inv, entry)
    assert dates == ["2025-12-31", "2026-03-31", "2026-06-30"]
    assert hold["2026-06-30"]["C"] == (10, 10.0)
    # A book that grows 10x+ in a quarter moved in from another filer entity
    # (Pershing Square Inc.'s one-stock stubs): the run starts after the jump.
    stub = {"q": {"2025-12-31": {"h": {"C": [1, 3]}}}}                  # $3 vs $40 next quarter
    assert hh.series(inv, stub)[0] == ["2026-03-31", "2026-06-30"]
    assert hh.series(inv, {"q": {"2025-12-31": {"h": {"C": [1, 4]}}}})[0][0] == "2025-12-31"
    # A CUSIP change looks like an exit + a new position of the same issuer.
    inv.prior = {"OLD": {"issuer": "ACME CORP", "shares": 5, "value": 50}}
    inv.latest = {"NEW": {"issuer": "ACME CORP NEW", "shares": 5, "value": 50}}
    assert hh.reidentified(inv) == {"OLD"}


def test_history_backfill_breadth_first():
    from src.data_layer import holdings_history as hh
    calls = []

    def fake_fetch(cik, acc):
        calls.append(acc)
        if acc.endswith("x"):
            return "none", None
        return "ok", ('<informationTable><infoTable><nameOfIssuer>A</nameOfIssuer><cusip>C</cusip>'
                      '<value>100</value><shrsOrPrnAmt><sshPrnamt>10</sshPrnamt></shrsOrPrnAmt>'
                      '</infoTable></informationTable>')
    saved = hh._fetch_infotable
    hh._fetch_infotable = fake_fetch
    try:
        invs = []
        for cik in (1, 2):
            inv = h.InvestorHoldings(name=f"I{cik}", cik=cik)
            inv.as_of, inv.prior_as_of = "2026-06-30", "2026-03-31"
            inv.latest = {"C": {"shares": 1, "value": 1}}
            inv.prior = {"C": {"shares": 1, "value": 1}}
            inv.filings = [{"report_date": hh.qend_back("2026-06-30", k), "accession": f"{cik}-{k}" + ("x" if k == 3 else ""),
                            "filing_date": hh.qend_back("2026-09-30", k)} for k in range(5)]
            invs.append(inv)
        cache = {"1": {"q": {"2010-03-31": {"a": "old", "h": {}}}, "x": []}}
        stats = hh.backfill(invs, cache, budget_sec=60)
        # Latest two are seeded (no download); then quarter 2 for both, then 3, then 4.
        assert calls == ["1-2", "2-2", "1-3x", "2-3x", "1-4", "2-4"]
        assert stats == {"fetched": 4, "no_xml": 2, "errors": 0, "pending": 0}
        assert "2010-03-31" not in cache["1"]["q"]                     # outside the window
        assert cache["1"]["x"] == ["1-3x"] and cache["2"]["q"]["2025-06-30"]["h"] == {"C": [10, 100]}
        calls.clear()
        hh.backfill(invs, cache, budget_sec=60)                        # nothing left to fetch
        assert calls == []
        # An investor without a filing list this run is left alone (no blind pruning).
        before = json.dumps(cache["1"], sort_keys=True)
        invs[0].filings = []
        hh.backfill(invs[:1], cache, budget_sec=60)
        assert json.dumps(cache["1"], sort_keys=True) == before
    finally:
        hh._fetch_infotable = saved


def test_cost_estimates_reach_dataset_and_page():
    from src.data_layer import holdings_history as hh
    from src.output import holdings_13f_page as page
    berk = h.fetch_investor_holdings("Berkshire Hathaway", 1067983, "Warren Buffett")
    est = hh.build_estimates([berk])
    # Fixture: only two quarters, so every sale is of a position held at the
    # start of the series ("pre") and priced against that quarter.
    ko = est["Berkshire Hathaway"]["191216100"]
    assert ko["pre"] is True and ko["held_q"] == 1
    stocks = {s["cusip"]: s for s in h.aggregate([berk], {}, set(), estimates=est)}
    assert stocks["191216100"]["detail"][0]["cost"] == ko
    ds = {"investors": [{"name": "Berkshire Hathaway", "status": "ok"}], "stocks": list(stocks.values())}
    moves = {s["c"]: s["d"][0] for s in page.build_payload(ds)["stk"]}
    m = moves["191216100"]
    assert len(m) == 7 and m[6][0] == ko["pnl"] and m[6][3] == "Q4'25" and m[6][4] == 1
    assert moves["594918104"][6] is None                               # NEW: no cost


def test_filing_deadlines_and_quarters():
    from datetime import date
    # Real 13F deadlines: 45 days after quarter end, rolled past weekends and
    # federal holidays (Presidents' Day in February).
    assert h.filing_deadline(date(2025, 12, 31)) == date(2026, 2, 17)   # Sat 14 -> Mon 16 holiday
    assert h.filing_deadline(date(2026, 9, 30)) == date(2026, 11, 16)   # Sat 14
    assert h.filing_deadline(date(2026, 12, 31)) == date(2027, 2, 16)   # Sun 14 -> Mon 15 holiday
    assert h.filing_deadline(date(2026, 6, 30)) == date(2026, 8, 14)    # a Friday, as is
    assert h.filing_deadline(date(2027, 3, 31)) == date(2027, 5, 17)    # Sat 15
    hol = h.us_federal_holidays(2027)
    assert date(2027, 2, 15) in hol and date(2027, 7, 5) in hol and date(2027, 12, 24) in hol
    assert date(2027, 11, 25) in hol and date(2027, 5, 31) in hol      # Thanksgiving, Memorial
    assert h.quarter_end_on_or_before(date(2026, 11, 24)) == date(2026, 9, 30)
    assert h.quarter_end_on_or_before(date(2026, 12, 31)) == date(2026, 12, 31)
    assert h.quarter_end_on_or_before(date(2027, 1, 2)) == date(2026, 12, 31)
    assert h.next_quarter_end(date(2026, 9, 30)) == date(2026, 12, 31)
    assert h.next_quarter_end(date(2026, 12, 31)) == date(2027, 3, 31)
    assert h.next_quarter_end(date(2027, 3, 31)) == date(2027, 6, 30)
    # Business days: weekends and holidays between don't count.
    assert h.business_days_early(date(2026, 11, 16), date(2026, 11, 16)) == 0
    assert h.business_days_early(date(2026, 11, 13), date(2026, 11, 16)) == 1   # Fri -> Mon
    assert h.business_days_early(date(2026, 2, 18), date(2026, 2, 17)) == -1    # a day late
    assert h.business_days_early(date(2026, 10, 30), date(2026, 11, 16)) == 10  # Nov 11 holiday
    assert h.business_days_before(date(2027, 2, 16), 0) == date(2027, 2, 16)
    assert h.business_days_before(date(2027, 2, 16), 1) == date(2027, 2, 12)    # skips Presidents' Day
    assert h.business_days_before(date(2027, 2, 16), -1) == date(2027, 2, 17)
    # New Year's Day on a Saturday is observed on Friday Dec 31 the year before.
    assert not h.is_business_day(date(2027, 12, 31)) and not h.is_business_day(date(2021, 12, 31))
    assert h.is_business_day(date(2026, 12, 31))


def test_filing_timing_uses_first_filing():
    block = {"form": ["13F-HR", "13F-HR", "13F-HR/A", "13F-HR"],
             "accessionNumber": ["a", "b", "c", "d"],
             "filingDate": ["2026-12-01", "2026-11-13", "2026-11-20", "2026-08-14"],
             "reportDate": ["2026-09-30", "2026-09-30", "2026-09-30", "2026-06-30"]}
    f = h.filings_13f(block)
    # The re-filed period keeps the newest accession for holdings, but its
    # holdings became public on the first filing date.
    assert [(x["accession"], x["first_filed"]) for x in f] == [("a", "2026-11-13"), ("d", "2026-08-14")]
    t = h.filing_timing(f)
    assert t["filed"] == "2026-11-13" and t["lags"] == [["2026-09-30", 44], ["2026-06-30", 45]]
    assert t["usual_lag"] == 45
    assert h.filing_timing([]) == {"filed": None, "lags": [], "usual_lag": None}


def test_mark_stale_after_missed_deadline():
    from datetime import date

    def inv(name, as_of):
        i = h.InvestorHoldings(name=name, cik=0)
        i.as_of = as_of
        return i
    # Oaktree-style: one quarter behind is fine while the window is open...
    a, b = inv("A", "2026-09-30"), inv("B", "2026-06-30")
    assert h.mark_stale([a, b], today=date(2026, 11, 10)) == []
    assert h.mark_stale([a, b], today=date(2026, 11, 19)) == []         # grace: late filers
    # ...but not once the Q3 deadline (Nov 16) plus grace has passed.
    assert h.mark_stale([a, b], today=date(2026, 11, 21)) == [b]
    assert b.status == "stale" and "no Q3'26 13F by the Nov 16 deadline" in b.detail
    assert a.status == "ok"
    # Without a date (old callers) only the 120-day rule applies.
    c, d = inv("C", "2026-09-30"), inv("D", "2026-06-30")
    assert h.mark_stale([c, d]) == []


def test_filing_calendar_payload():
    from src.output import holdings_13f_page as page

    def inv(name, as_of, lags, status="ok"):
        return {"name": name, "manager": name, "short": name, "status": status,
                "as_of": as_of, "lags": lags}
    investors = [
        inv("Buffett", "2026-09-30", [["2026-09-30", 47], ["2026-06-30", 45], ["2026-03-31", 45]]),
        inv("Gayner", "2026-09-30", [["2026-09-30", 30], ["2026-06-30", 31]]),
        inv("Marks", "2026-06-30", [["2026-06-30", 45]], status="stale"),
        inv("NoDates", "2026-09-30", []),
    ]
    closed = page.filing_calendar({"generated_at": "2026-11-24T03:00:00+00:00",
                                   "as_of": "2026-09-30", "investors": investors})
    assert closed["q"] == "Q4'26" and closed["due"] == "2027-02-16" and not closed["open"]
    assert closed["scan"] == "2027-02-20" and closed["asq"] == "Q3'26"   # first Saturday after
    rows = closed["rows"]
    assert set(rows) == {0, 1, 2}                                        # no dates -> no row
    # Days before each quarter's own deadline: Nov 16 filing = 0, Aug 14 = 0.
    assert [f[2] for f in rows[0]["fl"]] == [0, 0, 0] and rows[0]["ue"] == 0
    assert rows[0]["nx"] == ["exp", "2027-02-16"]
    # Gayner files 10 business days early (Nov 11 is a holiday); 10 business
    # days before Tue Feb 16 is Mon Feb 1 — not a calendar-day Saturday.
    assert rows[1]["fl"][0] == ["Q3'26", "2026-10-30", 17] and rows[1]["nx"] == ["exp", "2027-02-01"]
    assert rows[2]["nx"] == ["stale"]
    # "The business day before the deadline" (Fri Nov 13 for Mon Nov 16; Thu
    # Aug 13 for Fri Aug 14) means Fri Feb 12 — Mon Feb 15 is Presidents' Day.
    akre = page.filing_calendar({"generated_at": "2026-11-24T03:00:00+00:00", "as_of": "2026-09-30",
                                 "investors": [inv("Akre", "2026-09-30", [["2026-09-30", 44],
                                                                          ["2026-06-30", 44]])]})
    assert akre["rows"][0]["nx"] == ["exp", "2027-02-12"]
    # Mid-window: Gayner has filed Q4, Buffett not yet.
    investors[1] = inv("Gayner", "2026-12-31", [["2026-12-31", 30], ["2026-09-30", 30]])
    opened = page.filing_calendar({"generated_at": "2027-02-01T12:00:00+00:00",
                                   "as_of": "2026-12-31", "investors": investors})
    assert opened["open"] and opened["q"] == "Q4'26"
    assert opened["rows"][1]["nx"] == ["filed", "2027-01-30"] and opened["rows"][0]["nx"][0] == "exp"
    # The day after the deadline, stay on Q4 (late filers still count as current
    # until mark_stale's grace runs out) instead of jumping to Q1'27...
    late = page.filing_calendar({"generated_at": "2027-02-18T12:00:00+00:00",
                                 "as_of": "2026-12-31", "investors": investors})
    assert late["open"] and late["q"] == "Q4'26" and late["due"] == "2027-02-16"
    assert late["rows"][0]["nx"] == ["late"] and late["rows"][1]["nx"][0] == "filed"
    assert late["rows"][2]["nx"] == ["stale"]
    # ...and move on once it has (Feb 16 + 3 days).
    nxt = page.filing_calendar({"generated_at": "2027-02-20T12:00:00+00:00",
                                "as_of": "2026-12-31", "investors": investors})
    assert not nxt["open"] and nxt["q"] == "Q1'27" and nxt["due"] == "2027-05-17"
    # Archives from before filing dates were recorded: no card.
    assert page.filing_calendar({"generated_at": "2026-11-24T03:00:00+00:00", "as_of": "2026-09-30",
                                 "investors": [inv("X", "2026-09-30", [])]}) is None
    html = page.render({"generated_at": "2026-11-24T03:00:00+00:00", "as_of": "2026-09-30",
                        "investors": investors, "stocks": [{"cusip": "1", "issuer": "X", "detail": [
                            {"investor": "Buffett", "action": "ADD", "shares_delta": 1, "flow": 1,
                             "pct": 0.1}]}]})
    assert 'id="c-cal"' in html and "Q4&#x27;26 filings due Tue Feb 16, 2027" in html


if __name__ == "__main__":
    test_filing_deadlines_and_quarters()
    test_filing_timing_uses_first_filing()
    test_mark_stale_after_missed_deadline()
    test_filing_calendar_payload()
    test_infotable_parse_skips_options()
    test_aggregate_net_flow()
    test_ranking_order()
    test_estimated_flow_strips_price_moves()
    test_flow_and_pct_in_aggregate()
    test_normalize_value_units_thousands()
    test_mark_stale_and_quarter_label()
    test_page_payload_and_render()
    test_prior_weight_and_market_cap()
    test_history_cost_walk()
    test_history_splits_vs_crashes()
    test_history_series_and_helpers()
    test_history_backfill_breadth_first()
    test_cost_estimates_reach_dataset_and_page()
    print("all 13F tests passed")
