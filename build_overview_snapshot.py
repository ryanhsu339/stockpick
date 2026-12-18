#!/usr/bin/env python3
"""Regenerate data/overview_snapshot.json: every S&P 500 stock's company
overview (market cap, P/E, revenue, margins, analyst ratings, ownership,
short interest, description...) as stock_price.fetch_ticker_overview returns
it, for the Companies tab's KPI tiles. Run on weekdays by its own GitHub
Action.

Yahoo stopped handing the production server the crumb token its quoteSummary
endpoint needs (see stock_price.fetch_sp500_quotes), so there the live
overview fails and fetch_ticker_overview falls back to this file, scaling the
market cap and P/Es to the day's price. GitHub's runners still get a crumb.

One symbol per line, so a day's commit diffs only the stocks that changed. A
stock Yahoo won't answer for keeps its previous entry (with its old "fetched"
date, which the app checks), and nothing is written unless most of the index
came back fresh.
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone

from stock_price import (OVERVIEW_SNAPSHOT_PATH, SP500_SNAPSHOT_PATH, SP500_EXTRA_SYMBOLS, PriceDataError,
                         _fetch_ticker_overview_uncached)

_YAHOO_WORKERS = 4
# Of ~500. A run below this (Yahoo throttling the whole burst, a crumb
# failure) leaves the committed snapshot as it was.
_MIN_FRESH = 400


def _fetch(symbol):
    try:
        overview = _fetch_ticker_overview_uncached(symbol)
    except PriceDataError:
        return None
    # Yahoo sometimes answers with an empty shell instead of failing.
    if overview.get("market_cap") is None and overview.get("sector") is None:
        return None
    return {**overview, "fetched": date.today().isoformat()}


def _load_previous():
    try:
        return json.loads(OVERVIEW_SNAPSHOT_PATH.read_text(encoding="utf-8")).get("overviews", {})
    except (OSError, ValueError):
        return {}


def main():
    companies = json.loads(SP500_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    # The ticker bar's extra symbols are funds and commodities, not companies.
    symbols = [c["symbol"] for c in companies if c["symbol"] not in SP500_EXTRA_SYMBOLS]
    previous = _load_previous()

    with ThreadPoolExecutor(max_workers=_YAHOO_WORKERS) as pool:
        fetched = dict(zip(symbols, pool.map(_fetch, symbols)))
    # Second, one-at-a-time pass: most misses are Yahoo throttling the burst.
    for symbol in [s for s, o in fetched.items() if o is None]:
        fetched[symbol] = _fetch(symbol)

    fresh = sum(1 for o in fetched.values() if o is not None)
    if fresh < _MIN_FRESH:
        sys.exit(f"Only {fresh} of {len(symbols)} overviews came back; leaving the snapshot as it was")
    overviews = {s: fetched[s] or previous[s] for s in symbols if fetched[s] or s in previous}
    kept = [s for s in symbols if not fetched[s] and s in previous]

    lines = [f"{json.dumps(s)}: {json.dumps(overviews[s], sort_keys=True)}" for s in sorted(overviews)]
    as_of = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    OVERVIEW_SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OVERVIEW_SNAPSHOT_PATH.write_text(
        '{"as_of": %s, "overviews": {\n%s\n}}\n' % (json.dumps(as_of), ",\n".join(lines)), encoding="utf-8")
    print(f"Wrote {len(overviews)} overviews ({fresh} fresh) to {OVERVIEW_SNAPSHOT_PATH}")
    if kept:
        print(f"Kept the previous entry for {len(kept)}: {', '.join(kept)}")


if __name__ == "__main__":
    main()
