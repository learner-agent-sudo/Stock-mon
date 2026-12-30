"""13F institutional-holdings net-flow tracker.

Pulls each curated investor's two most recent 13F-HR filings from SEC
EDGAR, diffs them per security, and aggregates per-stock net flow across
investors. Identifies stocks by CUSIP (what 13F uses) and maps CUSIP ->
ticker via OpenFIGI so we can show tickers and match the watchlist.

Everything is best-effort and per-investor isolated: one bad filing or a
blocked source never sinks the whole run. SEC and OpenFIGI are both
HTTP-only and may be blocked from some networks; failures degrade
gracefully and are reported through source-health.
"""
from __future__ import annotations

import json
import os
import re
import time
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = REPO_ROOT / "data"
INVESTORS_PATH = DATA_DIR / "super_investors.json"
CUSIP_CACHE_PATH = DATA_DIR / "cusip_map.json"
# CUSIPs whose cached ticker came from the US-listing lookup below. Older
# entries took OpenFIGI's first listing, often a foreign line, and are
# re-checked a few hundred per run (and by scripts/recheck_cusips.py).
CUSIP_CHECKED_PATH = DATA_DIR / "cusip_checked.json"
HOLDINGS_CACHE_PATH = DATA_DIR / "13f_holdings_cache.json"
FIXTURE_ENV = "STOCKMON_USE_FIXTURE"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "edgar"

SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
ARCHIVE_BASE = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}"
OPENFIGI_URL = "https://api.openfigi.com/v3/mapping"
# OpenFIGI lists a security on every venue that quotes it, and the first
# listing is often a foreign line: Verizon's is "BAC" (Frankfurt), Chevron's
# "CHV", TELUS's "T" (Toronto). Ask for the US composite listing; failing
# that, take a single US venue's line.
OPENFIGI_US = "US"
OPENFIGI_US_VENUES = frozenset({"UA", "UB", "UC", "UD", "UF", "UM", "UN", "UP", "UQ",
                                "UR", "UT", "UU", "UV", "UW", "UX"})
OPENFIGI_RETRY_SEC = 60  # after a rate-limit answer, wait this long and retry once
_US_TICKER = re.compile(r"^[A-Z]{1,5}([/.\-][A-Z]{1,2})?$")
# OpenFIGI's CUSIP index has no US line at all for some US stocks (AvalonBay,
# Bio-Techne, AES, Atkore when checked), only foreign ones. Many of those
# carry the US ticker: Mexico's BMV quotes "AES*", some European venues
# "AVBGBP" or "AMLPUSD". (German codes such as "TE1" or Verizon's "BAC" don't.)
_CCY_SUFFIX = re.compile(r"^(.+?)(USD|EUR|GBP|GBX|PLN|RUB|CHF|SEK|NOK|DKK|CZK|HUF|CAD|AUD|JPY)$")
# SEC asks for a descriptive UA with contact info or it returns 403.
# `os.environ.get(KEY, default)` returns "" when the env var is set to an
# empty string (which is what GitHub Actions does for an unset secret), so
# the default only kicks in for an actually-unset key — use `or` instead.
SEC_USER_AGENT = (os.environ.get("SEC_USER_AGENT")
                  or "stock-mon/1.0 (contact: fredchan31@gmail.com)")
SEC_THROTTLE_SEC = 0.2  # SEC fair-access: stay well under 10 req/s
# Hard wall-clock budget on the SEC fetch phase so big-fund downloads
# (Citadel, Point72, etc. — 5-10 MB info tables) can never blow the job.
SEC_PHASE_BUDGET_SEC = 720
_sec_phase_deadline = 0.0  # set per run from build_dataset()
# Whole-build wall-clock budget. The job timeout is 45 min; the SEC phase,
# OpenFIGI, track record, ticker info, Wikipedia and insider phases each
# have their own cap, but on a cold-cache week (e.g. the Saturday after a
# 13F deadline, when every investor has a new filing) their caps could add
# up past the job timeout. Every enrichment phase is clamped to what's left
# of this. (18 min = the 14 the other phases had, plus the track record's 4.)
BUILD_BUDGET_SEC = 18 * 60
# An investor whose latest 13F is more than this far behind the newest
# filing in the set is "stale": its quarter-over-quarter change is old news
# (e.g. a fund that stopped filing) and would pollute this quarter's totals.
# 120 days = more than one quarter behind; a filer exactly one quarter
# behind (still inside the 45-day filing window) is kept.
STALE_AFTER_DAYS = 120
# A filing made after 5:30 pm ET is dated the next business day, and a few
# filers run a day or two late; only after this grace is a deadline missed.
LATE_GRACE_DAYS = 3


@dataclass
class InvestorHoldings:
    name: str
    cik: int
    manager: str = ""
    status: str = "ok"          # ok | error | mismatch | stale
    detail: str = ""
    as_of: str | None = None    # report date of latest filing
    prior_as_of: str | None = None
    latest: dict[str, dict] = field(default_factory=dict)  # cusip -> {issuer, shares, value}
    prior: dict[str, dict] = field(default_factory=dict)
    style: str = "picker"       # picker | diversified (see super_investors.json)
    short: str = ""             # compact chart label, e.g. "Buffett"
    units_note: str = ""        # set when a filing's values were in $ thousands
    # Every 13F-HR the investor filed (newest first, one per report date) and
    # EDGAR's links to older submission pages — used by holdings_history to
    # reconstruct positions over past quarters.
    filings: list[dict] = field(default_factory=list)
    filing_pages: list[dict] = field(default_factory=list)


def quarter_label(date_str: str | None) -> str:
    """'2026-06-30' -> "Q2'26". Returns '' for missing/unparseable input."""
    if not date_str:
        return ""
    try:
        d = datetime.strptime(date_str[:10], "%Y-%m-%d")
    except ValueError:
        return ""
    return f"Q{(d.month - 1) // 3 + 1}'{d.year % 100:02d}"


def portfolio_value(holdings: dict[str, dict]) -> int:
    """Total reported market value of a parsed info table (13F long equity)."""
    return sum(int(h.get("value") or 0) for h in holdings.values())


