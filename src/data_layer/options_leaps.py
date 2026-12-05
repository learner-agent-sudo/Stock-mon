"""Long-dated calls on the owner's US stocks, judged by the owner's own rule.

From the owner's spreadsheet:

    cost %    = (R - (C - T)) / C          R = the option's last trade price
                                           C = the stock price, T = the strike
    benchmark = 0.08 / M * M, M = DATEDIF(TODAY(), expiry, "M")
    a call is reasonably priced when cost % < benchmark

The 0.08/24 in the sheet was "8% over a 2-year option"; the owner divides by
the option's own months instead, so the benchmark is 8% whatever the expiry.

cost % is how far above today's price the stock must be at expiry for the
call to break even (for an in-the-money call: its time value as a % of the
stock price).

Only each stock's longest expiry is used, and only when it is at least
MIN_MONTHS whole months away; stocks without one are left out. Calls only.

Data comes from Yahoo through yfinance (free; option prices 15-min delayed).
Each stock costs two requests (the expiry list, then the longest chain) plus
one for a year of daily closes, used to show how far the stock has moved
since each option last traded.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    from datetime import timedelta
    NY = timezone(timedelta(hours=-5))

BENCH_RATE = 0.08       # 8% over the option's whole life (0.08 / months * months)
MIN_MONTHS = 24         # the expiry must be at least this many whole months away
MAX_STRIKE_X = 1.15     # strikes above 1.15x the stock price can't pass (cost >= 15%): left out
OLD_DAYS = 7            # a last trade older than this (calendar days) is an "old price"
PAUSE_SEC = 0.35        # between Yahoo requests (one worker)
RETRY_PAUSE_SEC = 20    # before the second pass over failed symbols
STOP_AFTER_THROTTLES = 6  # consecutive rate-limit errors: stop and keep what we have

US_EXCHANGES = {"US", "NYSE", "NASDAQ", "AMEX", "ARCA", "BATS"}


# --------------------------------------------------------------------------
# The owner's formulas
# --------------------------------------------------------------------------

def datedif_months(start: date, end: date) -> int | None:
    """Excel DATEDIF(start, end, "M"): whole months, comparing day numbers
    as-is (no month-end special case). None where Excel gives #NUM!."""
    if end < start:
        return None
    m = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        m -= 1
    return m


def benchmark(months: int) -> float:
    """0.08 / months * months: the same 8% for any expiry."""
    return BENCH_RATE


def cost_pct(last: float, stock: float, strike: float) -> float:
    return (last - (stock - strike)) / stock


def cutoff(rows: list[dict], bench: float) -> dict:
    """The page's headline for one stock.

    With prices taken at the same moment, cost % can only rise with the
    strike (a call spread is never worth more than its strike gap), so the
    passing strikes form one block from the lowest strike up to a cut-off.
    Last-trade prices come from different moments, so: walk up from the
    lowest strike using recent trades only (all trades if none is recent);
    the cut-off is the last pass before the first fail. Passes above that
    fail are "out of line" (stale or odd prints), not bargains.

    The owner's rule still decides whether a stock passes at all: any
    strike whose last trade, however old, costs under the benchmark. A
    stock that passes only that way is "weak": shown, but marked.

    rows: [{"k": strike, "cost": cost %, "old": bool}], any order.
    Returns {"cut": row | None, "top": the headline row (the cut-off, else
    the highest strike that passes) | None, "kind": "cut" (in-line cut-off
    on recent trades) | "weak" (passes only on old or out-of-line trades) |
    "none", "best": lowest-cost row, "odd": [strikes]}.
    """
    rows = sorted(rows, key=lambda r: r["k"])
    use = [r for r in rows if not r["old"]] or rows
    cut, broken, odd = None, False, []
    for r in use:
        if r["cost"] < bench:
            if broken:
                odd.append(r["k"])
            else:
                cut = r
        else:
            broken = True
    passing = [r for r in rows if r["cost"] < bench]
    top = cut or (passing[-1] if passing else None)
    kind = "none" if top is None else "cut" if top is cut and not cut["old"] else "weak"
    best = min(rows, key=lambda r: r["cost"]) if rows else None
    return {"cut": cut, "top": top, "kind": kind, "best": best, "odd": odd}


# --------------------------------------------------------------------------
# Symbols and contracts
# --------------------------------------------------------------------------

