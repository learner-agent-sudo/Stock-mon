"""Offline tests for the investor track record (src/data_layer/track_record.py).

Yahoo can't be reached from CI sandboxes, so prices come from a fake
yfinance module serving synthetic daily closes.
"""
import math
import os
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["STOCKMON_USE_FIXTURE"] = "1"

import pandas as pd  # noqa: E402

from src.data_layer import holdings_13f as h13  # noqa: E402
from src.data_layer import track_record as tr  # noqa: E402
from src.data_layer.options_leaps import Fetcher  # noqa: E402

D = ["2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"]
FILED = {D[1]: "2025-08-14", D[2]: "2025-11-14", D[3]: "2026-02-13"}
CMAP = {"A": "AAA", "B": "BBB", "C": "CCC", "S": "SSS", "X": "ZZ", "Y": "ZZ", "N": "NNN",
        "M": "MMM", "L": "LLL", "K": "4I1", "T": "TTT", "F": "FFF", "G": "GGG"}


def _full(h):
    return {c: {"issuer": c, "shares": s, "value": v} for c, (s, v) in h.items()}


def _world():
    """Two stock-pickers over four quarters (D[0]..D[3]).

    P: exits A (1.1% of the book), cuts B to 40%, cuts S by 60% across a
    2-for-1 split, swaps CUSIP X for Y (same ticker: a re-listing), opens N
    (3.3%); later exits B below its cost and opens L and K (a foreign ticker).
    T (0.01%) and M (0.55%) are too small to count. Q holds S untouched
    through the split (its share count exactly doubles: the split evidence).
    """
    p = {
        D[0]: {"A": [110, 1100], "B": [1000, 10000], "C": [50, 1000], "S": [100, 10000],
               "T": [1, 10], "X": [200, 2000], "F": [7599, 75990]},
        D[1]: {"B": [400, 4000], "C": [50, 1000], "S": [80, 4000], "Y": [200, 2000],
               "N": [300, 3000], "M": [50, 500], "F": [7599, 75990]},
        D[2]: {"B": [400, 2400], "C": [50, 1000], "S": [80, 4400], "Y": [200, 2000],
               "N": [300, 3300], "M": [50, 500], "F": [7599, 75990]},
        D[3]: {"C": [50, 1000], "S": [80, 4400], "Y": [200, 2000], "N": [300, 3300],
               "M": [50, 500], "L": [500, 5000], "K": [300, 3000], "F": [7599, 75990]},
    }
    q = {
        D[0]: {"S": [1000, 100000], "G": [100, 1000]},
        D[1]: {"S": [2000, 100000], "G": [100, 1000]},
        D[2]: {"S": [2000, 110000], "G": [100, 1000], "B": [10, 60]},
        D[3]: {"S": [2000, 110000], "G": [100, 1000], "B": [10, 40]},
    }
    invs, hist = [], {}
    for cik, name, h in ((1, "P", p), (2, "Q", q)):
        inv = h13.InvestorHoldings(name=name, cik=cik)
        inv.as_of, inv.prior_as_of = D[3], D[2]
        inv.latest, inv.prior = _full(h[D[3]]), _full(h[D[2]])
        inv.filings = [
            {"report_date": D[3], "accession": f"{cik}-3", "filing_date": "2026-02-20", "first_filed": FILED[D[3]]},
            {"report_date": D[2], "accession": f"{cik}-2", "filing_date": FILED[D[2]], "first_filed": FILED[D[2]]},
            {"report_date": D[1], "accession": f"{cik}-1", "filing_date": "2025-08-20", "first_filed": "2025-08-20"},
        ]
        invs.append(inv)
        hist[str(cik)] = {"q": {d: {"a": f"{cik}-{k}", "h": h[d]} for k, d in enumerate(D[:2])},
                          "x": [], "old": [[D[1], f"{cik}-1", FILED[D[1]]]]}
    return invs, hist