def mark_stale(investors: list[InvestorHoldings],
               stale_after_days: int = STALE_AFTER_DAYS,
               today: date | None = None) -> list[InvestorHoldings]:
    """Flag ok investors whose latest filing lags the newest one in the set.

    Their status becomes 'stale' so aggregate() skips them and the page
    shows why. Returns the investors that were flagged. With `today`, an
    investor one quarter behind is also stale once the newest quarter's
    filing deadline (plus LATE_GRACE_DAYS) has passed: they missed it.
    """
    dated = []
    for inv in investors:
        if inv.status != "ok" or not inv.as_of:
            continue
        try:
            dated.append((inv, datetime.strptime(inv.as_of[:10], "%Y-%m-%d")))
        except ValueError:
            continue
    if not dated:
        return []
    newest = max(d for _, d in dated)
    newest_q = quarter_label(newest.strftime('%Y-%m-%d'))
    due = filing_deadline(newest.date())
    missed = today is not None and today > due + timedelta(days=LATE_GRACE_DAYS)
    flagged = []
    for inv, d in dated:
        lag = (newest - d).days
        if lag > stale_after_days:
            behind = max(1, round(lag / 91.3))
            inv.status = "stale"
            inv.detail = (f"latest 13F found is {quarter_label(inv.as_of)}, "
                          f"{behind} quarter{'s' if behind != 1 else ''} behind the newest "
                          f"({newest_q}) — excluded from totals")
            flagged.append(inv)
        elif missed and d < newest:
            inv.status = "stale"
            inv.detail = (f"no {newest_q} 13F by the {due:%b} {due.day} deadline — latest found is "
                          f"{quarter_label(inv.as_of)}; excluded from totals")
            flagged.append(inv)
    return flagged


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

def _sec_get(url: str) -> requests.Response | None:
    if requests is None:
        return None
    # Once the SEC phase budget is exhausted, every further call returns
    # immediately so the next investor's try/except marks it as skipped
    # rather than spending more wall-clock on SEC.
    if _sec_phase_deadline and time.monotonic() > _sec_phase_deadline:
        return None
    time.sleep(SEC_THROTTLE_SEC)
    try:
        return requests.get(url, headers={"User-Agent": SEC_USER_AGENT}, timeout=20)
    except Exception:  # noqa: BLE001
        return None


def _load_holdings_cache() -> dict:
    if HOLDINGS_CACHE_PATH.exists():
        try:
            return json.loads(HOLDINGS_CACHE_PATH.read_text())
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _save_holdings_cache(cache: dict) -> None:
    # Don't create an empty stub file; that would just clutter local checkouts
    # after fixture/test runs.
    if not cache:
        return
    try:
        HOLDINGS_CACHE_PATH.write_text(json.dumps(cache, separators=(",", ":"), sort_keys=True))
    except Exception:  # noqa: BLE001
        pass


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


# --------------------------------------------------------------------------
# EDGAR: locate and parse 13F information tables
# --------------------------------------------------------------------------

def filings_13f(block: dict) -> list[dict]:
    """13F-HR filings in one EDGAR submissions block (the `recent` object or
    an older page), newest first, one per report date (the latest filing
    wins if a period was filed twice). Each: {accession, filing_date, report_date}."""
    forms = block.get("form", [])
    accs = block.get("accessionNumber", [])
    fdates = block.get("filingDate", [])
    rdates = block.get("reportDate", [])
    filings = [
        {"accession": accs[i], "filing_date": fdates[i], "report_date": rdates[i]}
        for i, f in enumerate(forms)
        if f == "13F-HR" and i < len(accs) and i < len(fdates) and i < len(rdates) and rdates[i]
    ]
    filings.sort(key=lambda x: x["filing_date"], reverse=True)
    # The earliest filing for a period is when its holdings became public —
    # what "when does this investor file" means, even if it was re-filed.
    first: dict[str, str] = {}
    for f in filings:
        first[f["report_date"]] = f["filing_date"]
    seen, out = set(), []
    for f in filings:
        if f["report_date"] not in seen:
            seen.add(f["report_date"])
            out.append({**f, "first_filed": first[f["report_date"]]})
    out.sort(key=lambda x: x["report_date"], reverse=True)
    return out


# --------------------------------------------------------------------------
# Filing calendar: when each quarter's 13Fs are due and when investors file
# --------------------------------------------------------------------------

FILING_WINDOW_DAYS = 45   # 13F-HR is due within 45 days after quarter end


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """n-th (1-based; -1 = last) given weekday (Mon=0) of a month."""
    if n > 0:
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))
        return d
    d = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def us_federal_holidays(year: int) -> set[date]:
    """US federal holidays (observed dates), when SEC filings aren't due."""
    fixed = [date(year, 1, 1), date(year, 6, 19), date(year, 7, 4),
             date(year, 11, 11), date(year, 12, 25)]
    days = {_nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3),   # MLK, Presidents
            _nth_weekday(year, 5, 0, -1), _nth_weekday(year, 9, 0, 1),  # Memorial, Labor
            _nth_weekday(year, 10, 0, 2), _nth_weekday(year, 11, 3, 4)}  # Columbus, Thanksgiving
    for d in fixed:  # Saturday -> observed Friday, Sunday -> Monday
        days.add(d - timedelta(days=1) if d.weekday() == 5 else
                 d + timedelta(days=1) if d.weekday() == 6 else d)
    return days


def is_business_day(d: date) -> bool:
    # New Year's Day on a Saturday is observed on Dec 31 of the year before.
    return d.weekday() < 5 and d not in _holidays(d.year) and d not in _holidays(d.year + 1)


def business_days_early(filed: date, due: date) -> int:
    """Business days between a filing and its deadline: 0 = filed on the
    deadline, 1 = the business day before (whatever weekend or holiday lies
    between), negative = that many business days late."""
    lo, hi, sign = (filed, due, 1) if filed <= due else (due, filed, -1)
    return sign * sum(1 for k in range(1, (hi - lo).days + 1) if is_business_day(lo + timedelta(days=k)))


