"""Data behind the Portfolio view (see dash_app.py's Portfolio section):
position math, the portfolio's value over time, and what the trackers know
about its tickers -- which tracked 13F funds hold them and how those funds
moved last quarter, and recent Congress trades.

Position model. Each holding stores the dollars put in ("amt", $ mode) or a
target share of the portfolio size ("pct", % mode), plus an entry price.
Either way that's a cost basis: shares = cost / entry, today's value =
shares x price, P&L = value - cost. So value tracks the market on its own,
and switching modes (amt <-> pct of capital) never changes a position.

A holding can also carry its buy date ("date", YYYY-MM-DD; "" for ones
saved before dates existed). The value chart counts a dated position from
that day only -- at its cost before -- so a range's change is what the
portfolio actually made over it, not how today's positions would have done.
Prices are Yahoo's split/dividend-adjusted closes, so an entry filled in
from one (close_on) stays comparable to today's price across splits.
"""

import os
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import pandas as pd

from company_growth_calc import resolve_ticker_for_security
from congress_trades import load_activity_summary_snapshot
from stock_price import PriceDataError, fetch_daily_closes
from thirteenf import iter_top_managers_snapshot

# A fund's position change counts as a notable "move" on a ticker (shown in
# the Activity list) when it's a new position or a share-count change of at
# least _MOVE_MIN_CHANGE_PCT, and the position is at least _MOVE_MIN_WEIGHT_PCT
# of the fund -- index funds rebalancing 0.01% slivers aren't news.
_MOVE_MIN_WEIGHT_PCT = 0.5
_MOVE_MIN_CHANGE_PCT = 20
# Fund weights below this are left out of the overlap index; they can't
# move an overlap score enough to matter and would bloat memory.
_OVERLAP_MIN_WEIGHT_PCT = 0.1
CONGRESS_WINDOW_DAYS = 90


# ---------------------------------------------------------------------------
# Position math
# ---------------------------------------------------------------------------

def position_rows(portfolio, quotes):
    """(rows, totals) for `portfolio` priced with `quotes` (stock_price.
    fetch_quotes output). A holding with no quote is held at cost."""
    pct_mode = portfolio["mode"] == "pct"
    capital = portfolio["capital"]
    rows = []
    for h in portfolio["holdings"]:
        q = quotes.get(h["t"]) or {}
        price = q.get("price")
        entry = h["entry"] or price
        cost = capital * h["pct"] / 100 if pct_mode else h["amt"]
        shares = cost / entry if entry and cost else 0.0
        value = shares * price if price else cost
        day_pct = q.get("day_pct")
        bought = parse_day(h.get("date"))
        if bought and bought >= date.today() and cost:
            # Bought today: today's gain is from the entry, not from
            # yesterday's close (which this position never had).
            day_usd = value - cost
        else:
            day_usd = value - value / (1 + day_pct / 100) if (day_pct is not None and value) else 0.0
        rows.append({
            "t": h["t"], "amt": h["amt"], "pct": h["pct"], "entry": entry, "price": price,
            "date": bought.isoformat() if bought else "",
            "cost": cost, "shares": shares, "value": value, "day_pct": day_pct, "day_usd": day_usd,
            "pnl": value - cost,
            "pnl_pct": (value / cost - 1) * 100 if cost else None,
        })
    total_value = sum(r["value"] for r in rows)
    for r in rows:
        r["weight"] = r["value"] / total_value * 100 if total_value else 0.0
        # The allocation bar: % mode shows the targets the user set (with
        # whatever's left unallocated); $ mode shows today's actual weights.
        r["alloc"] = r["pct"] if pct_mode else r["weight"]
    total_cost = sum(r["cost"] for r in rows)
    day_usd = sum(r["day_usd"] for r in rows)
    prev_value = total_value - day_usd
    totals = {
        "value": total_value,
        "cost": total_cost,
        "pnl": total_value - total_cost,
        "pnl_pct": (total_value / total_cost - 1) * 100 if total_cost else None,
        "day_usd": day_usd,
        "day_pct": day_usd / prev_value * 100 if prev_value else None,
        "allocated": sum(r["alloc"] for r in rows),
    }
    return rows, totals


def convert_mode(portfolio, new_mode):
    """`portfolio` switched to `new_mode`, keeping every position's cost
    basis: $ -> % sets the portfolio size to the dollars invested; % -> $
    turns each target into its dollar share of the portfolio size."""
    if portfolio["mode"] == new_mode:
        return portfolio
    p = {**portfolio, "mode": new_mode, "holdings": [dict(h) for h in portfolio["holdings"]]}
    if new_mode == "pct":
        total = sum(h["amt"] for h in p["holdings"])
        if total:
            p["capital"] = round(total, 2)
            for h in p["holdings"]:
                h["pct"] = h["amt"] / total * 100
        else:
            for h in p["holdings"]:
                h["pct"] = 0.0
    else:
        for h in p["holdings"]:
            h["amt"] = round(p["capital"] * h["pct"] / 100, 2)
    return p


