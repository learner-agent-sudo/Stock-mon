"""Build the 13F net-flow page and write it to docs/ for GitHub Pages.

Outputs:
- docs/13f.html              — latest 13F net-flow view (overwritten)
- docs/history/13f-<date>.json — raw dataset archive
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import db
from src.data_layer import holdings_13f
from src.output import holdings_13f_page

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
HISTORY_DIR = DOCS_DIR / "history"


def archive_copy(dataset: dict) -> dict:
    """The dataset as archived weekly: the track record keeps its summary but
    not its ~5,000 decisions (≈1 MB a week, and rebuilt from the history and
    the price cache on every run anyway)."""
    track = dataset.get("track")
    if not isinstance(track, dict) or "events" not in track:
        return dataset
    return {**dataset, "track": {k: v for k, v in track.items() if k != "events"}}


def main() -> None:
    db.init_schema()
    db.seed_default_settings()

    try:
        rows = db.get_active_stocks()
        watchlist = {s["symbol"].upper() for s in rows}
        # TICKER -> 'HOLDING' | 'WATCHLIST' so the page can mark each stock.
        categories = {s["symbol"].upper(): s["category"] for s in rows}
    except Exception:  # noqa: BLE001 — page is still useful without watchlist matching
        watchlist = set()
        categories = {}

    dataset = holdings_13f.build_dataset(watchlist, categories)

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)

    html = holdings_13f_page.render(dataset)
    (DOCS_DIR / "13f.html").write_text(html, encoding="utf-8")

    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    # Compact JSON: each weekly archive is several MB and is deployed with the
    # Pages site, so indentation alone cost ~2.4 MB per week.
    (HISTORY_DIR / f"13f-{date_tag}.json").write_text(
        json.dumps(archive_copy(dataset), separators=(",", ":")), encoding="utf-8")

    print(f"\nWrote docs/13f.html ({len(html) / 1e6:.1f} MB, "
          f"{len(dataset.get('stocks', []))} stocks, "
          f"{dataset.get('investor_count', 0)} investors)")


if __name__ == "__main__":
    main()
