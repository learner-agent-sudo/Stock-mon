"""Investor track record: how stocks did after each big 13F move went public.

A 13F shows what an investor held at a quarter end, and it becomes public up
to 45 days later, so by the time anyone can act on it the trade may be months
old. Every decision here is therefore timed from the day the market could
first see it: the first trading day after the investor's first 13F-HR for
that quarter was filed.

Decisions come from the investor's past filings (see holdings_history):

* EXIT  sold out of a position that was >= MIN_WEIGHT of the 13F book
* CUT   sold at least half of such a position (share counts split-adjusted)
* NEW   opened a position that is >= MIN_WEIGHT of the book

A sale also carries the "at a loss" flag of the average-cost estimate (the
whole quarter-end price range below the estimated cost).

For each decision the stock's total return (Yahoo closes adjusted for
dividends and splits) over HORIZONS trading days is set against SPY's over
the same days. A sale "worked" when the stock then lagged SPY, a new buy when
it beat SPY. Many stocks lag the index in any window, so an investor's hit
rate means little alone: it is compared with the base rate, the share of
every graded stock (all investors, all decisions) that lagged SPY over the
same horizon.

Prices come from Yahoo through yfinance, one request per symbol, paced and cut
off by a time budget, latest filings first. Returns that can no longer
change are cached in data/13f_track_cache.json, so the first backfill spans a
few weekly runs and later runs only fetch what moved on.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from statistics import median

from . import holdings_13f as h13
from . import holdings_history as hh
from .options_leaps import NY, Fetcher

TRACK_PATH = h13.DATA_DIR / "13f_track_cache.json"
MIN_WEIGHT = 0.01            # a decision is a position of >= 1% of the 13F book
CUT_RATIO = 0.5              # a cut leaves at most half the (split-adjusted) shares
HORIZONS = (63, 126, 252)    # trading days: ~3, 6 and 12 months
HORIZON_LABELS = ("3m", "6m", "12m")
BENCH = "SPY"
BUDGET_SEC = 240             # Yahoo time per run (the OpenFIGI top-up included)
RESOLVE_SEC = 60             # of which at most this for unmapped CUSIPs
PAUSE_SEC = 0.35             # between Yahoo requests
LOOKBACK_DAYS = 10           # a stock must have traded this close before the filing
GAP_DAYS = 7                 # a horizon close may be this stale (halts, holidays)
MISS_RETRY_DAYS = 28         # an empty answer is retried after 28 days x misses so far
EMPTY_STOP = 12              # this many empty answers in a row: Yahoo is refusing us
KEEP_YEARS = 11              # cached results older than this are dropped
MIN_N = 8                    # fewer graded decisions than this: "too few to tell"
MIN_FILINGS = 3              # ... or all of them from fewer filings than this
SELLS = ("EXIT", "CUT")
GROUPS = ("sell", "loss", "buy")
_SYMBOL = re.compile(r"^[A-Z]{1,5}([/.\-][A-Z]{1,2})?$")


def _fixture() -> bool:
    return os.environ.get(h13.FIXTURE_ENV) == "1"


def _sig(x: float, digits: int = 4) -> float:
    return float(f"{x:.{digits}g}")


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# --------------------------------------------------------------------------
# Decisions
# --------------------------------------------------------------------------

def yahoo_symbol(ticker: str | None) -> str | None:
    """'BRK/B' -> 'BRK-B'. None for tickers that aren't US listings Yahoo
    knows by that name (OpenFIGI sometimes maps a CUSIP to a foreign line:
    'MLB1', 'ATVIEUR', '4I1')."""
    t = (ticker or "").strip().upper()
    if not _SYMBOL.match(t):
        return None
    return t.replace("/", "-").replace(".", "-")


def filed_dates(inv, entry: dict | None) -> dict[str, str]:
    """{report date: the day its first 13F-HR was filed}, from EDGAR's
    recent filing list and the older pages holdings_history cached."""
    rows = []
    for row in (entry or {}).get("old") or []:
        if isinstance(row, (list, tuple)) and len(row) >= 3:
            rows.append((row[0], row[2]))
    for f in inv.filings or []:
        rows.append((f.get("report_date"), f.get("first_filed") or f.get("filing_date")))
    out: dict[str, str] = {}
    for rd, fd in rows:
        if not rd or not fd:
            continue
        rd, fd = str(rd)[:10], str(fd)[:10]
        if fd >= rd:
            out[rd] = min(out.get(rd, fd), fd)
    return out


def _book(h: dict) -> float:
    return sum(s * p for s, p in h.values() if p)


def candidates(investors: list, hist: dict) -> tuple[list[dict], dict]:
    """Every drastic decision in the stock-pickers' histories, before tickers.

    Returns (events, moved). moved[(investor, report date)] = (CUSIPs that
    appeared, CUSIPs that vanished) that quarter, for spotting CUSIP changes.
    Events without a filing date are kept here (filed None) so a caller can
    count them; build_track drops them.
    """
    ok, pickers = hh.scope(investors)
    mine, price, ratios = hh.all_series(ok, pickers, hist)
    events: list[dict] = []
    moved: dict[tuple[str, str], tuple[set, set]] = {}
    for inv in pickers:
        dates, hold = mine[inv.name]
        filed = filed_dates(inv, hist.get(str(inv.cik)))
        for i in range(1, len(dates)):
            d0, d1 = dates[i - 1], dates[i]
            h0, h1 = hold[d0], hold[d1]
            b0, b1 = _book(h0), _book(h1)
            if b0 <= 0 or b1 <= 0:
                continue
            up, down = set(), set()
            for c in set(h0) | set(h1):
                s0, p0 = h0.get(c, (0, None))
                s1, p1 = h1.get(c, (0, None))
                if s0 > 0 and s1 <= 0:
                    down.add(c)
                elif s0 <= 0 and s1 > 0:
                    up.add(c)
                w0, w1 = s0 * (p0 or 0) / b0, s1 * (p1 or 0) / b1
                kind = None
                if s0 > 0 and w0 >= MIN_WEIGHT:
                    if s1 <= 0:
                        kind = "EXIT"
                    elif s1 <= CUT_RATIO * s0 * hh.split_factor(c, d0, d1, price, ratios):
                        kind = "CUT"
                elif s0 <= 0 and s1 > 0 and w1 >= MIN_WEIGHT:
                    kind = "NEW"
                if kind is None:
                    continue
                ev = {"i": inv.name, "k": kind, "c": c, "rd": d1, "f": filed.get(d1),
                      "w0": _sig(w0), "w1": _sig(w1), "latest": d1 == inv.as_of}
                if kind != "NEW":
                    e = hh.estimate(dates[:i + 1], hold, c, price, ratios)
                    if e and hh.PNL_SANE[0] < e["lo"] and e["hi"] < hh.PNL_SANE[1]:
                        ev.update(pnl=_sig(e["pnl"]), loss=e["hi"] < 0, pre=bool(e["pre"]))
                events.append(ev)
            moved[(inv.name, d1)] = (up, down)
    return events, moved


def finalize(events: list[dict], moved: dict, cmap: dict[str, str]) -> tuple[list[dict], int]:
    """Attach tickers and Yahoo symbols, and drop CUSIP changes: an exit and a
    new position with the same ticker in the same filing is a re-listing
    (reverse split, re-incorporation, share-class swap), not two trades."""
    def tick(c: str) -> str:
        return (cmap.get(c) or "").strip().upper()

    twins: dict[tuple, set[str]] = {}

    def tickers(key: tuple, which: int) -> set[str]:
        k = key + (which,)
        if k not in twins:
            twins[k] = {tick(c) for c in moved.get(key, (set(), set()))[which]} - {""}
        return twins[k]

    out, changes = [], 0
    for ev in events:
        t = tick(ev["c"])
        key = (ev["i"], ev["rd"])
        if t and t in tickers(key, 1 if ev["k"] == "NEW" else 0):
            changes += 1
            continue
        out.append({**ev, "t": t, "s": yahoo_symbol(t)})
    return out, changes


def decisions(investors: list, hist: dict, cmap: dict[str, str]) -> tuple[list[dict], int]:
    """candidates() + finalize(): (events with tickers, CUSIP changes dropped)."""
    events, moved = candidates(investors, hist)
    return finalize(events, moved, cmap)


# --------------------------------------------------------------------------
# Prices and returns
# --------------------------------------------------------------------------

def _day(ts) -> str | None:
    """A history-frame index entry -> its New York date (ISO)."""
    try:
        dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
        if isinstance(dt, datetime):
            if dt.tzinfo is not None:
                dt = dt.astimezone(NY)
            return dt.date().isoformat()
        if isinstance(dt, date):
            return dt.isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return None


def closes(frame) -> list[tuple[str, float]]:
    """A yfinance history frame -> [(date, close)], oldest first."""
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        col = frame["Close"]
    except (KeyError, TypeError, IndexError):
        return []
    out: dict[str, float] = {}
    for ts, c in zip(frame.index, col):
        d, v = _day(ts), _num(c)
        if d and v and v > 0:
            out[d] = v
    return sorted(out.items())


def _upto(series: list[tuple[str, float]], day: str) -> int:
    """How many closes fall on or before `day`."""
    lo, hi = 0, len(series)
    while lo < hi:
        mid = (lo + hi) // 2
        if series[mid][0] <= day:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _at(series: list[tuple[str, float]], day: str) -> tuple[str, float] | None:
    """The last close on or before `day`."""
    k = _upto(series, day)
    return series[k - 1] if k else None


def _after(series: list[tuple[str, float]], day: str) -> int | None:
    """Index of the first close strictly after `day`."""
    k = _upto(series, day)
    return k if k < len(series) else None


def _gap(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def measure(filed: str, stock: list[tuple[str, float]], bench: list[tuple[str, float]],
            latest: bool = False) -> dict | None:
    """Returns from the first trading day after `filed`, in SPY's calendar.

    {"a": anchor date, "x": [[stock r, SPY r] | None (not reached yet) |
    False (never: the stock stopped trading or had no close near that day)
    per horizon], "now": [stock r, SPY r, as-of date, trading days] (latest
    filings only)}; {"a": None} when the stock can't be anchored (it didn't
    trade before the filing — a reused ticker — or not on the anchor day);
    None when there is no trading day after the filing yet.
    """
    ib = _after(bench, filed)
    if ib is None:
        return None
    a_day, a_b = bench[ib]
    lead = _at(stock, filed)
    js = _after(stock, filed)
    if not lead or _gap(lead[0], filed) > LOOKBACK_DAYS or js is None or stock[js][0] != a_day:
        return {"a": None}
    a_s = stock[js][1]
    last = stock[-1][0]
    x: list = []
    for h in HORIZONS:
        if ib + h >= len(bench):
            # Not reached yet — unless the stock has already stopped trading.
            x.append(False if _gap(last, bench[-1][0]) > GAP_DAYS else None)
            continue
        h_day, h_b = bench[ib + h]
        got = _at(stock, h_day)
        if not got or _gap(got[0], h_day) > GAP_DAYS:
            x.append(False)
            continue
        x.append([_sig(got[1] / a_s - 1), _sig(h_b / a_b - 1)])
    out = {"a": a_day, "x": x}
    if latest:
        s_last = stock[-1]
        b_last = _at(bench, s_last[0])
        if b_last and s_last[0] >= a_day:
            n = sum(1 for d, _ in bench[ib:] if d <= s_last[0]) - 1
            out["now"] = [_sig(s_last[1] / a_s - 1), _sig(b_last[1] / a_b - 1), s_last[0], n]
    return out


def _done(r: dict | None) -> bool:
    return bool(r) and (r.get("a") is None or all(v is not None for v in r.get("x", [])))


def _due(r: dict, bench: list[tuple[str, float]]) -> bool:
    """A cached, unfinished result has a horizon that has now been reached."""
    k = _upto(bench, r["a"])
    if not k or bench[k - 1][0] != r["a"]:
        return True   # the anchor isn't in this calendar: look again
    return any(v is None and k - 1 + h < len(bench) for v, h in zip(r["x"], HORIZONS))


# --------------------------------------------------------------------------
# Cache: {"r": {"SYM|filed": measure() result}, "miss": {SYM: [last try, misses]}}
# --------------------------------------------------------------------------

def load_cache() -> dict:
    if _fixture() or not TRACK_PATH.exists():
        return {"r": {}, "miss": {}}
    try:
        data = json.loads(TRACK_PATH.read_text())
    except Exception:  # noqa: BLE001
        return {"r": {}, "miss": {}}
    if not isinstance(data, dict):
        return {"r": {}, "miss": {}}
    return {"r": data.get("r") or {}, "miss": data.get("miss") or {}}


def save_cache(cache: dict) -> None:
    if _fixture():
        return
    try:
        TRACK_PATH.write_text(json.dumps(cache, separators=(",", ":"), sort_keys=True))
    except Exception:  # noqa: BLE001
        pass


def _missed_recently(miss: dict, sym: str, today: date) -> bool:
    m = miss.get(sym)
    if not m:
        return False
    try:
        last, n = date.fromisoformat(m[0]), max(1, int(m[1]))
    except (TypeError, ValueError, IndexError):
        return False
    return (today - last).days < MISS_RETRY_DAYS * n


def _history(yf_module, f: Fetcher, sym: str, start: str, end: str) -> list[tuple[str, float]]:
    t = yf_module.Ticker(sym)
    return closes(f.call(lambda: t.history(start=start, end=end, interval="1d", auto_adjust=True)))


# --------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------

def excess(x) -> float | None:
    """[stock r, SPY r] -> the stock's return relative to SPY's."""
    if not isinstance(x, list) or len(x) != 2:
        return None
    r, b = _num(x[0]), _num(x[1])
    if r is None or b is None or b <= -1:
        return None
    return (1 + r) / (1 + b) - 1


def verdict(n: int, hits: int, ps: list[float], hs: list[bool] | None = None,
            keys: list | None = None) -> tuple[str, float | None]:
    """How a hit count compares with what the base rates predict, where
    ps[i] is the chance decision i would have been a hit anyway:
    'few' (n < MIN_N), 'strong' (z >= 2), 'some' (z >= 1), 'opposite'
    (z <= -2) or 'none' (no clear edge).

    Given each decision's outcome (hs) and filing (keys), decisions filed
    together count as one bundle of evidence: they share a market and often
    a sector, so they tend to come out right or wrong together. The noise
    is then the larger of the independent (binomial) one and a cluster-
    robust one over filings, and fewer than MIN_FILINGS filings is 'few'."""
    var = sum(p * (1 - p) for p in ps)
    if n < MIN_N or var <= 0:
        return "few", None
    if hs is not None and keys is not None:
        if len(set(keys)) < MIN_FILINGS:
            return "few", None
        resid = [(1.0 if h else 0.0) - p for h, p in zip(hs, ps)]
        mean = sum(resid) / n
        sums: dict = {}
        for k, r in zip(keys, resid):
            sums[k] = sums.get(k, 0.0) + r - mean
        c = len(sums)
        var = max(var, c / (c - 1) * sum(s * s for s in sums.values()))
    z = (hits - sum(ps)) / math.sqrt(var)
    v = "strong" if z >= 2 else "some" if z >= 1 else "opposite" if z <= -2 else "none"
    return v, round(z, 2)


def _group_of(ev: dict) -> list[str]:
    if ev["k"] == "NEW":
        return ["buy"]
    return ["sell", "loss"] if ev.get("loss") else ["sell"]


MIN_QUARTER_N = 20   # a quarter with fewer graded stocks uses the all-years base rate


def summarize(events: list[dict]) -> tuple[list, dict, dict]:
    """(base, per-investor stats, all-investor stats).

    The base rate is the share of graded stocks that lagged SPY, over unique
    (symbol, filing) pairs, per report quarter: a decision is compared with
    the stocks whose 13Fs came out at the same time (sales at a loss bunch up
    in bad years, and in a weak market most stocks "beat" SPY). base[j] =
    [all-years share, n] at horizon j. stats[investor][group][j] = [n, hits,
    median excess, expected hits, z, verdict] for group sell (EXIT + CUT),
    loss (sales flagged at a loss) and buy (NEW).
    """
    base, by_q = [], []
    for j in range(len(HORIZONS)):
        pairs: dict[tuple, tuple[str, float]] = {}
        for ev in events:
            if ev.get("ex") and ev["ex"][j] is not None:
                pairs.setdefault((ev["s"], ev["f"]), (ev["rd"], ev["ex"][j]))
        n = len(pairs)
        all_p = sum(1 for _, v in pairs.values() if v < 0) / n if n else None
        base.append([_sig(all_p) if n else None, n])
        q: dict[str, list[int]] = {}
        for rd, v in pairs.values():
            c = q.setdefault(rd, [0, 0])
            c[0] += v < 0
            c[1] += 1
        by_q.append({rd: (c[0] / c[1] if c[1] >= MIN_QUARTER_N else all_p) for rd, c in q.items()})

    def stat(evs: list[dict], group: str) -> list:
        out = []
        for j in range(len(HORIZONS)):
            xs, ps, keys = [], [], []
            for ev in evs:
                v = ev["ex"][j] if ev.get("ex") else None
                p_lag = by_q[j].get(ev["rd"]) if v is not None else None
                if p_lag is None:
                    continue
                xs.append(v)
                ps.append(1 - p_lag if group == "buy" else p_lag)
                keys.append(ev["f"])
            hs = [(v > 0 if group == "buy" else v < 0) for v in xs]
            hits = sum(hs)
            verd, z = verdict(len(xs), hits, ps, hs, keys)
            out.append([len(xs), hits, _sig(median(xs)) if xs else None,
                        round(sum(ps), 1), z, verd])
        return out

    per: dict[str, dict] = {}
    pooled: dict[str, list] = {}
    for g in GROUPS:
        pooled[g] = stat([ev for ev in events if g in _group_of(ev)], g)
    for name in sorted({ev["i"] for ev in events}):
        mine = [ev for ev in events if ev["i"] == name]
        per[name] = {g: stat([ev for ev in mine if g in _group_of(ev)], g) for g in GROUPS}
    return base, per, pooled


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def build_track(investors: list, cmap: dict[str, str], resolve=None,
                budget_sec: float = BUDGET_SEC, fetcher: Fetcher | None = None,
                yf_module=None, today: date | None = None, hist: dict | None = None) -> dict:
    """The "track" block of the 13F dataset (see summarize for the stats).

    events: newest filing first, each {i, k, c, t, s, rd, f, w0, w1, latest,
    pnl?, loss?, pre?, a, ex: [excess or None per horizon], now?, pending?}
    (pending: its prices haven't been downloaded yet).
    resolve(cusips, budget_sec) -> CUSIP map: one more OpenFIGI pass for
    decisions whose CUSIP the map hasn't seen (older quarters' holdings).
    In fixture mode nothing is fetched unless a yf_module is passed in.
    """
    t0 = time.monotonic()
    deadline = t0 + max(0.0, budget_sec)
    today = today or datetime.now(timezone.utc).date()
    hist = hh.load_cache() if hist is None else hist
    raw, moved = candidates(investors, hist)
    missing = {e["c"] for e in raw if e["c"] not in cmap}
    if missing and resolve is not None and not _fixture():
        cmap = resolve(missing, max(0.0, min(RESOLVE_SEC, budget_sec / 4))) or cmap
    events, changes = finalize(raw, moved, cmap)
    no_filed = sum(1 for e in events if not e["f"])
    events = [e for e in events if e["f"]]
    events.sort(key=lambda e: (e["f"], e["i"], e["k"], e["t"] or e["c"]), reverse=True)

    cache = load_cache()
    res, miss = cache["r"], cache["miss"]
    cutoff = (today - timedelta(days=365 * KEEP_YEARS)).isoformat()
    for k in [k for k in res if k.split("|")[-1] < cutoff]:
        del res[k]
    priced = [e for e in events if e["s"] and e["s"] != BENCH]

    # What needs Yahoo this run: pairs never measured, latest filings (their
    # "since filed" moves on), and unfinished pairs whose next horizon has
    # come — judged against SPY's calendar, so SPY is fetched first.
    stats = {"symbols": 0, "empty": 0, "stopped": "", "pending": 0}
    bench: list[tuple[str, float]] = []
    f = fetcher or Fetcher(pause=PAUSE_SEC)
    can_fetch = bool(priced) and (yf_module is not None or not _fixture())
    if can_fetch and yf_module is None:
        try:
            import yfinance as yf_module  # noqa: PLC0415
        except ImportError:
            can_fetch = False
    tomorrow = (today + timedelta(days=1)).isoformat()
    if can_fetch:
        start = (date.fromisoformat(min(e["f"] for e in priced)) - timedelta(days=LOOKBACK_DAYS + 5)).isoformat()
        try:
            bench = _history(yf_module, f, BENCH, start, tomorrow)
        except Exception as exc:  # noqa: BLE001
            stats["stopped"] = f"{BENCH}: {type(exc).__name__}"
        if not bench and not stats["stopped"]:
            stats["stopped"] = f"{BENCH}: empty answer"

    want: dict[str, list[dict]] = {}
    for e in priced:
        r = res.get(f"{e['s']}|{e['f']}")
        # A latest filing's stock is fetched again for its "since filed" move,
        # unless it can't be measured or has stopped trading.
        live = e["latest"] and r and r.get("a") and not all(v is False for v in r["x"])
        if r is None or live or (not _done(r) and bench and _due(r, bench)):
            want.setdefault(e["s"], []).append(e)
    order = sorted(want, key=lambda s: max(e["f"] for e in want[s]), reverse=True)

    fetched_ok, streak = 0, []
    if bench:
        for sym in order:
            evs = want[sym]
            if time.monotonic() > deadline or f.stopped:
                stats["stopped"] = stats["stopped"] or ("Yahoo rate limit" if f.stopped else "time budget")
                break
            if _missed_recently(miss, sym, today):
                continue
            start = (date.fromisoformat(min(e["f"] for e in evs)) - timedelta(days=LOOKBACK_DAYS + 5)).isoformat()
            try:
                series = _history(yf_module, f, sym, start, tomorrow)
            except Exception:  # noqa: BLE001 — a failed symbol is retried next run
                continue
            stats["symbols"] += 1
            if not series:
                streak.append((sym, miss.get(sym)))
                m = miss.get(sym) or [None, 0]
                miss[sym] = [today.isoformat(), int(m[1] or 0) + 1]
                stats["empty"] += 1
                if len(streak) >= EMPTY_STOP:
                    # This many empty answers in a row is Yahoo refusing us,
                    # not that many delistings: undo the misses just recorded.
                    for s, before in streak:
                        if before is None:
                            miss.pop(s, None)
                        else:
                            miss[s] = before
                    stats["empty"] -= len(streak)
                    stats["stopped"] = f"Yahoo returned nothing for {EMPTY_STOP} symbols in a row"
                    break
                continue
            streak = []
            miss.pop(sym, None)
            for e in evs:
                got = measure(e["f"], series, bench, latest=e["latest"])
                if got is not None:
                    res[f"{sym}|{e['f']}"] = got
            fetched_ok += 1
            if fetched_ok % 50 == 0:
                save_cache(cache)
    if can_fetch:
        save_cache(cache)

    # Assemble.
    cov = {"events": len(events), "no_filed": no_filed, "cusip_changes": changes,
           "no_symbol": 0, "no_price": 0, "pending": 0, "priced": 0}
    for e in events:
        r = res.get(f"{e['s']}|{e['f']}") if e["s"] and e["s"] != BENCH else None
        e["a"] = r.get("a") if r else None
        e["ex"] = [excess(x) if isinstance(x, list) else None for x in (r or {}).get("x", [None] * len(HORIZONS))]
        e["ex"] = [None if v is None else _sig(v) for v in e["ex"]]
        if r and r.get("now") and e["latest"]:
            e["now"] = r["now"]
        if not e["s"] or e["s"] == BENCH:
            cov["no_symbol"] += 1
        elif r is None:
            cov["pending" if e["s"] not in miss else "no_price"] += 1
            if e["s"] not in miss:
                e["pending"] = True   # not downloaded yet (the page shows "…", not "no price")
        elif r.get("a") is None:
            cov["no_price"] += 1
        else:
            cov["priced"] += 1
    cov["graded"] = [sum(1 for e in events if e["ex"][j] is not None) for j in range(len(HORIZONS))]
    base, per, pooled = summarize(events)
    px_asof = bench[-1][0] if bench else max((r["now"][2] for r in res.values() if r.get("now")), default=None)
    elapsed = time.monotonic() - t0
    lag6 = base[1][0]
    print(f"  [13f] track: {len(events)} decisions ({cov['priced']} priced, {cov['pending']} pending, "
          f"{cov['no_price']} without prices, {cov['no_symbol']} without a US ticker); "
          f"Yahoo {stats['symbols']} symbol(s) in {elapsed:.0f}s, {stats['empty']} empty, "
          f"{f.throttled} throttled" + (f", stopped: {stats['stopped']}" if stats["stopped"] else "")
          + (f"; base: {lag6:.0%} of stocks lagged SPY over 6m" if lag6 is not None else ""))
    return {
        "built": today.isoformat(),
        "px_asof": px_asof,
        "horizons": list(HORIZONS),
        "labels": list(HORIZON_LABELS),
        "min_weight": MIN_WEIGHT,
        "min_n": MIN_N,
        "base": base,
        "stats": per,
        "all": pooled,
        "coverage": cov,
        "events": events,
    }