def us_symbols(rows) -> list[tuple[str, str, str]]:
    """[(symbol, 'H'|'W', name)] for the US-listed stocks in the DB rows."""
    out = []
    for r in rows:
        sym = (r["symbol"] or "").strip().upper()
        exch = (r["exchange"] or "").strip().upper() if "exchange" in r.keys() else ""
        if not sym or (exch and exch not in US_EXCHANGES) or (not exch and "." in sym):
            continue
        cat = "H" if (r["category"] or "").upper() == "HOLDING" else "W"
        name = (r["description"] or "") if "description" in r.keys() else ""
        out.append((sym, cat, name))
    return out


_OCC = re.compile(r"^(?P<root>[A-Z0-9]+?)(?P<ymd>\d{6})(?P<cp>[CP])(?P<k>\d{8})$")


def contract_ok(contract: str, ticker: str, expiry: str) -> bool:
    """A standard call on this stock for this expiry. Yahoo's contractSymbol
    is the OCC code without spaces (BRK-B -> BRKB290119C00400000). Adjusted
    contracts after splits or spin-offs carry a different root, often with a
    digit (AAPL1...), and deliver something other than 100 shares, so this
    formula doesn't apply to them."""
    m = _OCC.match(contract or "")
    if not m or m["cp"] != "C":
        return False
    if m["root"] != re.sub(r"[^A-Z0-9]", "", ticker.upper()):
        return False
    return m["ymd"] == expiry[2:4] + expiry[5:7] + expiry[8:10]


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def ny_date(ts) -> date | None:
    """A pandas/py datetime or epoch seconds -> its New York calendar date."""
    if ts is None:
        return None
    try:
        import pandas as pd  # noqa: PLC0415
        if not isinstance(ts, (datetime, date)) and pd.isna(ts):
            return None
        if isinstance(ts, type(pd.NaT)):
            return None
    except ImportError:  # pragma: no cover
        pass
    try:
        if isinstance(ts, (int, float)):
            if math.isnan(ts):
                return None
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        else:
            dt = ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts
            if dt is None or (hasattr(dt, "year") and dt != dt):  # NaT
                return None
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(NY).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

@dataclass
class Fetcher:
    """Yahoo requests, one at a time, counting requests and throttles."""
    pause: float = PAUSE_SEC
    requests: int = 0
    throttled: int = 0
    consecutive_throttles: int = 0
    stopped: bool = False
    errors: list[str] = field(default_factory=list)

    def call(self, fn):
        time.sleep(self.pause)
        self.requests += 1
        try:
            out = fn()
        except Exception as exc:  # noqa: BLE001
            if _is_throttle(exc):
                self.throttled += 1
                self.consecutive_throttles += 1
                if self.consecutive_throttles >= STOP_AFTER_THROTTLES:
                    self.stopped = True
            raise
        self.consecutive_throttles = 0
        return out


def _is_throttle(exc: Exception) -> bool:
    name = type(exc).__name__
    return "RateLimit" in name or "429" in str(exc) or "Too Many Requests" in str(exc)


def fetch_symbol(sym: str, today: date, f: Fetcher, yf_module=None) -> dict:
    """One stock -> {"status": ..., ...}.

    status: "ok" (has a >= MIN_MONTHS expiry; chain attached), "short" (its
    longest expiry is nearer), "none" (no options listed / empty answer),
    "error" (request failed). An empty expiry list is also what yfinance
    returns when Yahoo refuses the request without an HTTP error, so the
    caller retries "none" once and checks the run's totals.
    """
    if yf_module is None:
        import yfinance as yf_module  # noqa: PLC0415
    t = yf_module.Ticker(sym)
    try:
        exps = list(f.call(lambda: t.options) or [])
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "why": f"expiries: {type(exc).__name__}"}
    if not exps:
        return {"status": "none"}
    longest = max(exps)
    try:
        exp_d = date.fromisoformat(longest)
    except ValueError:
        return {"status": "error", "why": f"bad expiry {longest!r}"}
    months = datedif_months(today, exp_d)
    if months is None or months < MIN_MONTHS:
        return {"status": "short", "x": longest, "m": months}
    try:
        oc = f.call(lambda: t.option_chain(longest))
    except Exception as exc:  # noqa: BLE001
        return {"status": "error", "why": f"chain: {type(exc).__name__}"}
    calls, und = oc.calls, (oc.underlying or {})
    stock = _num(und.get("regularMarketPrice"))
    if calls is None or stock is None or stock <= 0:
        return {"status": "error", "why": "empty chain or no stock price"}

    rows = []
    for rec in calls.to_dict("records"):
        k, last = _num(rec.get("strike")), _num(rec.get("lastPrice"))
        if k is None or last is None or last <= 0 or k > stock * MAX_STRIKE_X:
            continue
        if not contract_ok(rec.get("contractSymbol"), sym, longest):
            continue
        td = ny_date(rec.get("lastTradeDate"))
        rows.append({"k": k, "r": last, "td": td.isoformat() if td else None,
                     "v": _num(rec.get("volume")), "oi": _num(rec.get("openInterest")),
                     "b": _num(rec.get("bid")), "a": _num(rec.get("ask"))})
    rows.sort(key=lambda r: r["k"])

    # Stock close on each option's last-trade day: how much the stock has
    # moved since that price was set.
    closes: dict[str, float] = {}
    trade_days = {r["td"] for r in rows if r["td"]}
    if trade_days:
        try:
            hist = f.call(lambda: t.history(period="1y", interval="1d", auto_adjust=False))
            for idx, row in hist.iterrows():
                d = ny_date(idx)
                c = _num(row.get("Close"))
                if d and c:
                    closes[d.isoformat()] = c
        except Exception:  # noqa: BLE001 — the screen still works without it
            pass
    for r in rows:
        r["pc"] = closes.get(r["td"]) if r["td"] else None

    rate = _num(und.get("trailingAnnualDividendRate"))
    mt = _num(und.get("regularMarketTime"))
    return {
        "status": "ok", "x": longest, "m": months, "p": stock,
        "pt": datetime.fromtimestamp(mt, tz=timezone.utc).isoformat() if mt else None,
        "ms": und.get("marketState"),
        "dy": round(rate / stock, 5) if rate and rate > 0 else 0.0,
        "cur": und.get("currency"),
        "rows": rows,
    }