def _days(start, end):
    d, out = date.fromisoformat(start), []
    while d.isoformat() <= end:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class FakeYF:
    """yfinance stand-in: Ticker(sym).history(start, end) over fixed closes."""

    def __init__(self, data):
        self.data, self.calls = data, []

    def Ticker(self, sym):  # noqa: N802 — yfinance's name
        outer = self

        class _T:
            def history(self, start=None, end=None, interval="1d", auto_adjust=True):
                assert interval == "1d" and auto_adjust is True
                outer.calls.append(sym)
                rows = [(d, c) for d, c in outer.data.get(sym, []) if start <= d < end]
                idx = pd.DatetimeIndex([pd.Timestamp(d) for d, _ in rows]).tz_localize("America/New_York")
                return pd.DataFrame({"Close": [c for _, c in rows]}, index=idx)
        return _T()


def _prices(end):
    cal = _days("2025-06-02", end)
    g = lambda base, step: [(d, base * step ** i) for i, d in enumerate(cal)]  # noqa: E731
    return {"SPY": g(100.0, 1.001), "AAA": g(10.0, 0.999), "BBB": g(10.0, 0.998),
            "SSS": g(50.0, 1.003), "NNN": g(10.0, 1.002), "CCC": g(20.0, 1.0)}


class MemCache:
    def __init__(self):
        self.data = {"r": {}, "miss": {}}

    def install(self):
        import copy
        tr.load_cache = lambda: copy.deepcopy(self.data)
        tr.save_cache = lambda c: setattr(self, "data", copy.deepcopy(c))


def _run(yf, today, budget=60, **kw):
    invs, hist = _world()
    return tr.build_track(invs, dict(CMAP), budget_sec=budget, fetcher=Fetcher(pause=0),
                          yf_module=yf, today=date.fromisoformat(today), hist=hist, **kw)


def test_symbols_and_filed_dates():
    assert tr.yahoo_symbol("BRK/B") == "BRK-B" and tr.yahoo_symbol("bf.b") == "BF-B"
    assert tr.yahoo_symbol("AAPL") == "AAPL" and tr.yahoo_symbol("LEN-B") == "LEN-B"
    for bad in ("MLB1", "ATVIEUR", "4I1", "T7D", "", None, "BRK/BBB"):
        assert tr.yahoo_symbol(bad) is None, bad
    invs, hist = _world()
    fd = tr.filed_dates(invs[0], hist["1"])
    # The earliest filing for a quarter wins, from EDGAR's list or an older page.
    assert fd == {D[3]: FILED[D[3]], D[2]: FILED[D[2]], D[1]: FILED[D[1]]}
    invs[0].filings.append({"report_date": D[0], "filing_date": "2024-01-01"})   # before the quarter: junk
    assert D[0] not in tr.filed_dates(invs[0], hist["1"])


def test_decisions_from_history():
    invs, hist = _world()
    ev, changes = tr.decisions(invs, hist, CMAP)
    got = sorted((e["i"], e["rd"], e["k"], e["c"]) for e in ev)
    assert got == sorted([
        ("P", D[1], "EXIT", "A"), ("P", D[1], "CUT", "B"), ("P", D[1], "CUT", "S"), ("P", D[1], "NEW", "N"),
        ("P", D[3], "EXIT", "B"), ("P", D[3], "NEW", "L"), ("P", D[3], "NEW", "K"),
    ]), got
    assert changes == 2                                 # X -> Y: neither an exit nor a buy
    by = {(e["rd"], e["c"]): e for e in ev}
    a = by[(D[1], "A")]
    assert a["f"] == FILED[D[1]] and not a["latest"] and math.isclose(a["w0"], 1100 / 100100, rel_tol=1e-3)
    assert a["t"] == "AAA" and a["s"] == "AAA"
    b = by[(D[3], "B")]
    # Held since the first quarter (cost 10, flagged "pre"), sold at 4-6: a loss.
    assert b["latest"] and b["loss"] is True and b["pre"] is True and math.isclose(b["pnl"], -0.5)
    assert by[(D[1], "S")]["k"] == "CUT"                # 100 -> 80 shares, but 200 after the split
    assert by[(D[3], "K")]["s"] is None and by[(D[3], "K")]["t"] == "4I1"
    assert "pnl" not in by[(D[3], "L")]                 # a new buy has no cost to compare with
    # Q's doubled share count is the split itself, not a trade.
    assert not [e for e in ev if e["i"] == "Q"]