def parse_day(value):
    """A YYYY-MM-DD string as a date, or None."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _daily_closes(ticker, range_key):
    """`ticker`'s adjusted closes over `range_key`, one per calendar day
    (tickers can come back in different timezones / bar times, which would
    never line up on their own). Raises PriceDataError. Comes from
    stock_price's own small closes cache, not the shared price-history one
    -- see fetch_daily_closes for why."""
    closes = fetch_daily_closes(ticker, range_key)
    return pd.Series(closes.to_numpy(dtype="float64"), index=pd.Index(closes.index.date))


# The shortest daily range that reaches back `days` (a margin under each
# range's length for weekends/holidays at its start), else everything.
_CLOSE_ON_RANGES = (("1M", 26), ("3M", 85), ("6M", 175), ("1Y", 355), ("3Y", 1085))


def close_on(ticker, day):
    """`ticker`'s adjusted close on `day` -- the last trading day on or
    before it (a weekend buy gets Friday's close), or the first one after
    if `day` is before its history starts. None if Yahoo has no prices."""
    age = (date.today() - day).days
    range_key = next((k for k, days in _CLOSE_ON_RANGES if age <= days), "ALL")
    try:
        closes = _daily_closes(ticker, range_key)
    except PriceDataError:
        return None
    if closes.empty:
        return None
    upto = closes[[d <= day for d in closes.index]]
    return float(upto.iloc[-1] if len(upto) else closes.iloc[0])


def value_history(rows, range_key):
    """pd.Series of the portfolio's daily value over `range_key` (a
    stock_price.RANGE_KEYS daily range): each position's share count at
    each day's close -- from its buy date on, and at its cost before (an
    undated one counts the whole range). When every position has a buy
    date and the first is inside the range, the series starts there instead,
    at a point the day before holding the total cost; its attrs["since"] is
    then that first buy date. Starts where every holding has a price (a
    recent IPO shortens a long range). Tickers Yahoo has no history for are
    left out. Empty when nothing is sized."""
    held = [r for r in rows if r["shares"] > 0]
    if not held:
        return pd.Series(dtype=float)

    def fetch(t):
        try:
            return t, _daily_closes(t, range_key)
        except PriceDataError:
            return t, None

    # stock_price caps concurrent Yahoo fetches server-wide at 3; more
    # workers here would only queue.
    with ThreadPoolExecutor(max_workers=min(3, len(held))) as pool:
        series = {t: s for t, s in pool.map(fetch, [r["t"] for r in held]) if s is not None and len(s)}
    if not series:
        return pd.Series(dtype=float)
    frame = pd.concat(series, axis=1).sort_index().ffill().dropna()
    held = [r for r in held if r["t"] in series]
    if frame.empty or not held:
        return pd.Series(dtype=float)
    days = list(frame.index)
    total = pd.Series(0.0, index=frame.index)
    for r in held:
        value = frame[r["t"]] * r["shares"]
        bought = parse_day(r.get("date"))
        if bought:
            value = value.where([d >= bought for d in days], r["cost"])
        total += value
    bought_days = [parse_day(r.get("date")) for r in held]
    if all(bought_days):
        first = min(bought_days)
        if first > days[0]:
            total = pd.concat([pd.Series([sum(r["cost"] for r in held)], index=[first - timedelta(days=1)]),
                               total[[d >= first for d in days]]])
            total.attrs["since"] = first
    return total


# ---------------------------------------------------------------------------
# Tracked 13F funds, by ticker
# ---------------------------------------------------------------------------

class HoldersIndex:
    """What the top-managers 13F snapshot says about each ticker, resolved
    from 13F issuer names (see resolve_ticker_for_security)."""

    def __init__(self):
        self.manager_count = 0
        self.names = {}                 # cik -> manager name
        self.holder_counts = Counter()  # ticker -> how many tracked funds hold it
        self.weights = {}               # cik -> {ticker: % of fund}
        self.moves = defaultdict(list)  # ticker -> [notable move dicts]


_holders_index = None
_holders_lock = threading.Lock()


# Render's gunicorn imports the app in the master and forks the worker from
# it (preloading), and dash_app starts building this index in a background
# thread at import. A fork copies the lock as it is -- held, mid-build --
# but not the thread holding it, so in the worker it would never be
# released and every portfolio request would wait on it forever. The child
# gets a fresh lock instead; an index the master finished is kept, one it
# was still building is rebuilt in the worker (see dash_app's warm-up).
def _reset_lock_after_fork():
    global _holders_lock
    _holders_lock = threading.Lock()


if hasattr(os, "register_at_fork"):  # POSIX only; Windows never forks
    os.register_at_fork(after_in_child=_reset_lock_after_fork)


def holders_index(companies):
    """The HoldersIndex, built on first use (a few seconds: one pass over
    the ~40MB snapshot, a line at a time) and then kept. The snapshot only
    changes with a deploy, which restarts the process."""
    global _holders_index
    if _holders_index is not None:
        return _holders_index
    with _holders_lock:
        if _holders_index is None:
            _holders_index = _build_holders_index(companies)
    return _holders_index


def _build_holders_index(companies):
    index = HoldersIndex()
    resolved = {}
    for cik, comparison in iter_top_managers_snapshot():
        index.manager_count += 1
        index.names[cik] = comparison.get("manager_name") or cik
        filed = comparison.get("latest_filing_date") or comparison.get("latest_period")
        weights = {}
        for r in comparison.get("all_positions") or []:
            issuer = r.get("issuer") or ""
            if issuer not in resolved:
                resolved[issuer] = resolve_ticker_for_security(issuer, companies)
            ticker = resolved[issuer]
            if not ticker:
                continue
            weight = r.get("portfolio_pct") or 0.0
            first_seen = ticker not in weights
            weights[ticker] = weights.get(ticker, 0.0) + weight
            if first_seen:
                index.holder_counts[ticker] += 1
            change = r.get("delta_shares_pct")
            if weight >= _MOVE_MIN_WEIGHT_PCT and (change is None or abs(change) >= _MOVE_MIN_CHANGE_PCT):
                index.moves[ticker].append({
                    "cik": cik, "manager": index.names[cik],
                    "kind": "new" if change is None else "added" if change > 0 else "trimmed",
                    "change_pct": change, "weight": weight, "date": filed,
                })
        index.weights[cik] = {t: w for t, w in weights.items() if w >= _OVERLAP_MIN_WEIGHT_PCT}
    return index


def closest_funds(weights, index, limit=4):
    """Tracked funds whose latest 13F looks most like a portfolio with
    `weights` ({ticker: % of portfolio}), by overlap: the sum over shared
    tickers of the smaller of the two weights (100% = identical)."""
    scored = []
    for cik, fund in index.weights.items():
        shared = [t for t in weights if t in fund]
        if not shared:
            continue
        overlap = sum(min(weights[t], fund[t]) for t in shared)
        shared.sort(key=lambda t: -fund[t])
        scored.append({"cik": cik, "name": index.names[cik], "overlap": overlap, "shared": shared})
    scored.sort(key=lambda s: -s["overlap"])
    return scored[:limit]


# ---------------------------------------------------------------------------
# Congress trades, by ticker
# ---------------------------------------------------------------------------

def congress_trades(tickers, days=CONGRESS_WINDOW_DAYS, today=None):
    """{ticker: [trade, ...]} of buys and sells disclosed by members of
    Congress in the last `days` days (by trade date), newest first, from
    the activity snapshot. Each trade: member, member_key (the Politicians
    dropdown's "chamber|Last|First"), chamber, side, low, high, date."""
    wanted = set(tickers)
    cutoff = (today or date.today()) - timedelta(days=days)
    out = defaultdict(list)
    try:
        trades = load_activity_summary_snapshot()["recent_trades"]
    except (OSError, ValueError, KeyError):
        return out
    for tr in trades:
        ticker = (tr.get("ticker") or "").upper()
        if ticker not in wanted:
            continue
        try:
            traded = datetime.strptime(tr["transaction_date"], "%m/%d/%Y").date()
        except (KeyError, TypeError, ValueError):
            continue
        if traded < cutoff:
            continue
        ttype = tr.get("transaction_type") or ""
        side = "buy" if ttype.startswith("Purchase") else "sell" if ttype.startswith("Sale") else None
        if side is None:
            continue
        out[ticker].append({
            "member": tr.get("member") or "", "chamber": tr.get("chamber") or "",
            "member_key": f"{tr.get('chamber')}|{tr.get('last')}|{tr.get('first')}",
            "side": side, "low": tr.get("amount_low"), "high": tr.get("amount_high"), "date": traded,
        })
    for rows in out.values():
        rows.sort(key=lambda r: r["date"], reverse=True)
    return out
