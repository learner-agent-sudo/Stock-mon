"""Offline tests for the long-call screener (no network).

Run: python3 tests/test_options.py
"""
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.data_layer import options_leaps as ol  # noqa: E402
from src.output import lockbox, options_page  # noqa: E402

NOW = datetime(2026, 12, 2, 22, 30, tzinfo=timezone.utc)      # Wed evening, after the close
TODAY = date(2026, 12, 2)


def test_owner_formulas():
    # Excel DATEDIF(start, end, "M"): plain day-number comparison, no month-end rule.
    cases = [((2026, 11, 30), (2029, 1, 19), 25), ((2026, 11, 30), (2028, 1, 21), 13),
             ((2026, 12, 19), (2029, 1, 19), 25), ((2026, 12, 20), (2029, 1, 19), 24),
             ((2023, 1, 31), (2023, 2, 28), 0), ((2023, 3, 31), (2023, 4, 30), 0),
             ((2024, 1, 31), (2024, 2, 29), 0), ((2028, 2, 29), (2029, 2, 28), 11),
             ((2027, 1, 31), (2027, 6, 30), 4), ((2026, 12, 2), (2026, 12, 2), 0),
             ((2026, 12, 2), (2028, 12, 15), 24)]
    for a, b, m in cases:
        assert ol.datedif_months(date(*a), date(*b)) == m, (a, b)
    assert ol.datedif_months(date(2026, 12, 2), date(2026, 12, 1)) is None     # #NUM!
    assert abs(ol.benchmark(24) - 0.08) < 1e-12 and abs(ol.benchmark(30) - 0.10) < 1e-12
    # The owner's worked example: stock 100, strike 60, last 45 -> 5%.
    assert abs(ol.cost_pct(45, 100, 60) - 0.05) < 1e-12
    # Out of the money: 17 + (110 - 100) = 27% to break even.
    assert abs(ol.cost_pct(17, 100, 110) - 0.27) < 1e-12


def test_contracts():
    assert ol.contract_ok("BRKB290119C00400000", "BRK-B", "2029-01-19")
    assert ol.contract_ok("AAPL290119C00200000", "AAPL", "2029-01-19")
    assert not ol.contract_ok("AAPL1290119C00200000", "AAPL", "2029-01-19")   # adjusted
    assert not ol.contract_ok("AAPL290119P00200000", "AAPL", "2029-01-19")    # put
    assert not ol.contract_ok("AAPL281215C00200000", "AAPL", "2029-01-19")    # other expiry
    assert not ol.contract_ok(None, "AAPL", "2029-01-19")
    rows = [{"symbol": "AAPL", "exchange": "US", "category": "HOLDING", "description": "Apple"},
            {"symbol": "ENB.TO", "exchange": "TSX", "category": "HOLDING", "description": "Enbridge"},
            {"symbol": "0700.HK", "exchange": "", "category": "WATCHLIST", "description": ""},
            {"symbol": "MSFT", "exchange": "", "category": "WATCHLIST", "description": "Microsoft"}]
    assert ol.us_symbols([_Row(r) for r in rows]) == [("AAPL", "H", "Apple"), ("MSFT", "W", "Microsoft")]


class _Row(dict):
    def keys(self):  # like sqlite3.Row
        return list(super().keys())


def test_cutoff():
    b = 0.0833
    rows = [{"k": k, "cost": c, "old": False} for k, c in [(60, .062), (65, .073), (70, .086), (75, .07)]]
    c = ol.cutoff(rows, b)
    assert c["cut"]["k"] == 65 and c["odd"] == [75] and c["best"]["k"] == 60
    assert c["top"] is c["cut"] and c["kind"] == "cut"
    # An old trade neither sets nor breaks the cut-off...
    rows = [{"k": 60, "cost": .062, "old": False}, {"k": 65, "cost": .20, "old": True},
            {"k": 70, "cost": .08, "old": False}, {"k": 80, "cost": .11, "old": False}]
    assert ol.cutoff(rows, b)["cut"]["k"] == 70
    # ...unless every trade is old; then the stock passes, but only "weak".
    rows = [{"k": 60, "cost": .05, "old": True}, {"k": 70, "cost": .09, "old": True}]
    c = ol.cutoff(rows, b)
    assert c["cut"]["k"] == 60 and c["kind"] == "weak"
    c = ol.cutoff([{"k": 60, "cost": .09, "old": False}], b)
    assert c["cut"] is None and c["top"] is None and c["kind"] == "none"
    # The owner's rule counts any last trade: a deep strike that passes on an
    # old trade still makes the stock pass, even when fresh trades fail.
    rows = [{"k": 30, "cost": .02, "old": True}, {"k": 60, "cost": .09, "old": False},
            {"k": 70, "cost": .10, "old": False}]
    c = ol.cutoff(rows, b)
    assert c["cut"] is None and c["top"]["k"] == 30 and c["kind"] == "weak" and c["best"]["k"] == 30
    # Fresh passes above a fresh fail: out of line, also "weak".
    rows = [{"k": 40, "cost": .09, "old": False}, {"k": 60, "cost": .062, "old": False},
            {"k": 65, "cost": .073, "old": False}]
    c = ol.cutoff(rows, b)
    assert c["odd"] == [60, 65] and c["top"]["k"] == 65 and c["kind"] == "weak"


