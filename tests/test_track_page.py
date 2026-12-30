"""Offline tests for the 13F page's track-record card and filing dates
(src/output/holdings_13f_page.py: track_payload and the "fd"/"pfd" fields)."""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.output import holdings_13f_page as page  # noqa: E402


def _stats(n, hits, exp, z, v):
    return [n, hits, -0.031, exp, z, v]


def _dataset(track=True):
    investors = [
        {"name": "Pat", "manager": "Pat Capital", "short": "Pat", "style": "picker", "status": "ok",
         "as_of": "2026-09-30", "prior_as_of": "2026-06-30", "holdings": 20, "total_value": 1e9,
         "filed": "2026-11-13", "prior_filed": "2026-08-14", "usual_lag": 45,
         "lags": [["2026-09-30", 44], ["2026-06-30", 45]]},
        {"name": "Big Fund", "manager": "Big", "short": "Big", "style": "diversified", "status": "ok",
         "as_of": "2026-09-30", "prior_as_of": "2026-06-30", "holdings": 900, "total_value": 9e10,
         "filed": "2026-11-16T00:00:00", "prior_filed": None, "lags": [], "usual_lag": 45},
        {"name": "Old Archive", "manager": "", "short": "Old", "style": "picker", "status": "ok",
         "as_of": "2026-09-30", "prior_as_of": "2026-06-30", "holdings": 5, "total_value": 1e8},
    ]
    stocks = [{"cusip": "C1", "ticker": "AAA", "issuer": "AAA Corp", "detail": [
        {"investor": "Pat", "action": "EXIT", "shares_delta": -100, "flow": -1e6, "pct": -1.5,
         "shares_prior": 100}]}]
    ds = {"generated_at": "2026-12-26T18:00:00+00:00", "as_of": "2026-09-30",
          "investors": investors, "stocks": stocks}
    if not track:
        return ds
    st = {g: [_stats(10, 7, 5.0, 2.1, "strong"), _stats(9, 5, 4.6, 0.3, "none"), _stats(3, 2, 1.5, None, "few")]
          for g in ("sell", "loss", "buy")}
    ds["track"] = {
        "built": "2026-12-26", "px_asof": "2026-12-24", "horizons": [63, 126, 252],
        "labels": ["3m", "6m", "12m"], "min_weight": 0.01, "min_n": 8,
        "base": [[0.52, 2700], [0.55, 2600], [0.55, 2400]],
        "stats": {"Pat": st, "Nobody": st},
        "all": st,
        "coverage": {"events": 4, "no_filed": 0, "cusip_changes": 0, "no_symbol": 1, "no_price": 0,
                     "pending": 0, "priced": 3, "graded": [2, 1, 1]},
        "events": [
            # Latest filing: a NEW position with a "since filed" move.
            {"i": "Pat", "k": "NEW", "c": "C9", "t": "NNN", "s": "NNN", "rd": "2026-09-30", "f": "2026-11-13",
             "w0": 0.0, "w1": 0.03333, "latest": True, "a": "2026-11-16", "ex": [None, None, None],
             "now": [0.052, 0.011, "2026-12-24", 27]},
            # Latest, but the stock couldn't be anchored: no "now".
            {"i": "Pat", "k": "EXIT", "c": "C1", "t": "AAA", "s": "AAA", "rd": "2026-09-30", "f": "2026-11-13",
             "w0": 0.015, "w1": 0.0, "latest": True, "a": None, "ex": [None, None, None], "now": "junk"},
            # An older sale at a loss, graded at 3 and 6 months.
            {"i": "Pat", "k": "CUT", "c": "C2", "t": None, "s": "BRK-B", "rd": "2025-12-31", "f": "2026-02-13",
             "w0": 0.0412345, "w1": 0.01, "latest": False, "a": "2026-02-17", "loss": True, "pnl": -0.2,
             "ex": [-0.0412345678, 0.0251, None]},
            # Prices not downloaded yet.
            {"i": "Pat", "k": "EXIT", "c": "C5", "t": "PPP", "s": "PPP", "rd": "2025-12-31", "f": "2026-02-13",
             "w0": 0.02, "w1": 0.0, "latest": False, "a": None, "pending": True, "ex": [None, None, None]},
            # No Yahoo symbol: not shipped to the page.
            {"i": "Pat", "k": "EXIT", "c": "C3", "t": "4I1", "s": None, "rd": "2025-12-31", "f": "2026-02-13",
             "w0": 0.02, "w1": 0.0, "latest": False, "a": None, "ex": [None, None, None]},
            # An investor the page doesn't list: skipped.
            {"i": "Nobody", "k": "NEW", "c": "C4", "t": "ZZZ", "s": "ZZZ", "rd": "2025-12-31", "f": "2026-02-13",
             "w0": 0.0, "w1": 0.05, "latest": False, "a": "2026-02-17", "ex": [0.1, 0.1, 0.1]},
        ],
    }
    return ds


