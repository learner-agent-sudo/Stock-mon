"""Offline tests for the CUSIP -> ticker lookup (OpenFIGI and the clock are faked)."""
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.pop("STOCKMON_USE_FIXTURE", None)

from src.data_layer import holdings_13f as h  # noqa: E402

# What OpenFIGI knows, per CUSIP: every listing, in its own (arbitrary) order.
LISTINGS = {
    "92343V104": [  # Verizon: Frankfurt's line comes first, and its ticker is "BAC"
        {"ticker": "BAC", "exchCode": "GF", "marketSector": "Equity"},
        {"ticker": "VZ", "exchCode": "US", "marketSector": "Equity"},
        {"ticker": "VZ", "exchCode": "UN", "marketSector": "Equity"}],
    "060505104": [{"ticker": "BAC", "exchCode": "US", "marketSector": "Equity"}],
    "87971M103": [  # TELUS: Toronto's "T" and NYSE's "TU", no composite line
        {"ticker": "T", "exchCode": "CT", "marketSector": "Equity"},
        {"ticker": "TU", "exchCode": "UN", "marketSector": "Equity"}],
    "00827TAB4": [{"ticker": "AFRM 0 11/15/26", "exchCode": None, "marketSector": "Corp"}],
    "D1668R123": [{"ticker": "DAI", "exchCode": "GR", "marketSector": "Equity"}],  # abroad only
    "BADCUSIP1": None,  # OpenFIGI answers this one with an error
    # US stocks whose US lines OpenFIGI's CUSIP index lacks (as seen live):
    "053484101": [{"ticker": "AVBGBP", "exchCode": "ER", "marketSector": "Equity"},   # AvalonBay
                  {"ticker": "AVBEUR", "exchCode": "ER", "marketSector": "Equity"}],
    "00130H105": [{"ticker": "AES*", "exchCode": "MM", "marketSector": "Equity"},     # AES
                  {"ticker": "AES*", "exchCode": "MF", "marketSector": "Equity"},
                  {"ticker": "AESC", "exchCode": "AV", "marketSector": "Equity"},
                  {"ticker": "AESD", "exchCode": "PO", "marketSector": "Equity"}],
    "00912X302": [{"ticker": "ALGBP", "exchCode": "ER", "marketSector": "Equity"},    # Air Lease
                  {"ticker": "AL1EUR", "exchCode": "ER", "marketSector": "Equity"}],
    "09073M104": [{"ticker": "TE1", "exchCode": "GR", "marketSector": "Equity"},      # Bio-Techne
                  {"ticker": "TE1D", "exchCode": "PO", "marketSector": "Equity"}],
    "09073M999": [{"ticker": "TE1", "exchCode": "GR", "marketSector": "Equity"}],
    "00206R102": [{"ticker": "T", "exchCode": "US", "marketSector": "Equity"}],       # AT&T
    "87971M999": [{"ticker": "T*", "exchCode": "MM", "marketSector": "Equity"}],      # TELUS-like
    # A company's old CUSIP, after a reincorporation (new issuer number) or a
    # reverse split (same issuer, new issue number), has no US line any more.
    "30231G102": [{"ticker": "XOM*", "exchCode": "MM", "marketSector": "Equity"}],
    "30233Q108": [{"ticker": "XOM", "exchCode": "US", "marketSector": "Equity"}],
    "00162Q866": [{"ticker": "AMLPUSD", "exchCode": "XS", "marketSector": "Equity"},
                  {"ticker": "AMLPGBX", "exchCode": "XS", "marketSector": "Equity"},
                  {"ticker": "AMLP", "exchCode": "XJ", "marketSector": "Equity"}],
}


class FakeResp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