# ---- a fake yfinance -------------------------------------------------------

def _calls(sym, exp, rows):
    ymd = exp[2:4] + exp[5:7] + exp[8:10]
    recs = []
    for k, last, traded, extra in rows:
        recs.append({"contractSymbol": extra.get("cs") or f"{sym.replace('-', '')}{ymd}C{int(k * 1000):08d}",
                     "strike": k, "lastPrice": last,
                     "lastTradeDate": pd.Timestamp(traded, tz="UTC") if traded else pd.NaT,
                     "bid": extra.get("bid", float("nan")), "ask": extra.get("ask", float("nan")),
                     "volume": extra.get("vol", float("nan")), "openInterest": extra.get("oi", 0)})
    return pd.DataFrame(recs)


class _Chain:
    def __init__(self, calls, und):
        self.calls, self.underlying, self.puts = calls, und, None


UND = {"regularMarketPrice": 100.0, "marketState": "POST", "trailingAnnualDividendRate": 2.0,
       "currency": "USD", "regularMarketTime": int(datetime(2026, 12, 2, 21, 0, tzinfo=timezone.utc).timestamp())}

MARKET = {
    "AAPL": {"exps": ["2026-12-18", "2028-12-15", "2029-01-19"], "rows": [
        (40, 61.0, "2026-12-02 18:00", {"vol": 3, "oi": 50, "bid": 60.5, "ask": 61.5}),
        (60, 46.2, "2026-12-02 19:00", {}),
        (65, 42.3, "2026-12-01 19:00", {}),
        (70, 38.6, "2026-12-02 19:00", {}),
        (75, 33.0, "2026-11-02 19:00", {}),          # a month old, cheap-looking
        (80, 0.0, None, {}),                         # never traded
        (90, 20.0, "2026-12-02 19:00", {"cs": "AAPL1290119C00090000"}),   # adjusted
        (130, 5.0, "2026-12-02 19:00", {}),          # > 1.15x the price: left out
    ]},
    "SHORT": {"exps": ["2027-01-15", "2028-06-16"]},
    "NONE": {"exps": []},
    "FLAKY": {"exps": ["2029-01-19"], "rows": [(50, 51.0, "2026-12-02 19:00", {})], "fail_first": True},
}


class _FakeYF:
    def __init__(self):
        self.calls = 0
        self.failed = set()

    def Ticker(self, sym):  # noqa: N802 — mimics yfinance
        fake = self

        class T:
            @property
            def options(self):
                fake.calls += 1
                m = MARKET[sym]
                if m.get("fail_first") and sym not in fake.failed:
                    fake.failed.add(sym)
                    raise RuntimeError("Yahoo hiccup")
                return tuple(m["exps"])

            def option_chain(self, exp):
                fake.calls += 1
                return _Chain(_calls(sym, exp, MARKET[sym]["rows"]), dict(UND))

            def history(self, **kw):
                fake.calls += 1
                idx = pd.DatetimeIndex(["2026-11-02", "2026-12-01", "2026-12-02"]).tz_localize("America/New_York")
                return pd.DataFrame({"Close": [92.0, 98.0, 100.0]}, index=idx)
        return T()


def _dataset(symbols=None):
    syms = symbols or [("AAPL", "H", "Apple Inc."), ("SHORT", "W", ""), ("NONE", "W", ""), ("FLAKY", "H", "")]
    return ol.build_dataset(syms, now=NOW, yf_module=_FakeYF(), fetcher=ol.Fetcher(pause=0), retry_pause=0)