def test_measure_returns_in_spy_days():
    cal = _days("2025-01-01", "2026-06-30")
    bench = [(d, 100 * 1.001 ** i) for i, d in enumerate(cal)]
    stock = [(d, 50 * 1.002 ** i) for i, d in enumerate(cal)]
    r = tr.measure("2025-02-14", stock, bench)          # a Friday: anchored on Monday's close
    assert r["a"] == "2025-02-17"
    ia = cal.index("2025-02-17")
    for x, h in zip(r["x"], tr.HORIZONS):
        assert ia + h < len(cal)
        assert math.isclose(x[0], 1.002 ** h - 1, rel_tol=1e-3) and math.isclose(x[1], 1.001 ** h - 1, rel_tol=1e-3)
    assert tr.excess(r["x"][0]) > 0
    # Not reached yet: pending (None), finished later; due once SPY gets there.
    late = tr.measure("2026-03-02", stock, bench, latest=True)
    assert late["x"][0] is not None and late["x"][1] is None and late["x"][2] is None
    assert not tr._done(late) and not tr._due(late, bench)
    more = bench + [(d, 1.0) for d in _days("2026-07-01", "2026-09-30")]
    assert tr._due(late, more)
    now = late["now"]
    assert now[2] == cal[-1] and now[3] == len(cal) - 1 - cal.index(late["a"])
    assert math.isclose(now[0], 1.002 ** now[3] - 1, rel_tol=1e-3)
    # A reused ticker (no trading before the filing) or no close on the anchor day: never.
    assert tr.measure("2025-02-14", [p for p in stock if p[0] > "2025-03-01"], bench) == {"a": None}
    assert tr.measure("2025-02-14", [p for p in stock if p[0] != "2025-02-17"], bench) == {"a": None}
    # Stopped trading a month after the anchor: every horizon is gone for good.
    gone = tr.measure("2025-02-14", [p for p in stock if p[0] <= "2025-03-20"], bench)
    assert gone["x"] == [False, False, False] and tr._done(gone)
    # No trading day after the filing yet: nothing to say.
    assert tr.measure(cal[-1], stock, bench) is None


def test_verdicts_and_summary():
    assert tr.verdict(7, 7, [0.5] * 7) == ("few", None)
    assert tr.verdict(20, 15, [0.5] * 20)[0] == "strong"       # z 2.24
    assert tr.verdict(20, 13, [0.5] * 20)[0] == "some"         # z 1.34
    assert tr.verdict(20, 12, [0.5] * 20)[0] == "none"         # z 0.89
    assert tr.verdict(20, 5, [0.5] * 20)[0] == "opposite"      # z -2.24
    evs = []
    for k in range(10):
        evs.append({"i": "P", "k": "EXIT", "s": f"S{k}", "f": f"2025-01-{k + 1:02d}", "rd": D[3],
                    "ex": [-0.1 if k < 9 else 0.1, None, None]})
        evs.append({"i": "Q", "k": "NEW", "s": f"T{k}", "f": "2025-01-01", "rd": D[3],
                    "ex": [0.2 if k < 3 else -0.2, None, None]})
    evs.append({"i": "Q", "k": "EXIT", "s": "S0", "f": "2025-01-01", "rd": D[3], "ex": [-0.1, None, None], "loss": True})
    base, per, pooled = tr.summarize(evs)
    # Base: unique (symbol, filing) pairs — S0 counted once — 9 + 7 of 20 lagged.
    assert base[0] == [0.8, 20] and base[1] == [None, 0]
    n, hits, med, exp, z, v = per["P"]["sell"][0]
    # 90% of P's sales lagged SPY, but so did 80% of everything: z 0.79, no clear edge.
    assert (n, hits, med, exp) == (10, 9, -0.1, 8.0) and v == "none" and z == 0.79
    # Q's ten buys all came in one filing: counted, but too few filings to judge.
    assert per["Q"]["buy"][0][:2] == [10, 3] and per["Q"]["buy"][0][3] == 2.0   # 20% of stocks beat SPY
    assert per["Q"]["buy"][0][4:] == [None, "few"]
    assert per["Q"]["loss"][0][:2] == [1, 1] and per["Q"]["loss"][0][5] == "few"
    assert pooled["sell"][0][:2] == [11, 10]