def business_days_before(due: date, n: int) -> date:
    """The date n business days before `due` (after it, for negative n)."""
    d, step = due, (-1 if n >= 0 else 1)
    for _ in range(abs(n)):
        d += timedelta(days=step)
        while not is_business_day(d):
            d += timedelta(days=step)
    return d


_HOLIDAY_CACHE: dict[int, set[date]] = {}


def _holidays(year: int) -> set[date]:
    if year not in _HOLIDAY_CACHE:
        _HOLIDAY_CACHE[year] = us_federal_holidays(year)
    return _HOLIDAY_CACHE[year]


def filing_deadline(quarter_end: date) -> date:
    """45 days after quarter end, rolled to the next business day when that
    falls on a weekend or federal holiday (e.g. Q4'26 -> Tue Feb 16, 2027:
    Feb 14 is a Sunday and Feb 15 is Presidents' Day)."""
    d = quarter_end + timedelta(days=FILING_WINDOW_DAYS)
    while not is_business_day(d):
        d += timedelta(days=1)
    return d


def quarter_end_on_or_before(d: date) -> date:
    """Last calendar-quarter end on or before d."""
    if d.month in (3, 6, 9, 12) and (d + timedelta(days=1)).day == 1:
        return d
    m = (d.month - 1) // 3 * 3   # 0, 3, 6, 9: months fully before this quarter
    if m == 0:
        return date(d.year - 1, 12, 31)
    return date(d.year, m + 1, 1) - timedelta(days=1)


def next_quarter_end(q_end: date) -> date:
    m = q_end.month + 3
    y = q_end.year + (m > 12)
    m = m - 12 if m > 12 else m
    return date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)


