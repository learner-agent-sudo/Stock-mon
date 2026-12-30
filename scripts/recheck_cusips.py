"""Re-check every cached CUSIP -> ticker mapping against OpenFIGI's US listing.

Older mappings took the first listing OpenFIGI returned, which is often a
foreign line: Verizon came out as "BAC" (its Frankfurt ticker), so the 13F
page showed Verizon under Bank of America's ticker and the track record
priced it as BAC. The weekly 13F build re-checks a few hundred old mappings
per run; this works through the whole cache in one go (about 40 minutes
without an OpenFIGI API key, 25 requests a minute) and can be run again to
finish what a run leaves.

Usage:
    python scripts/recheck_cusips.py [--budget-sec N]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from src.data_layer import holdings_13f as h13  # noqa: E402
from src.data_layer import holdings_history as hh  # noqa: E402


def popularity() -> Counter:
    """How many investor-quarters held each CUSIP in the filing history, so
    the stocks seen most on the page and in the track record go first."""
    seen: Counter = Counter()
    try:
        hist = json.loads(hh.HISTORY_PATH.read_text())
    except Exception:  # noqa: BLE001 — no history: plain order
        return seen
    for inv in hist.values() if isinstance(hist, dict) else []:
        for q in ((inv or {}).get("q") or {}).values():
            seen.update(((q or {}).get("h") or {}).keys())
    return seen


def probe(cusips: list[str]) -> None:
    """Print OpenFIGI's raw listings for some CUSIPs, with and without the US
    filter, to see why one maps the way it does. Changes nothing."""
    import requests
    for exch in ("US", None):
        jobs = [dict({"idType": "ID_CUSIP", "idValue": c}, **({"exchCode": exch} if exch else {}))
                for c in cusips]
        resp = requests.post(h13.OPENFIGI_URL, json=jobs, timeout=30)
        print(f"[probe] exchCode={exch}: HTTP {resp.status_code}")
        for c, r in zip(cusips, resp.json() if resp.status_code == 200 else []):
            rows = r.get("data") or []
            print(f"  {c}: " + (r.get("warning") or r.get("error") or f"{len(rows)} listing(s)"))
            for d in rows[:40]:
                print(f"    {d.get('ticker')!s:10} {d.get('exchCode')!s:5} {d.get('marketSector')!s:7} "
                      f"{d.get('securityType')!s:16} {d.get('name')}")
        import time
        time.sleep(3)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--budget-sec", type=int, default=50 * 60,
                        help="Wall-clock budget for OpenFIGI (default 3000s).")
    parser.add_argument("--probe", default="",
                        help="Comma-separated CUSIPs: print OpenFIGI's listings and stop.")
    args = parser.parse_args()
    if args.probe:
        probe([c.strip() for c in args.probe.split(",") if c.strip()])
        return 0
    before = h13._load_cusip_cache()
    after = h13.resolve_cusip_tickers(set(before), max_budget_sec=args.budget_sec,
                                      cap_sec=args.budget_sec, priority=popularity())
    checked = h13._load_cusip_checked()
    changed = sorted(c for c in before if before[c] != after.get(c, before[c]))
    left = sum(1 for c, t in before.items() if t and c not in checked)
    print(f"[recheck] {len(changed)} mapping(s) changed; {left} still to re-check")
    for c in changed[:60]:
        print(f"  {c}: {before[c] or '(none)'} -> {after[c] or '(none)'}")
    if len(changed) > 60:
        print(f"  ... and {len(changed) - 60} more")
    return 0


if __name__ == "__main__":
    sys.exit(main())