class FakeRequests:
    """OpenFIGI's mapping endpoint; `statuses` are HTTP answers to give first."""

    def __init__(self, statuses=()):
        self.calls, self.statuses = [], list(statuses)

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(json)
        if self.statuses and self.statuses[0] != 200:
            return FakeResp(self.statuses.pop(0), {"error": "Too Many Requests"})
        if self.statuses:
            self.statuses.pop(0)
        out = []
        for job in json:
            rows = LISTINGS.get(job["idValue"], [])
            if rows is None:
                out.append({"error": "Invalid idValue format."})
                continue
            if job.get("exchCode"):
                rows = [r for r in rows if r["exchCode"] == job["exchCode"]]
            out.append({"data": rows} if rows else {"warning": "No identifier found."})
        return FakeResp(200, out)


class Clock:
    def __init__(self):
        self.t, self.slept = 1000.0, []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


@contextlib.contextmanager
def faked(cache=None, checked=None, statuses=()):
    """Temp cache files, fake OpenFIGI and clock; yields (fake requests, clock, log)."""
    saved = (h.CUSIP_CACHE_PATH, h.CUSIP_CHECKED_PATH, h.requests, h.time)
    with tempfile.TemporaryDirectory() as d:
        h.CUSIP_CACHE_PATH, h.CUSIP_CHECKED_PATH = Path(d) / "map.json", Path(d) / "checked.json"
        if cache is not None:
            h.CUSIP_CACHE_PATH.write_text(json.dumps(cache))
        if checked is not None:
            h.CUSIP_CHECKED_PATH.write_text(json.dumps(checked))
        fake, clock, log = FakeRequests(statuses), Clock(), io.StringIO()
        h.requests, h.time = fake, clock
        try:
            with contextlib.redirect_stdout(log):
                yield fake, clock, log
        finally:
            h.CUSIP_CACHE_PATH, h.CUSIP_CHECKED_PATH, h.requests, h.time = saved


def test_pick_ticker_and_rows():
    assert h._pick_ticker(LISTINGS["92343V104"]) == "VZ"           # composite beats first
    assert h._pick_ticker(LISTINGS["87971M103"]) == "TU"           # else a US venue
    assert h._pick_ticker(LISTINGS["D1668R123"]) == ""             # a foreign-only stock: none
    assert h._pick_ticker(LISTINGS["00827TAB4"]) == "AFRM 0 11/15/26"  # a bond keeps its name
    assert h._pick_ticker([]) == ""
    # No US line: the US ticker foreign lines carry, never a German code.
    assert h._pick_ticker(LISTINGS["053484101"]) == "AVB"
    assert h._pick_ticker(LISTINGS["00130H105"]) == "AES"
    assert h._pick_ticker(LISTINGS["00912X302"]) == "AL"
    assert h._pick_ticker(LISTINGS["09073M104"]) == ""
    assert h._pick_ticker(LISTINGS["87971M999"]) == "T"
    assert h._pick_ticker(LISTINGS["87971M999"], taken=lambda t: t == "T") == ""
    assert [h._us_from_foreign(t) for t in ("AMLPUSD", "AMLPGBX", "ATKR*", "ABC2EUR", "TE1", "BAC", "USD", "VZEUR")] \
        == ["AMLP", "AMLP", "ATKR", "", "", "", "", "VZ"]
    assert h._figi_rows({"warning": "No identifier found."}) == []
    assert h._figi_rows({"error": "Invalid idValue format."}) is None
    assert h._figi_rows(None) is None
    assert h._figi_rows({"data": [{"ticker": "X"}, "junk"]}) == [{"ticker": "X"}]