def filing_timing(filings: list[dict], last_n: int = 8) -> dict:
    """When this investor files: the latest quarter's first filing date and
    how many days after quarter end each of their recent 13Fs came out."""
    lags = []
    for f in filings[:last_n]:
        try:
            filed = date.fromisoformat((f.get("first_filed") or f["filing_date"])[:10])
            lags.append([f["report_date"][:10], (filed - date.fromisoformat(f["report_date"][:10])).days])
        except (KeyError, TypeError, ValueError):
            continue
    days = sorted(lag for _, lag in lags)
    return {
        "filed": (filings[0].get("first_filed") or filings[0].get("filing_date")) if filings else None,
        "lags": lags,                                   # [[quarter end, days after]], newest first
        "usual_lag": days[len(days) // 2] if days else None,   # median (upper)
    }


def _latest_two_13f(cik: int) -> tuple[str | None, list[dict], list[dict]]:
    """Return (entity_name, filings, older_pages) for 13F-HR forms.

    `filings` holds every 13F-HR in EDGAR's recent block, newest report date
    first ([0] = latest, [1] = prior); `older_pages` are EDGAR's links to
    older submission pages ({name, filingFrom, filingTo}).
    """
    resp = _sec_get(SUBMISSIONS_URL.format(cik=cik))
    if resp is None or resp.status_code != 200:
        code = resp.status_code if resp is not None else "no-response"
        raise RuntimeError(f"submissions HTTP {code}")
    data = resp.json()
    filings_block = data.get("filings", {})
    return data.get("name"), filings_13f(filings_block.get("recent", {})), filings_block.get("files") or []


def _find_infotable_xml(cik: int, accession: str) -> str | None:
    """Fetch a filing's info-table XML text. The cover page is primary_doc.xml;
    the holdings live in the other .xml in the filing directory."""
    acc_nodash = accession.replace("-", "")
    base = ARCHIVE_BASE.format(cik=cik, acc=acc_nodash)
    idx = _sec_get(f"{base}/index.json")
    if idx is None or idx.status_code != 200:
        return None
    items = idx.json().get("directory", {}).get("item", [])
    candidates = [
        it["name"] for it in items
        if it.get("name", "").lower().endswith(".xml")
        and it.get("name", "").lower() != "primary_doc.xml"
    ]
    # Prefer names that look like an info table.
    candidates.sort(key=lambda n: ("table" not in n.lower() and "info" not in n.lower(), n))
    for name in candidates:
        resp = _sec_get(f"{base}/{name}")
        if resp is not None and resp.status_code == 200 and "infoTable" in resp.text:
            return resp.text
    return None


def _parse_infotable(xml_text: str) -> dict[str, dict]:
    """Parse an information table into {cusip: {issuer, shares, value}}.

    Equities only: rows with a putCall value (options) are skipped so the
    share/flow numbers reflect actual stock positions. Multiple rows for the
    same CUSIP (different managers/discretion) are summed.
    """
    holdings: dict[str, dict] = {}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return holdings
    for el in root.iter():
        if _strip_ns(el.tag) != "infoTable":
            continue
        row: dict[str, str] = {}
        shares = 0
        for child in el.iter():
            tag = _strip_ns(child.tag)
            if tag in ("nameOfIssuer", "cusip", "value", "putCall"):
                row[tag] = (child.text or "").strip()
            elif tag == "sshPrnamt":
                try:
                    shares = int(float((child.text or "0").strip()))
                except ValueError:
                    shares = 0
        if row.get("putCall"):  # skip option positions
            continue
        cusip = (row.get("cusip") or "").strip().upper()
        if not cusip:
            continue
        try:
            value = int(float(row.get("value") or 0))
        except ValueError:
            value = 0
        entry = holdings.setdefault(cusip, {"issuer": row.get("nameOfIssuer", ""), "shares": 0, "value": 0})
        entry["shares"] += shares
        entry["value"] += value
    return holdings


THOUSANDS_PRICE_THRESHOLD = 0.5


def normalize_value_units(holdings: dict[str, dict]) -> tuple[dict[str, dict], bool]:
    """Fix filings that report <value> in thousands of dollars.

    Since 2023 the SEC requires whole dollars, but some filers (e.g. Baupost,
    Duquesne) still report in $ thousands, which made their books look
    1,000x smaller. Detect it from the implied share price: the median
    value/shares across a real portfolio is tens of dollars (bond-heavy books
    like Oaktree's sit near 1.0 per $1 principal), never below $0.50.
    Returns (holdings, rescaled?). The input dict is not mutated.
    """
    prices = sorted(h["value"] / h["shares"] for h in holdings.values()
                    if h.get("shares", 0) > 0 and h.get("value", 0) > 0)
    if not prices or prices[len(prices) // 2] >= THOUSANDS_PRICE_THRESHOLD:
        return holdings, False
    return ({c: {**h, "value": int(h.get("value") or 0) * 1000} for c, h in holdings.items()},
            True)


def _parsed_from_cache_entry(entry: dict | None) -> tuple[str | None, str | None, dict]:
    if not entry:
        return None, None, {}
    return entry.get("accession"), entry.get("report_date"), entry.get("holdings") or {}


def fetch_investor_holdings(name: str, cik: int, manager: str = "",
                            holdings_cache: dict | None = None) -> InvestorHoldings:
    """Fetch and parse an investor's latest two 13F-HR filings.

    Uses an accession-keyed cache so repeated weekly runs don't re-download
    the same multi-MB info tables. The cache is mutated in-place when new
    filings are fetched; caller persists it.
    """
    inv = InvestorHoldings(name=name, cik=cik, manager=manager)
    if os.environ.get(FIXTURE_ENV) == "1":
        return _fixture_investor(name, cik, manager)
    try:
        entity_name, filings, pages = _latest_two_13f(cik)
    except Exception as exc:  # noqa: BLE001
        inv.status = "error"
        inv.detail = str(exc)[:120]
        return inv
    inv.filings, inv.filing_pages = filings, pages
    if entity_name and not _name_matches(name, entity_name):
        inv.status = "mismatch"
        inv.detail = f"CIK resolves to '{entity_name}', expected '{name}'"
        return inv
    if not filings:
        inv.status = "error"
        inv.detail = "no 13F-HR filings found"
        return inv

    cache_for_cik = (holdings_cache or {}).get(str(cik), {})
    cached_latest_acc, _, cached_latest_h = _parsed_from_cache_entry(cache_for_cik.get("latest"))
    cached_prior_acc, _, cached_prior_h = _parsed_from_cache_entry(cache_for_cik.get("prior"))

    def _get_holdings(filing: dict) -> dict:
        """Return parsed holdings for a filing — from cache if accession matches,
        else fetch the info table XML and parse it."""
        acc = filing["accession"]
        if acc == cached_latest_acc and cached_latest_h:
            return cached_latest_h
        if acc == cached_prior_acc and cached_prior_h:
            return cached_prior_h
        xml_text = _find_infotable_xml(cik, acc)
        return _parse_infotable(xml_text) if xml_text else {}

    inv.latest = _get_holdings(filings[0])
    inv.as_of = filings[0]["report_date"]
    if len(filings) > 1:
        inv.prior = _get_holdings(filings[1])
        inv.prior_as_of = filings[1]["report_date"]
    if not inv.latest:
        inv.status = "error"
        inv.detail = "could not parse latest info table"
        return inv

    # Update cache only after a successful parse so a partial run never
    # corrupts the cache with empty entries. The cache keeps the values as
    # filed; unit normalization happens below, on every run.
    if holdings_cache is not None:
        holdings_cache[str(cik)] = {
            "name": name, "manager": manager,
            "latest": {"accession": filings[0]["accession"],
                       "report_date": filings[0]["report_date"],
                       "holdings": inv.latest},
            "prior": ({"accession": filings[1]["accession"],
                       "report_date": filings[1]["report_date"],
                       "holdings": inv.prior} if len(filings) > 1 else None),
        }
    apply_unit_fix(inv)
    return inv


def apply_unit_fix(inv: InvestorHoldings) -> None:
    """Rescale an investor's filings reported in $ thousands (see
    normalize_value_units) and note it in inv.units_note."""
    inv.latest, fixed_latest = normalize_value_units(inv.latest)
    inv.prior, fixed_prior = normalize_value_units(inv.prior)
    legs = [q for q, f in ((inv.as_of, fixed_latest), (inv.prior_as_of, fixed_prior)) if f]
    if legs:
        inv.units_note = ("values filed in $ thousands for " + " and ".join(quarter_label(q) for q in legs)
                          + " — rescaled to dollars")


def _name_matches(expected: str, actual: str) -> bool:
    """Loose match: first significant word of expected appears in actual."""
    exp = expected.lower().replace(",", " ").split()
    act = actual.lower()
    return any(len(w) > 3 and w in act for w in exp)


# --------------------------------------------------------------------------
# CUSIP -> ticker via OpenFIGI (cached)
# --------------------------------------------------------------------------

def _load_cusip_cache() -> dict[str, str]:
    if CUSIP_CACHE_PATH.exists():
        try:
            return json.loads(CUSIP_CACHE_PATH.read_text())
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _save_cusip_cache(cache: dict[str, str]) -> None:
    try:
        CUSIP_CACHE_PATH.write_text(json.dumps(cache, indent=2, sort_keys=True))
    except Exception:  # noqa: BLE001
        pass


def _load_cusip_checked() -> set[str]:
    try:
        data = json.loads(CUSIP_CHECKED_PATH.read_text())
    except Exception:  # noqa: BLE001 — missing or unreadable: nothing checked yet
        return set()
    return {c for c in data if isinstance(c, str)} if isinstance(data, list) else set()


def _save_cusip_checked(checked: set[str]) -> None:
    try:
        CUSIP_CHECKED_PATH.write_text(json.dumps(sorted(checked), indent=0) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _figi_rows(result: Any) -> list[dict] | None:
    """The listings in one OpenFIGI mapping result: [] for "not found", None
    for an error (so the CUSIP is asked about again next time)."""
    if not isinstance(result, dict):
        return None
    if "data" in result:
        return [d for d in (result.get("data") or []) if isinstance(d, dict)]
    return [] if result.get("warning") else None


def _us_from_foreign(ticker: str) -> str:
    """The US ticker a foreign line's ticker carries ("AES*" -> "AES",
    "AVBGBP" -> "AVB"), or "" if it doesn't look like it carries one."""
    if ticker.endswith("*"):
        cand = ticker[:-1]
    else:
        m = _CCY_SUFFIX.match(ticker)
        cand = m.group(1) if m else ""
    return cand if _US_TICKER.match(cand) else ""


def _pick_ticker(rows: list[dict], taken=lambda t: False) -> str:
    """The ticker to cache from all of a CUSIP's listings: the US composite
    listing's, else one US venue's. With no US line, a stock takes the US
    ticker its foreign lines carry most often, unless taken(ticker) says
    another issuer has it (BMV's "T*" is TELUS, not AT&T); else "" (a foreign
    ticker could name some other US stock). Anything else, such as a
    convertible bond, keeps its first ticker ("AFRM 0 11/15/26")."""
    for wanted in (lambda x: x == OPENFIGI_US, lambda x: x in OPENFIGI_US_VENUES):
        for d in rows:
            if d.get("ticker") and wanted(d.get("exchCode")):
                return d["ticker"]
    equity = [d for d in rows if d.get("marketSector") == "Equity"]
    if equity:
        votes = Counter(c for c in (_us_from_foreign(d.get("ticker") or "") for d in equity)
                        if c and not taken(c))
        return votes.most_common(1)[0][0] if votes else ""
    return next((d["ticker"] for d in rows if d.get("ticker")), "")


def _openfigi_post(jobs: list[dict], headers: dict, deadline: float) -> list | None:
    """POST one batch of mapping jobs: the per-job results in order, or None
    if OpenFIGI refused or failed. One rate-limit answer is waited out when
    the budget allows."""
    for attempt in (0, 1):
        try:
            resp = requests.post(OPENFIGI_URL, headers=headers, json=jobs, timeout=20)
        except Exception:  # noqa: BLE001
            return None
        if (resp.status_code == 429 and attempt == 0
                and deadline - time.monotonic() > OPENFIGI_RETRY_SEC + 30):
            time.sleep(OPENFIGI_RETRY_SEC)
            continue
        if resp.status_code != 200:
            return None
        try:
            out = resp.json()
        except Exception:  # noqa: BLE001
            return None
        return out if isinstance(out, list) and len(out) == len(jobs) else None
    return None


def _recheck_rank(ticker: str, holders: int) -> int:
    """Old mappings most likely to be a foreign line go first: odd-looking
    tickers ("AG8", "MLB1", "RMBS*") and tickers two CUSIPs share (Verizon
    and Bank of America were both "BAC"); bond names ("AFRM 0 11/15/26") last."""
    if " " in ticker:
        return 2
    return 0 if not _US_TICKER.match(ticker) or holders > 1 else 1


def resolve_cusip_tickers(cusips: set[str], max_budget_sec: float | None = None,
                          cap_sec: float | None = None,
                          priority: dict[str, float] | None = None) -> dict[str, str]:
    """Map CUSIP -> ticker via OpenFIGI, caching results. Unmapped CUSIPs are
    cached as "" so we don't re-query them every run. Requested CUSIPs whose
    cached ticker predates the US-listing lookup are re-checked after the new
    ones, likeliest-wrong first, as far as the budget goes.

    Hard wall-clock budget so OpenFIGI can never blow the job timeout. Without
    an API key the limit is 25 req/min in batches of 10 — adding a large fund
    like Citadel can introduce thousands of new CUSIPs and consume 20+ minutes
    on a cold cache. When the budget is exhausted we save the partial cache
    and continue; the page falls back to issuer names for unmapped CUSIPs.
    cap_sec replaces the default cap (10 min with a key, 2 without), and
    within each likeliness rank, re-checks with a higher `priority` go first;
    see scripts/recheck_cusips.py.
    """
    cache = _load_cusip_cache()
    if requests is None or os.environ.get(FIXTURE_ENV) == "1":
        return cache
    checked = _load_cusip_checked()
    by_ticker: dict[str, set[str]] = {}
    for c0, t0 in cache.items():
        if t0:
            by_ticker.setdefault(t0, set()).add(c0)

    def taken(t: str, c: str) -> bool:
        """Another issuer's CUSIP has ticker t. (One issuer's old and new
        CUSIPs, after a reverse split say, rightly share a ticker; a CUSIP's
        first six characters name its issuer.)"""
        return any(x != c and x[:6] != c[:6] for x in by_ticker.get(t, ()))

    prio = priority or {}
    new = sorted(c for c in cusips if c not in cache)
    old = sorted((c for c in cusips if cache.get(c) and c not in checked),
                 key=lambda c: (_recheck_rank(cache[c], len(by_ticker.get(cache[c], ()))),
                                -prio.get(c, 0), c))
    todo = new + old
    if not todo:
        return cache
    key = os.environ.get("OPENFIGI_API_KEY")
    headers = {"Content-Type": "application/json"}
    batch = 100 if key else 10  # OpenFIGI: 100 jobs/req with key, 10 without
    if key:
        headers["X-OPENFIGI-APIKEY"] = key
    pause = 0.3 if key else 2.6  # respect 25 req/min without a key
    budget_sec = cap_sec if cap_sec is not None else (600 if key else 120)
    if max_budget_sec is not None:
        budget_sec = max(0.0, min(budget_sec, max_budget_sec))
    deadline = time.monotonic() + budget_sec
    mapped = rechecked = changed = us_failed = 0
    for n, i in enumerate(range(0, len(todo), batch)):
        if time.monotonic() > deadline:
            break
        chunk = todo[i:i + batch]
        picks: dict[str, str] = {}
        us = _openfigi_post([{"idType": "ID_CUSIP", "idValue": c, "exchCode": OPENFIGI_US}
                             for c in chunk], headers, deadline)
        if us is None:
            us_failed += 1  # fall back to all listings (still preferring a US one)
            us = [None] * len(chunk)
        else:
            time.sleep(pause)
        rest = []
        for c, r in zip(chunk, us):
            t = next((d["ticker"] for d in (_figi_rows(r) or [])
                      if d.get("ticker") and d.get("exchCode", OPENFIGI_US) == OPENFIGI_US), "")
            if t:
                picks[c] = t
            else:
                rest.append(c)  # no US listing (a bond?), or the lookup failed
        full = None
        if rest:
            full = _openfigi_post([{"idType": "ID_CUSIP", "idValue": c} for c in rest],
                                  headers, deadline)
            for c, r in zip(rest, full or []):
                rows = _figi_rows(r)
                if rows is not None:
                    picks[c] = _pick_ticker(rows, taken=lambda t, c=c: taken(t, c))
        for c, t in picks.items():
            old = cache.get(c)
            if not t and old:
                # No US line in OpenFIGI's answer. A sound old ticker stays even
                # if another CUSIP has it (a company's old CUSIP, from before a
                # reincorporation, shares its ticker with the new one), as does a
                # bond's name; one an old foreign line carried ("ATVIEUR" -> ATVI)
                # only if no other issuer has it.
                if _US_TICKER.match(old) or " " in old:
                    t = old
                else:
                    keep = _us_from_foreign(old)
                    if keep and not taken(keep, c):
                        t = keep
            if c in cache:
                rechecked += 1
                changed += old != t
            else:
                mapped += 1
            if old != t:
                if old:
                    by_ticker.get(old, set()).discard(c)
                if t:
                    by_ticker.setdefault(t, set()).add(c)
            cache[c] = t
            checked.add(c)
        if rest and full is None:
            break  # rate-limited or blocked; keep what we have
        if rest:
            time.sleep(pause)
        if n % 25 == 24:  # a long re-check keeps its progress if the job is killed
            _save_cusip_cache(cache)
            _save_cusip_checked(checked)
    left = sum(1 for c in todo if c not in checked)
    print(f"  [13f] OpenFIGI: {mapped} new CUSIP(s) looked up, {rechecked} older mapping(s) re-checked "
          f"against the US listing ({changed} changed); {len(cache)} cached"
          + (f"; {left} left for the next run (budget {budget_sec:.0f}s)" if left else "")
          + (f"; the US-listing lookup failed for {us_failed} batch(es)" if us_failed else ""))
    _save_cusip_cache(cache)
    _save_cusip_checked(checked)
    return cache


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------

def _classify(prior_shares: int, latest_shares: int) -> str:
    if prior_shares == 0 and latest_shares > 0:
        return "NEW"
    if prior_shares > 0 and latest_shares == 0:
        return "EXIT"
    if latest_shares > prior_shares:
        return "ADD"
    if latest_shares < prior_shares:
        return "TRIM"
    return "HOLD"


def _sig(x: float, digits: int = 6) -> float:
    """Round to significant figures (keeps tiny values non-zero, sign intact)."""
    return float(f"{x:.{digits}g}")


def estimated_flow(shares_delta: int, cur: dict, prv: dict) -> int:
    """Dollars actually traded = share change x the filing's implied price.

    The implied price (value / shares) comes from the latest filing when the
    position still exists, else from the prior one (a full exit). This
    strips out price drift: a position that was trimmed while the stock
    rallied has a *higher* reported value but a *negative* flow.
    """
    if not shares_delta:
        return 0
    for leg in (cur, prv):
        sh, val = leg.get("shares", 0), leg.get("value", 0)
        if sh > 0 and val > 0:
            return int(round(shares_delta * (val / sh)))
    return 0


def aggregate(investors: list[InvestorHoldings], cusip_to_ticker: dict[str, str],
              watchlist: set[str], categories: dict[str, str] | None = None,
              estimates: dict[str, dict[str, dict]] | None = None) -> list[dict]:
    """Per-stock net flow across investors, comparing each investor's latest
    vs prior filing.

    `categories` maps TICKER -> 'HOLDING' | 'WATCHLIST' so the page can mark
    each stock accordingly. `watchlist` stays as the membership set used for
    the page's watchlist toggle (holdings + watchlist combined).
    `estimates` ({investor name: {cusip: estimate}}, see holdings_history)
    adds each trade's estimated price vs the investor's average cost.
    """
    cats = categories or {}
    estimates = estimates or {}
    stocks: dict[str, dict] = {}
    for inv in investors:
        if inv.status not in ("ok",):
            continue
        # "% of portfolio" denominator: the larger of the two quarters' book
        # values, so a fund that liquidated most of its book can't show a
        # single exit as >100% of its (now tiny) latest portfolio.
        denom = max(portfolio_value(inv.latest), portfolio_value(inv.prior))
        cusips = set(inv.latest) | set(inv.prior)
        for cusip in cusips:
            cur = inv.latest.get(cusip, {})
            prv = inv.prior.get(cusip, {})
            cur_sh, prv_sh = cur.get("shares", 0), prv.get("shares", 0)
            cur_val, prv_val = cur.get("value", 0), prv.get("value", 0)
            action = _classify(prv_sh, cur_sh)
            if action == "HOLD":
                continue
            issuer = cur.get("issuer") or prv.get("issuer") or ""
            st = stocks.setdefault(cusip, {
                "cusip": cusip, "issuer": issuer,
                "ticker": cusip_to_ticker.get(cusip, ""),
                "buyers": 0, "sellers": 0, "net_investors": 0,
                "net_value": 0, "net_shares": 0, "net_flow": 0,
                "conviction": 0.0, "detail": [],
            })
            if not st["issuer"]:
                st["issuer"] = issuer
            if action in ("NEW", "ADD"):
                st["buyers"] += 1
            else:
                st["sellers"] += 1
            shares_delta = cur_sh - prv_sh
            flow = estimated_flow(shares_delta, cur, prv)
            pct = (flow / denom * 100.0) if denom else 0.0
            st["net_shares"] += shares_delta
            st["net_value"] += cur_val - prv_val
            st["net_flow"] += flow
            st["conviction"] += pct
            st["detail"].append({
                "investor": inv.name,
                "manager": inv.manager,
                "action": action,
                "shares_delta": shares_delta,
                # Change in reported market value — mixes price moves with
                # trading, so it can even have the opposite sign to the trade.
                # Kept for reference; `flow` is what the page shows.
                "value_delta": cur_val - prv_val,
                # Estimated dollars actually traded: share change priced at
                # the filing's own quarter-end price.
                "flow": flow,
                # That trade as a % of the investor's whole 13F portfolio —
                # the size-neutral "conviction" signal. Significant-figure
                # rounding: a small trim by a $170B book is ~1e-5 % and must
                # not round to 0 (which would erase its sign).
                "pct": _sig(pct),
                "shares_now": cur_sh,
                "shares_prior": prv_sh,
            })
            est = estimates.get(inv.name, {}).get(cusip)
            if est:
                # Estimated trade price vs the investor's average cost, rebuilt
                # from past 13Fs (13F itself carries no cost or P&L).
                st["detail"][-1]["cost"] = est
    out = []
    for st in stocks.values():
        st["net_investors"] = st["buyers"] - st["sellers"]
        st["conviction"] = _sig(st["conviction"])
        ticker = st["ticker"].upper() if st["ticker"] else ""
        st["in_watchlist"] = bool(ticker and ticker in watchlist)
        # 'HOLDING' / 'WATCHLIST' / '' — drives the per-stock mark on the page.
        st["category"] = cats.get(ticker, "") if ticker else ""
        st["detail"].sort(key=lambda d: abs(d["flow"]), reverse=True)
        out.append(st)
    out.sort(key=lambda s: (s["net_investors"], s["net_flow"]), reverse=True)
    return out


def info_fetch_order(stocks: list[dict], investors: list[InvestorHoldings],
                     top_n: int = 500) -> tuple[list[str], dict[str, int]]:
    """Tickers to fetch company info for, most important first.

    1) your holdings / watchlist, 2) every stock a *stock-picker* investor
    traded (the page's default view — so its sector chart and cards are
    well covered), 3) the top-N by absolute estimated $ flow across everyone.
    Returns (ordered unique tickers, {group: count}) for logging.
    """
    pickers = {i.name for i in investors if i.status == "ok" and i.style != "diversified"}
    tracked = [s["ticker"].upper() for s in stocks if s.get("ticker") and s.get("category")]
    picker_stocks = sorted(
        (s for s in stocks if s.get("ticker")
         and any(d["investor"] in pickers for d in s["detail"])),
        key=lambda s: sum(abs(d.get("pct", 0)) for d in s["detail"] if d["investor"] in pickers),
        reverse=True,
    )
    by_impact = sorted((s for s in stocks if s.get("ticker")),
                       key=lambda s: abs(s.get("net_flow", 0)), reverse=True)
    order = list(dict.fromkeys(
        tracked
        + [s["ticker"].upper() for s in picker_stocks]
        + [s["ticker"].upper() for s in by_impact[:top_n]]
    ))
    return order, {"tracked": len(set(tracked)), "picker": len(picker_stocks), "top": top_n}


def build_dataset(watchlist_tickers: set[str] | None = None,
                  categories: dict[str, str] | None = None) -> dict[str, Any]:
    """Top-level: load investors, fetch holdings, map CUSIPs, aggregate.

    `categories` maps TICKER -> 'HOLDING' | 'WATCHLIST'. `watchlist_tickers`
    is the combined membership set (holdings + watchlist) for the toggle.
    """
    global _sec_phase_deadline
    build_deadline = time.monotonic() + BUILD_BUDGET_SEC

    def remaining() -> float:
        return build_deadline - time.monotonic()

    watchlist = {t.upper() for t in (watchlist_tickers or set())}
    cats = {t.upper(): c for t, c in (categories or {}).items()}
    config = json.loads(INVESTORS_PATH.read_text())
    holdings_cache = _load_holdings_cache()
    print(f"  [13f] holdings cache: {len(holdings_cache)} investors pre-cached")
    _sec_phase_deadline = time.monotonic() + min(SEC_PHASE_BUDGET_SEC, BUILD_BUDGET_SEC)

    investors: list[InvestorHoldings] = []
    for entry in config.get("investors", []):
        inv = fetch_investor_holdings(entry["name"], int(entry["cik"]),
                                      entry.get("manager", ""), holdings_cache)
        inv.style = entry.get("style") or "picker"
        inv.short = entry.get("short") or (inv.manager or inv.name).split(" (")[0].split()[-1]
        print(f"  [13f] {inv.name}: {inv.status}"
              + (f" ({inv.detail})" if inv.detail else "")
              + (f" — {len(inv.latest)} holdings, as of {inv.as_of}" if inv.status == "ok" else ""))
        investors.append(inv)
        # Persist as we go so a mid-run timeout still saves progress.
        _save_holdings_cache(holdings_cache)
    if time.monotonic() > _sec_phase_deadline:
        print(f"  [13f] SEC phase budget ({SEC_PHASE_BUDGET_SEC}s) exhausted — "
              "remaining investors will show as errors.")

    for inv in mark_stale(investors, today=datetime.now(timezone.utc).date()):
        print(f"  [13f] {inv.name}: STALE — {inv.detail}")

    # Past filings -> estimated cost basis, so the page can tell a sale at a
    # loss from profit-taking. Shares the SEC phase deadline; leaves at least
    # 7 minutes of the build for the enrichment phases below.
    estimates: dict[str, dict[str, dict]] = {}
    try:
        from . import holdings_history
        hist_budget = max(0.0, min(holdings_history.BUDGET_SEC,
                                   _sec_phase_deadline - time.monotonic(), remaining() - 420))
        estimates = holdings_history.build_estimates(investors, budget_sec=hist_budget)
    except Exception as exc:  # noqa: BLE001 — cost estimates are a nice-to-have
        import traceback
        print(f"  [13f] history: CRASHED: {type(exc).__name__}: {exc}")
        traceback.print_exc()

    all_cusips: set[str] = set()
    for inv in investors:
        all_cusips |= set(inv.latest) | set(inv.prior)
    cusip_to_ticker = resolve_cusip_tickers(all_cusips, max_budget_sec=max(0.0, remaining() - 240))

    stocks = aggregate(investors, cusip_to_ticker, watchlist, cats, estimates)

    # Each stock-picker's track record: how stocks did, against SPY, after
    # their big moves (exits, cuts and new positions of 1%+ of the book) were
    # filed. One more OpenFIGI pass maps older quarters' CUSIPs. Leaves at
    # least 6 minutes for the enrichment phases below.
    track = None
    try:
        from . import track_record
        track_budget = max(0.0, min(track_record.BUDGET_SEC, remaining() - 360))
        track = track_record.build_track(
            investors, cusip_to_ticker, budget_sec=track_budget,
            resolve=lambda cusips, sec: resolve_cusip_tickers(cusips, max_budget_sec=sec))
    except Exception as exc:  # noqa: BLE001 — the track record is a nice-to-have
        import traceback
        print(f"  [13f] track: CRASHED: {type(exc).__name__}: {exc}")
        traceback.print_exc()

    # Attach brief company info + price for each mapped ticker (build-time
    # snapshot; the page is static). Fetching for ALL ~8000 unique stocks is
    # impractical — fetch in priority order (see info_fetch_order) and let
    # the wall-clock budget decide how far down the list we get. Entries
    # that can't be refreshed in time fall back to their last good snapshot.
    INFO_TOP_N = 500
    info_tickers, groups = info_fetch_order(stocks, investors, INFO_TOP_N)

    if info_tickers and os.environ.get(FIXTURE_ENV) != "1":
        print(f"  [13f] ticker_info: targeting {len(info_tickers)} tickers "
              f"({groups['tracked']} tracked + {groups['picker']} stock-picker names "
              f"+ top {INFO_TOP_N} by $ flow, deduped); {int(remaining())}s of build budget left")
        try:
            from . import ticker_info
            info_budget = max(0.0, min(ticker_info.DEFAULT_BUDGET_SEC, remaining() * 0.6))
            info_map = ticker_info.fetch_ticker_info(info_tickers, priority=watchlist,
                                                     budget_sec=info_budget)
            attached = 0
            for s in stocks:
                t = (s.get("ticker") or "").upper()
                if t in info_map:
                    s["info"] = info_map[t]
                    attached += 1
            print(f"  [13f] ticker_info: attached info to {attached} stocks")

            # Wikipedia fallback for the in-scope stocks yfinance couldn't
            # resolve — gives the user a real paragraph about the business
            # for foreign-listed / recent-IPO names that aren't on Yahoo.
            scoped = set(info_tickers)
            need_wiki = [s for s in stocks
                         if s.get("ticker") and s["ticker"].upper() in scoped
                         and not s.get("info") and s.get("issuer")]
            if need_wiki:
                names = sorted({s["issuer"] for s in need_wiki})
                print(f"  [13f] wiki: targeting {len(names)} issuer name(s) "
                      f"missed by yfinance")
                wiki_budget = max(0.0, min(ticker_info.WIKI_BUDGET_SEC, remaining() * 0.4))
                wiki_map = ticker_info.fetch_wiki_summaries(names, budget_sec=wiki_budget)
                wiki_attached = 0
                for s in need_wiki:
                    summ = wiki_map.get(s["issuer"])
                    if summ:
                        s["wiki"] = summ
                        wiki_attached += 1
                print(f"  [13f] wiki: attached summary to {wiki_attached} stocks")
        except Exception as exc:  # noqa: BLE001 — info is a nice-to-have
            import traceback
            print(f"  [13f] ticker info fetch CRASHED: {type(exc).__name__}: {exc}")
            print("  [13f] traceback:")
            traceback.print_exc()

        # Insider (Form 4) activity for the same in-scope tickers — surfaces
        # CEO/CFO open-market buying/selling alongside the institutional flow.
        try:
            from . import insider
            ins_budget = max(0.0, min(insider.DEFAULT_BUDGET_SEC, remaining() - 20))
            print(f"  [13f] insider: {int(ins_budget)}s budget")
            ins_map = insider.fetch_insider_summaries(info_tickers, budget_sec=ins_budget)
            ins_attached = 0
            for s in stocks:
                t = (s.get("ticker") or "").upper()
                summ = ins_map.get(t)
                if summ and not summ.get("empty"):
                    s["insider"] = summ
                    ins_attached += 1
            print(f"  [13f] insider: attached to {ins_attached} stocks")
        except Exception as exc:  # noqa: BLE001 — insider data is a nice-to-have
            import traceback
            print(f"  [13f] insider fetch CRASHED: {type(exc).__name__}: {exc}")
            traceback.print_exc()

    ok = [i for i in investors if i.status == "ok"]
    latest_dates = [i.as_of for i in ok if i.as_of]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "as_of": max(latest_dates) if latest_dates else None,
        "investor_count": len(ok),
        "investors": [
            {"name": i.name, "manager": i.manager, "short": i.short, "style": i.style,
             "cik": i.cik, "status": i.status, "units_note": i.units_note,
             "detail": i.detail, "as_of": i.as_of, "prior_as_of": i.prior_as_of,
             "holdings": len(i.latest),
             "total_value": portfolio_value(i.latest),
             "prior_total_value": portfolio_value(i.prior),
             # When they file: latest filing date + days-after-quarter-end
             # of their recent 13Fs (drives the page's filing calendar).
             **filing_timing(i.filings),
             # When the prior quarter's 13F came out (the page shows how old
             # both are: a move filed weeks ago may be priced in already).
             "prior_filed": ((i.filings[1].get("first_filed") or i.filings[1].get("filing_date"))
                             if len(i.filings) > 1 else None)}
            for i in investors
        ],
        "stocks": stocks,
        "track": track,
        "watchlist_size": len(watchlist),
        "cusips_mapped": sum(1 for v in cusip_to_ticker.values() if v),
        "cusips_total": len(all_cusips),
    }


# --------------------------------------------------------------------------
# Fixture mode (offline testing)
# --------------------------------------------------------------------------

def _fixture_investor(name: str, cik: int, manager: str = "") -> InvestorHoldings:
    inv = InvestorHoldings(name=name, cik=cik, manager=manager)
    latest_p = FIXTURE_DIR / f"{cik}_latest.xml"
    prior_p = FIXTURE_DIR / f"{cik}_prior.xml"
    if not latest_p.exists():
        inv.status = "error"
        inv.detail = "no fixture"
        return inv
    inv.latest = _parse_infotable(latest_p.read_text())
    inv.as_of = "2026-03-31"
    if prior_p.exists():
        inv.prior = _parse_infotable(prior_p.read_text())
        inv.prior_as_of = "2025-12-31"
    apply_unit_fix(inv)
    return inv