def test_fetch_and_evaluate():
    ds = _dataset()
    by = {s["s"]: s for s in ds["stocks"]}
    assert ds["counts"] == {"ok": 2, "short": 1, "none": 1, "error": 0}     # FLAKY recovered on retry
    a = by["AAPL"]
    assert a["x"] == "2029-01-19" and a["m"] == 25 and a["p"] == 100.0 and a["dy"] == 0.02
    assert [r["k"] for r in a["rows"]] == [40, 60, 65, 70, 75]              # no 0-price, adjusted, far OTM
    r60 = a["rows"][1]
    assert r60["td"] == "2026-12-02" and r60["pc"] == 100.0 and r60["v"] is None and r60["oi"] == 0
    assert a["rows"][4]["pc"] == 92.0                                         # stock was 92 a month ago
    # 25 months -> 8.333%; 60: 6.2% and 65: 7.3% pass, 70: 8.6% fails; 75 (7%) is
    # a month-old trade, so it can't extend the cut-off.
    assert abs(a["bench"] - 0.08 / 24 * 25) < 1e-12 and a["cut"] == 65 and a["odd"] == []
    assert a["kind"] == "cut"
    assert by["SHORT"]["status"] == "short" and by["SHORT"]["m"] == 18
    assert ds["snapshot"].startswith("2026-12-02T21:00")


def test_stopped_run_still_renders():
    """Yahoo rate limits stop the run partway: the rest are errors, and the
    page still builds."""
    syms = [("AAPL", "H", "Apple Inc."), ("SHORT", "W", ""), ("NONE", "W", "")]
    f = ol.Fetcher(pause=0)
    real = ol.fetch_symbol

    def fetch(sym, today, fetcher, yf_module=None):
        if sym != "AAPL":
            fetcher.stopped = True
            return {"status": "error", "why": "expiries: YFRateLimitError"}
        return real(sym, today, fetcher, yf_module)
    ol.fetch_symbol = fetch
    try:
        ds = ol.build_dataset(syms, now=NOW, yf_module=_FakeYF(), fetcher=f, retry_pause=0)
    finally:
        ol.fetch_symbol = real
    assert ds["stopped"] and ds["counts"] == {"ok": 1, "short": 0, "none": 0, "error": 2}
    pub, priv = lockbox.new_keypair()
    html = options_page.render(ds, pub)
    box = json.loads(html.split('<script type="application/json" id="box">')[1].split("</script>")[0])
    assert [e[0] for e in lockbox.open_box(box, priv)["err"]] == ["SHORT", "NONE"]


def test_lock_and_page():
    ds = _dataset()
    pub, priv = lockbox.new_keypair()
    html = options_page.render(ds, pub)
    # Nothing readable outside the sealed box (names have spaces/dots, which
    # base64 can't contain).
    assert "Apple Inc." not in html and "2029-01-19" not in html and 'id="box"' in html
    box = json.loads(html.split('<script type="application/json" id="box">')[1].split("</script>")[0])
    data = lockbox.open_box(box, priv)
    st = {s["s"]: s for s in data["st"]}
    assert set(st) == {"AAPL", "FLAKY"} and data["short"] == [["SHORT", "2028-06-16", 18]]
    assert data["none"] == ["NONE"] and data["rule"]["rate"] == 0.08 and data["rule"]["per"] == 24
    assert st["AAPL"]["k"][1] == [60, 46.2, "2026-12-02", None, 0, None, None, 100.0]
    assert st["AAPL"]["pd"] == "2026-12-02"
    # A different key can't open it.
    _, other = lockbox.new_keypair()
    try:
        lockbox.open_box(box, other)
        raise AssertionError("opened with the wrong key")
    except Exception as exc:  # noqa: BLE001
        assert "opened" not in str(exc)
    status = json.loads(options_page.render_status(ds))
    assert status["counts"]["ok"] == 2 and "stocks" not in status