def test_new_lookups_and_rechecks():
    old = {"92343V104": "BAC", "060505104": "BAC", "87971M103": "T", "594918104": "MSFT", "999999999": ""}
    want = {"92343V104", "060505104", "87971M103", "00827TAB4", "D1668R123", "BADCUSIP1", "999999999"}
    with faked(cache=old) as (fake, clock, log):
        out = h.resolve_cusip_tickers(want)
        checked = json.loads(h.CUSIP_CHECKED_PATH.read_text())
        saved = json.loads(h.CUSIP_CACHE_PATH.read_text())
    # One batch: new CUSIPs first, then old mappings likeliest-wrong first
    # (the two "BAC"s), then the rest. "" entries and unrequested ones wait.
    first = [j["idValue"] for j in fake.calls[0]]
    assert first == ["00827TAB4", "BADCUSIP1", "D1668R123", "060505104", "92343V104", "87971M103"]
    assert all(j["exchCode"] == "US" for j in fake.calls[0])
    # The ones with no US composite line are asked about again, all listings.
    assert [j["idValue"] for j in fake.calls[1]] == ["00827TAB4", "BADCUSIP1", "D1668R123", "87971M103"]
    assert all("exchCode" not in j for j in fake.calls[1]) and len(fake.calls) == 2
    assert out["92343V104"] == "VZ" and out["060505104"] == "BAC" and out["87971M103"] == "TU"
    assert out["00827TAB4"] == "AFRM 0 11/15/26" and out["D1668R123"] == ""
    assert "BADCUSIP1" not in out                     # an error isn't cached: asked again next run
    assert out["594918104"] == "MSFT" and out["999999999"] == ""
    assert saved == out
    assert checked == sorted(["00827TAB4", "D1668R123", "060505104", "92343V104", "87971M103"])
    assert "3 new CUSIP(s) looked up" not in log.getvalue()   # BADCUSIP1 wasn't
    assert "2 new CUSIP(s) looked up, 3 older mapping(s) re-checked against the US listing (2 changed)" in log.getvalue()
    assert "1 left for the next run" in log.getvalue()
    # Next run: only the failed one is asked about again.
    with faked(cache=out, checked=checked) as (fake, clock, log):
        again = h.resolve_cusip_tickers(want)
    assert [[j["idValue"] for j in c] for c in fake.calls] == [["BADCUSIP1"], ["BADCUSIP1"]]
    assert again == out
    # Within a rank, a higher priority goes first (the script: most-held stocks).
    with faked(cache={"060505104": "BAC1", "594918104": "MSFT", "87971M103": "T"}) as (fake, clock, log):
        h.resolve_cusip_tickers({"060505104", "594918104", "87971M103"}, priority={"87971M103": 5, "594918104": 2})
    assert [j["idValue"] for j in fake.calls[0]] == ["060505104", "87971M103", "594918104"]
    # Nothing to do: no request at all.
    with faked(cache=out, checked=checked + ["BADCUSIP1"]) as (fake, clock, log):
        h.resolve_cusip_tickers(want - {"BADCUSIP1"})
    assert fake.calls == [] and log.getvalue() == ""


def test_no_us_line_in_openfigi():
    old = {"053484101": "AVB", "09073M104": "TECH", "03463K737": "MBS", "00507V109": "ATVIEUR",
           "00206R102": "T", "87971M999": "T*", "004397105": "XEJ", "001234567": "ZZZ1",
           "30231G102": "XOM", "30233Q108": "XOM", "00162Q866": "AMLPUSD", "00162Q452": "AMLP",
           "03768E105": "APOEUR", "03769M106": "APO"}
    want = set(old) | {"00130H105", "00912X302", "09073M999"}
    with faked(cache=old, checked=["30233Q108", "00162Q452", "03769M106"]) as (fake, clock, log):
        out = h.resolve_cusip_tickers(want)
        checked = set(json.loads(h.CUSIP_CHECKED_PATH.read_text()))
    assert out["053484101"] == "AVB"      # from "AVBGBP"/"AVBEUR"
    assert out["00130H105"] == "AES"      # new: from BMV's "AES*"
    assert out["00912X302"] == "AL"       # "ALGBP" (not "AL1EUR")
    assert out["09073M104"] == "TECH"     # only German codes now: the old ticker stays
    assert out["09073M999"] == ""         # the same, with no old ticker to keep
    assert out["03463K737"] == "MBS"      # not found at all: the old ticker stays
    assert out["00507V109"] == "ATVI"     # ... or the one its old foreign line carried
    assert out["00206R102"] == "T"        # AT&T, from its US line
    assert out["87971M999"] == ""         # "T*" -> "T" is another issuer's (AT&T's): dropped
    assert out["004397105"] == "XEJ"      # can't tell this one is wrong: kept, as before
    assert out["001234567"] == ""         # an odd old ticker carrying nothing: dropped
    assert out["30231G102"] == "XOM"      # a sound old ticker stays, though a new CUSIP has it
    assert out["00162Q866"] == "AMLP"     # the same issuer's other CUSIP has AMLP: fine
    assert out["03768E105"] == ""         # another issuer's CUSIP has APO: can't tell, dropped
    assert checked == want                # all asked about, none to ask again


