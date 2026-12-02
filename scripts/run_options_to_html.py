"""Build the locked long-call page (docs/options.html).

Outputs:
- docs/options.html          — the page; its data is sealed to data/options_pubkey.txt
- docs/options-status.json   — plaintext counts only, for the health check

Nothing else is written: the repo and its logs are public, so this prints
counts, never symbols' prices. Writes "changed=true|false" to
$GITHUB_OUTPUT so the workflow only commits and deploys a new page.

A scheduled run whose prices are the same as the last build's (a weekend,
a holiday, or the backup slot after a successful run) writes nothing,
unless it reached more stocks than that build. FORCE=1 (manual runs)
always rebuilds, if at least half the stocks answered.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db  # noqa: E402
from src.data_layer import options_leaps  # noqa: E402
from src.output import options_page  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = REPO_ROOT / "docs"
PUBKEY = REPO_ROOT / "data" / "options_pubkey.txt"
STATUS = DOCS / "options-status.json"

# A run that reaches fewer stocks than this is a Yahoo problem (a block
# looks like "no options" for everyone), not real data: keep the old page.
MIN_REACHED_SHARE = 0.5      # of the US symbols, stocks whose expiry list came back
MIN_VS_PREVIOUS = 0.6        # of the previous build's share (scheduled runs only)


def _output(changed: bool) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"changed={'true' if changed else 'false'}\n")


def main() -> int:
    db.init_schema()
    symbols = options_leaps.us_symbols(db.get_active_stocks())
    if not symbols:
        print("No US symbols in the DB — was the seed loaded?")
        _output(False)
        return 1
    try:
        prev = json.loads(STATUS.read_text())
    except (OSError, ValueError):
        prev = {}

    ds = options_leaps.build_dataset(symbols)
    c = ds["counts"]
    reached = c["ok"] + c["short"]
    print(f"{len(symbols)} US symbols: {c['ok']} with a {options_leaps.MIN_MONTHS}m+ call, "
          f"{c['short']} shorter, {c['none']} no options, {c['error']} errors; "
          f"{ds['requests']} requests, {ds['throttled']} rate-limited, {ds['elapsed_sec']}s"
          + (" — STOPPED by rate limits" if ds["stopped"] else ""))

    force = bool(os.environ.get("FORCE"))
    prev_counts = prev.get("counts") or {}
    prev_reached = prev_counts.get("ok", 0) + prev_counts.get("short", 0)
    # Shares, not counts: the owner may shrink the list between builds.
    share = reached / len(symbols)
    prev_share = prev_reached / prev["us_symbols"] if prev.get("us_symbols") else 0
    if share < MIN_REACHED_SHARE or (not force and share < MIN_VS_PREVIOUS * prev_share):
        print(f"Only {reached} of {len(symbols)} stocks answered (previous build: "
              f"{prev_reached or 'n/a'} of {prev.get('us_symbols') or 'n/a'}). "
              "Yahoo is probably blocking or failing; keeping the previous page.")
        _output(False)
        return 1

    # Same prices as the last build: nothing to do, unless this run got
    # further (e.g. the backup slot after a run that Yahoo cut short).
    improved = reached > prev_reached or c["error"] < prev_counts.get("error", 0)
    if not force and prev.get("snapshot") and prev["snapshot"] == ds["snapshot"] and not improved:
        print(f"No new prices since the last build (snapshot {ds['snapshot']}); nothing to update.")
        _output(False)
        return 0

    pub = PUBKEY.read_text().strip()
    DOCS.mkdir(parents=True, exist_ok=True)
    html = options_page.render(ds, pub)
    (DOCS / "options.html").write_text(html, encoding="utf-8")
    STATUS.write_text(options_page.render_status(ds), encoding="utf-8")
    print(f"Wrote docs/options.html ({len(html) / 1e3:.0f} kB, locked).")
    _output(True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