def test_build_script_floor_and_skip():
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_opt", ROOT / "scripts" / "run_options_to_html.py")
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        run.DOCS, run.STATUS = tmp, tmp / "options-status.json"
        run.PUBKEY = tmp / "pub.txt"
        run.PUBKEY.write_text(lockbox.new_keypair()[0])
        saved = run.db.init_schema, run.db.get_active_stocks, run.options_leaps.build_dataset
        run.db.init_schema = lambda: None
        run.db.get_active_stocks = lambda: [_Row({"symbol": s, "exchange": "US", "category": "HOLDING",
                                                  "description": ""}) for s in ("AAPL", "SHORT", "NONE", "FLAKY")]
        ds = _dataset()
        run.options_leaps.build_dataset = lambda syms: json.loads(json.dumps(ds))
        out = tmp / "gh_out"
        os.environ["GITHUB_OUTPUT"] = str(out)
        os.environ.pop("FORCE", None)
        try:
            with redirect_stdout(io.StringIO()):
                assert run.main() == 0
            assert (tmp / "options.html").exists() and out.read_text().strip().endswith("changed=true")
            with redirect_stdout(io.StringIO()) as buf:                       # same prices again
                assert run.main() == 0
            assert "No new prices" in buf.getvalue() and out.read_text().strip().endswith("changed=false")
            os.environ["FORCE"] = "1"
            with redirect_stdout(io.StringIO()):
                assert run.main() == 0
            assert out.read_text().strip().endswith("changed=true")
            # Yahoo blocking: everything comes back empty -> keep the old page.
            bad = json.loads(json.dumps(ds))
            bad["counts"] = {"ok": 0, "short": 0, "none": 4, "error": 0}
            run.options_leaps.build_dataset = lambda syms: bad
            before = (tmp / "options.html").read_text()
            with redirect_stdout(io.StringIO()) as buf:
                assert run.main() == 1
            assert "keeping the previous page" in buf.getvalue()
            assert (tmp / "options.html").read_text() == before

            # A run cut short (same close, fewer stocks) is published, and
            # the backup slot that reaches everyone replaces it.
            os.environ.pop("FORCE", None)
            full = json.loads(json.dumps(ds))
            full["us_symbols"] = 10
            full["counts"] = {"ok": 8, "short": 1, "none": 1, "error": 0}
            nxt = json.loads(json.dumps(full))                  # the next day, complete
            nxt["snapshot"] = "2026-12-03T21:00:00+00:00"
            part = json.loads(json.dumps(nxt))                  # the next day, cut short
            part["counts"], part["stopped"] = {"ok": 5, "short": 1, "none": 0, "error": 4}, True
            many = [_Row({"symbol": f"S{i}", "exchange": "US", "category": "HOLDING", "description": ""})
                    for i in range(10)]
            run.db.get_active_stocks = lambda: many
            for d, rc, changed in [(full, 0, "true"), (part, 0, "true"), (nxt, 0, "true"), (nxt, 0, "false")]:
                run.options_leaps.build_dataset = lambda syms, d=d: json.loads(json.dumps(d))
                with redirect_stdout(io.StringIO()):
                    assert run.main() == rc
                assert out.read_text().strip().endswith("changed=" + changed), d["counts"]

            # The owner halves the list (10 -> 5 stocks, all reached; 9 before):
            # judged by share, not by count.
            small = json.loads(json.dumps(full))
            small["us_symbols"], small["counts"] = 5, {"ok": 4, "short": 1, "none": 0, "error": 0}
            small["snapshot"] = "2026-12-04T21:00:00+00:00"
            run.db.get_active_stocks = lambda: many[:5]
            run.options_leaps.build_dataset = lambda syms: json.loads(json.dumps(small))
            with redirect_stdout(io.StringIO()):
                assert run.main() == 0
            assert out.read_text().strip().endswith("changed=true")

            # Half reached, under 60% of the last build's share (all): a
            # scheduled run keeps the old page; a manual run publishes it.
            low = json.loads(json.dumps(small))
            low["us_symbols"], low["counts"] = 4, {"ok": 2, "short": 0, "none": 2, "error": 0}
            low["snapshot"] = "2026-12-05T21:00:00+00:00"
            run.db.get_active_stocks = lambda: many[:4]
            run.options_leaps.build_dataset = lambda syms: json.loads(json.dumps(low))
            prev_status = run.STATUS.read_text()
            with redirect_stdout(io.StringIO()) as buf:
                assert run.main() == 1
            assert "keeping the previous page" in buf.getvalue() and run.STATUS.read_text() == prev_status
            os.environ["FORCE"] = "1"
            with redirect_stdout(io.StringIO()):
                assert run.main() == 0
            assert out.read_text().strip().endswith("changed=true")
        finally:
            run.db.init_schema, run.db.get_active_stocks, run.options_leaps.build_dataset = saved
            os.environ.pop("GITHUB_OUTPUT", None)
            os.environ.pop("FORCE", None)


if __name__ == "__main__":
    test_owner_formulas()
    test_contracts()
    test_cutoff()
    test_fetch_and_evaluate()
    test_stopped_run_still_renders()
    test_lock_and_page()
    test_build_script_floor_and_skip()
    print("all options tests passed")