def test_budget_rate_limit_and_fixture_mode():
    many = {f"N{k:08d}" for k in range(25)}           # unknown to OpenFIGI
    with faked() as (fake, clock, log):
        out = h.resolve_cusip_tickers(many, max_budget_sec=3)
    # One batch of 10 fits (US ask, 2.6s pause, all-listings ask, 2.6s pause).
    assert len(out) == 10 and set(out.values()) == {""} and clock.slept == [2.6, 2.6]
    assert "15 left for the next run (budget 3s)" in log.getvalue()
    # A rate-limit answer is waited out once when there's time...
    with faked(statuses=[429]) as (fake, clock, log):
        out = h.resolve_cusip_tickers({"92343V104"})
    assert out == {"92343V104": "VZ"} and h.OPENFIGI_RETRY_SEC in clock.slept and len(fake.calls) == 2
    # ...else the batch falls back to all listings, still preferring the US line.
    with faked(statuses=[429]) as (fake, clock, log):
        out = h.resolve_cusip_tickers({"92343V104"}, max_budget_sec=30)
    assert out == {"92343V104": "VZ"} and h.OPENFIGI_RETRY_SEC not in clock.slept
    assert "the US-listing lookup failed for 1 batch(es)" in log.getvalue()
    # If OpenFIGI ever ignored the US filter, a foreign line still isn't taken.
    class IgnoresFilter(FakeRequests):
        def post(self, url, headers=None, json=None, timeout=None):
            return super().post(url, headers, [{k: v for k, v in j.items() if k != "exchCode"} for j in json], timeout)
    with faked() as (fake, clock, log):
        h.requests = IgnoresFilter()
        assert h.resolve_cusip_tickers({"92343V104", "87971M103"}) == {"92343V104": "VZ", "87971M103": "TU"}
    # Both refused: stop, cache nothing, mark nothing checked.
    with faked(cache={"92343V104": "BAC"}, statuses=[429, 429]) as (fake, clock, log):
        out = h.resolve_cusip_tickers({"92343V104"}, max_budget_sec=30)
        assert json.loads(h.CUSIP_CHECKED_PATH.read_text()) == []
    assert out == {"92343V104": "BAC"} and "1 left for the next run" in log.getvalue()
    # Fixture mode never calls out.
    os.environ["STOCKMON_USE_FIXTURE"] = "1"
    try:
        with faked(cache={"92343V104": "BAC"}) as (fake, clock, log):
            assert h.resolve_cusip_tickers({"92343V104", "D1668R123"}) == {"92343V104": "BAC"}
        assert fake.calls == []
    finally:
        os.environ.pop("STOCKMON_USE_FIXTURE", None)


def test_recheck_script():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import recheck_cusips
    with faked(cache={"92343V104": "BAC", "060505104": "BAC", "87971M103": "T", "999999999": ""}) as (fake, clock, log):
        argv, sys.argv = sys.argv, ["recheck_cusips.py", "--budget-sec", "600"]
        try:
            assert recheck_cusips.main() == 0
        finally:
            sys.argv = argv
        saved = json.loads(h.CUSIP_CACHE_PATH.read_text())
    out = log.getvalue()
    assert saved == {"92343V104": "VZ", "060505104": "BAC", "87971M103": "TU", "999999999": ""}
    assert "[recheck] 2 mapping(s) changed; 0 still to re-check" in out
    assert "92343V104: BAC -> VZ" in out and "87971M103: T -> TU" in out


if __name__ == "__main__":
    test_pick_ticker_and_rows()
    test_new_lookups_and_rechecks()
    test_no_us_line_in_openfigi()
    test_budget_rate_limit_and_fixture_mode()
    test_recheck_script()
    print("all CUSIP map tests passed")