def test_verdict_counts_a_filing_as_one_bundle():
    # 20 decisions in 4 filings of 5 that each came out all right or all wrong:
    # 15 of 20 against 10 expected looks strong (z 2.24) if they were
    # independent, but it's 3 good filings and 1 bad one.
    ps, hs, keys = [0.5] * 20, [k < 15 for k in range(20)], [k // 5 for k in range(20)]
    assert tr.verdict(20, 15, ps)[0] == "strong"
    assert tr.verdict(20, 15, ps, hs, keys) == ("some", 1.0)
    # Outcomes mixed within each filing: no penalty, same as independent.
    mixed = [k % 4 != 3 for k in range(20)]                     # 15 hits, spread evenly
    assert tr.verdict(20, 15, ps, mixed, keys) == tr.verdict(20, 15, ps)
    # Everything from two filings: too few to judge, however many decisions.
    assert tr.verdict(20, 18, ps, [k < 18 for k in range(20)], [k % 2 for k in range(20)]) == ("few", None)


def test_base_rate_is_matched_by_quarter():
    # Quarter 1: 90% of stocks lagged SPY; quarter 2: 10%. P sold 20 stocks in
    # quarter 1 and 18 of them lagged — what any 20 stocks did then. Against
    # the all-years base (50%) that would look like a strong signal.
    evs = []
    for k in range(40):
        q1 = k < 20
        lagged = (k < 18) if q1 else (k < 24)
        evs.append({"i": "P" if q1 else "Q", "k": "EXIT", "s": f"S{k}", "f": f"2025-0{5 if q1 else 8}-1{k % 4}",
                    "rd": D[0] if q1 else D[1], "ex": [-0.1 if lagged else 0.1, None, None]})
    base, per, _ = tr.summarize(evs)
    assert base[0] == [0.55, 40]
    n, hits, _, exp, z, v = per["P"]["sell"][0]
    assert (n, hits, exp, z, v) == (20, 18, 18.0, 0.0, "none")
    assert tr.verdict(20, 18, [0.55] * 20)[0] == "strong"      # what the all-years base would say


def test_build_track_cache_backoff_and_budget():
    mem = MemCache()
    mem.install()
    yf = FakeYF(_prices("2026-02-27"))
    t = _run(yf, "2026-03-01")
    assert yf.calls[0] == "SPY"
    # Latest filing first, then older ones; LLL isn't on Yahoo (empty answer).
    assert set(yf.calls[1:3]) == {"BBB", "LLL"} and set(yf.calls[3:]) == {"SSS", "NNN", "AAA"}, yf.calls
    assert len(yf.calls) == 6                                      # one request per symbol
    cov = t["coverage"]
    assert cov["events"] == 7 and cov["no_symbol"] == 1 and cov["no_price"] == 1 and cov["priced"] == 5
    assert cov["pending"] == 0 and cov["cusip_changes"] == 2 and cov["graded"] == [4, 4, 0]
    ev = {(e["rd"], e["c"]): e for e in t["events"]}
    assert ev[(D[1], "A")]["a"] == "2025-08-15" and ev[(D[1], "A")]["ex"][0] < 0
    assert ev[(D[1], "N")]["ex"][0] > 0 and ev[(D[1], "S")]["ex"][0] > 0
    b = ev[(D[3], "B")]
    assert b["a"] == "2026-02-16" and b["ex"] == [None, None, None] and b["now"][2] == "2026-02-27"
    assert t["events"][0]["f"] == FILED[D[3]]                      # newest filing first
    assert mem.data["miss"] == {"LLL": ["2026-03-01", 1]}
    assert t["px_asof"] == "2026-02-27" and t["base"][0][1] == 4

    # Same day again: only the latest filing's "since filed" moves on.
    yf.calls.clear()
    _run(yf, "2026-03-01")
    assert yf.calls == ["SPY", "BBB"]
    # A month later the empty symbol is tried again; a second miss doubles the wait.
    yf.calls.clear()
    _run(yf, "2026-03-30")
    assert yf.calls[0] == "SPY" and sorted(yf.calls[1:]) == ["BBB", "LLL"]
    assert mem.data["miss"]["LLL"] == ["2026-03-30", 2]
    yf.calls.clear()
    _run(yf, "2026-05-01")
    assert "LLL" not in yf.calls

    # Six months on: the 12-month horizons of the older filing come due.
    yf2 = FakeYF(_prices("2026-08-31"))
    t = _run(yf2, "2026-09-01")
    assert sorted(yf2.calls[1:]) == ["AAA", "BBB", "LLL", "NNN", "SSS"]
    assert t["coverage"]["graded"][2] == 4
    yf2.calls.clear()
    _run(yf2, "2026-09-01")
    assert yf2.calls == ["SPY", "BBB"]                             # finished pairs aren't fetched again


def test_build_track_when_yahoo_refuses():
    # SPY comes back empty: stop at once, record no misses.
    mem = MemCache()
    mem.install()
    yf = FakeYF({k: v for k, v in _prices("2026-02-27").items() if k != "SPY"})
    t = _run(yf, "2026-03-01")
    assert yf.calls == ["SPY"] and mem.data["miss"] == {} and t["coverage"]["pending"] == 6
    assert sum(1 for e in t["events"] if e.get("pending")) == 6     # the page shows "…", not "no price"
    # Every symbol empty: after EMPTY_STOP in a row, undo those misses and stop.
    saved = tr.EMPTY_STOP
    tr.EMPTY_STOP = 2
    try:
        mem.data["miss"] = {"SSS": ["2025-01-01", 3]}
        yf = FakeYF({"SPY": _prices("2026-02-27")["SPY"]})
        t = _run(yf, "2026-03-01")
        assert yf.calls[0] == "SPY" and sorted(yf.calls[1:]) == ["BBB", "LLL"]
        assert mem.data["miss"] == {"SSS": ["2025-01-01", 3]}
        assert t["coverage"]["pending"] == 5 and t["coverage"]["no_price"] == 1
        assert not [e for e in t["events"] if e["s"] == "SSS" and e.get("pending")]   # a known miss
    finally:
        tr.EMPTY_STOP = saved
    # No time left: SPY only, the rest waits for the next run.
    mem.data = {"r": {}, "miss": {}}
    yf = FakeYF(_prices("2026-02-27"))
    t = _run(yf, "2026-03-01", budget=0)
    assert yf.calls == ["SPY"] and t["coverage"]["pending"] == 6


def test_no_filing_date_and_fixture_mode():
    mem = MemCache()
    mem.install()
    invs, hist = _world()
    for inv in invs:
        inv.filings = [f for f in inv.filings if f["report_date"] != D[1]]
    hist["1"]["old"] = []
    t = tr.build_track(invs, dict(CMAP), hist=hist, today=date(2026, 3, 1))
    # Fixture mode without a yfinance stand-in: decisions, no prices, no fetching.
    assert t["coverage"]["no_filed"] == 4 and t["coverage"]["events"] == 3
    assert t["coverage"]["pending"] == 2 and all(e["ex"] == [None, None, None] for e in t["events"])


def test_dataset_and_archive():
    import contextlib
    import io
    import importlib.util
    before = h13.HOLDINGS_CACHE_PATH.read_bytes() if h13.HOLDINGS_CACHE_PATH.exists() else None
    with contextlib.redirect_stdout(io.StringIO()):
        ds = h13.build_dataset(set(), {})
    if before is not None:
        assert h13.HOLDINGS_CACHE_PATH.read_bytes() == before        # the offline build leaves data/ alone
    assert isinstance(ds["track"], dict) and ds["track"]["labels"] == ["3m", "6m", "12m"]
    assert all("prior_filed" in i for i in ds["investors"])
    spec = importlib.util.spec_from_file_location(
        "run13f", Path(__file__).resolve().parent.parent / "scripts" / "run_13f_to_html.py")
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    full = {"stocks": [], "track": {"base": [[0.5, 10]], "events": [{"i": "P"}], "coverage": {"events": 1}}}
    arch = run.archive_copy(full)
    assert "events" not in arch["track"] and arch["track"]["base"] == [[0.5, 10]]
    assert full["track"]["events"] == [{"i": "P"}]                  # the page still gets them
    assert run.archive_copy({"track": None}) == {"track": None}


if __name__ == "__main__":
    test_symbols_and_filed_dates()
    test_decisions_from_history()
    test_measure_returns_in_spy_days()
    test_verdicts_and_summary()
    test_verdict_counts_a_filing_as_one_bundle()
    test_base_rate_is_matched_by_quarter()
    test_build_track_cache_backoff_and_budget()
    test_build_track_when_yahoo_refuses()
    test_no_filing_date_and_fixture_mode()
    test_dataset_and_archive()
    print("all track tests passed")