def test_filing_dates_in_payload():
    inv = page.build_payload(_dataset(track=False))["inv"]
    assert (inv[0]["fd"], inv[0]["pfd"]) == ("2026-11-13", "2026-08-14")
    assert (inv[1]["fd"], inv[1]["pfd"]) == ("2026-11-16", None)        # trimmed to the date
    assert (inv[2]["fd"], inv[2]["pfd"]) == (None, None)                 # older archive


def test_track_payload():
    p = page.build_payload(_dataset())
    trk = p["trk"]
    assert trk["hl"] == ["3m", "6m", "12m"] and trk["asof"] == "2026-12-24" and trk["mn"] == 8
    assert trk["mw"] == 0.01 and trk["base"][1] == [0.55, 2600] and trk["cov"]["no_symbol"] == 1
    assert list(trk["st"]) == [0] and trk["st"][0]["sell"][0][5] == "strong"   # "Nobody" isn't listed
    assert trk["all"]["buy"][2][5] == "few"
    ev = trk["ev"]
    assert len(ev) == 4, ev                                   # no-symbol and unlisted-investor rows dropped
    new, ex, cut, wait = ev
    assert wait[7] == 2 and wait[8:] == [None, None, None]    # 2 = prices not downloaded yet
    # [inv, kind, ticker, filed, quarter, size %, loss, priced, ex 3m, 6m, 12m, (cusip, now)]
    assert new == [0, 0, "NNN", "2026-11-13", "Q3'26", 3.33, 0, 1, None, None, None,
                   "C9", [0.052, 0.011, "2026-12-24", 27]], new
    assert ex[:8] == [0, 2, "AAA", "2026-11-13", "Q3'26", 1.5, 0, 0] and ex[11:] == ["C1", None], ex
    assert cut == [0, 1, "BRK-B", "2026-02-13", "Q4'25", 4.12, 1, 1, -0.04123, 0.0251, None], cut
    assert len(cut) == 11 and len(new) == 13                  # only latest decisions carry cusip + now
    # The stock moves keep their 7 fields.
    assert all(len(d) == 7 for s in p["stk"] for d in s["d"])


def test_track_card_rendered_only_with_a_track():
    html = page.render(_dataset())
    assert 'id="c-track"' in html and 'id="trk-g"' in html and 'id="trk-h"' in html
    assert "Track record." in html                            # the footer's explanation
    m = re.search(r'<script type="application/json" id="payload">(.*?)</script>', html, re.S)
    assert m and json.loads(m.group(1))["trk"]["ev"][0][2] == "NNN"
    old = page.render(_dataset(track=False))
    assert 'id="c-track"' not in old and page.build_payload(_dataset(track=False))["trk"] is None
    # A malformed block is ignored rather than breaking the page.
    bad = _dataset()
    bad["track"] = {"events": "nope"}
    assert page.build_payload(bad)["trk"] is None and 'id="c-track"' not in page.render(bad)
    # The calendar table gained its Age column.
    assert "<th>Filed</th><th>Age</th>" in html


if __name__ == "__main__":
    test_filing_dates_in_payload()
    test_track_payload()
    test_track_card_rendered_only_with_a_track()
    print("all track page tests passed")