def build_dataset(symbols: list[tuple[str, str, str]], now: datetime | None = None,
                  yf_module=None, fetcher: Fetcher | None = None,
                  retry_pause: float = RETRY_PAUSE_SEC) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(NY).date()
    f = fetcher or Fetcher()
    t0 = time.monotonic()
    res: dict[str, dict] = {}

    def run(batch):
        for sym, cat, name in batch:
            if f.stopped:
                res.setdefault(sym, {"status": "error", "why": "stopped: Yahoo rate limit",
                                     "s": sym, "c": cat, "n": name})
                continue
            r = fetch_symbol(sym, today, f, yf_module)
            r.update(s=sym, c=cat, n=name)
            res[sym] = r

    run(symbols)
    # Second pass: Yahoo sometimes answers a burst with errors or empty
    # results that work a moment later.
    again = [s for s in symbols if res[s[0]]["status"] in ("error", "none")]
    if again and not f.stopped:
        time.sleep(retry_pause)
        f.consecutive_throttles = 0
        run(again)

    stocks = [res[s] for s, _, _ in symbols]
    counts = {k: sum(1 for r in stocks if r["status"] == k) for k in ("ok", "short", "none", "error")}
    pts = [r["pt"] for r in stocks if r.get("pt")]
    for r in stocks:
        if r["status"] == "ok":
            evaluate(r, today)
    return {
        "built_at": now.isoformat(),
        "today": today.isoformat(),
        "snapshot": max(pts) if pts else None,
        "rule": {"rate": BENCH_RATE, "min_months": MIN_MONTHS,
                 "old_days": OLD_DAYS, "max_strike_x": MAX_STRIKE_X},
        "counts": counts,
        "us_symbols": len(symbols),
        "requests": f.requests, "throttled": f.throttled, "stopped": f.stopped,
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "stocks": stocks,
    }


def evaluate(stock: dict, today: date) -> None:
    """Add cost %, pass and the cut-off as of `today` (the build date). The
    page redoes this in the browser with the viewer's own date, which is
    what the owner's TODAY() means."""
    months = datedif_months(today, date.fromisoformat(stock["x"]))
    bench = benchmark(months) if months is not None else -1.0
    # A trade is "old" relative to when the stock price was taken, not to
    # when someone reads the page.
    snap = date.fromisoformat(price_day(stock) or today.isoformat())
    rows = []
    for r in stock["rows"]:
        r["cost"] = cost_pct(r["r"], stock["p"], r["k"])
        age = (snap - date.fromisoformat(r["td"])).days if r["td"] else None
        rows.append({"k": r["k"], "cost": r["cost"], "old": age is None or age > OLD_DAYS})
    stock["bench"] = bench
    c = cutoff(rows, bench) if rows else {"top": None, "kind": "none", "odd": []}
    stock["cut"] = c["top"]["k"] if c["top"] else None
    stock["kind"] = c["kind"]
    stock["odd"] = c["odd"]


def price_day(stock: dict) -> str | None:
    """New York date of the stock price ('YYYY-MM-DD')."""
    if not stock.get("pt"):
        return None
    d = ny_date(datetime.fromisoformat(stock["pt"]))
    return d.isoformat() if d else None
