"""Data behind the Portfolio view (see dash_app.py's Portfolio section):
position math, the portfolio's value over time, and what the trackers know
about its tickers -- which tracked 13F funds hold them and how those funds
moved last quarter, and recent Congress trades.

Position model. A holding is a list of transactions -- buys and sells, each
with a date, a share count and a price per share -- replayed oldest first
at average cost (as US brokers report it): a buy adds its shares and cost,
a sell takes shares out at the average cost so far and books the
difference from its price as a realized gain. Shares x today's price is the
position's value; value - remaining cost is the unrealized gain. A holding
with no transactions yet is listed but not sized; one sold down to zero is
"closed" and keeps its history. A portfolio's cash is a plain balance that
buys and sells move when the user ticks "Pay from cash"/"Add proceeds".

Prices are real closes -- adjusted for splits but not dividends -- so a
price filled in from a date and one typed off a statement mean the same
thing, and dividends are counted separately: each ex-dividend day's
dividend times the shares held going into it. A transaction's numbers are
in the share terms of the day it was recorded ("sd"); splits since then are
applied on read, so a 10-for-1 split turns a recorded 5 shares at $900 into
50 at $90.
"""

import os
import sys
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from company_growth_calc import resolve_ticker_for_security
from congress_trades import load_activity_summary_snapshot
from stock_price import (FUND_QUOTE_TYPES, PriceDataError, fetch_daily_history, fetch_price_history,
                         fetch_profile)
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
# Holders kept per ticker, by value.
_LARGEST_HOLDERS_N = 5
# Share counts below this are rounding dust: a position sold down to it is
# closed.
_DUST = 1e-6


def parse_day(value):
    """A YYYY-MM-DD string as a date, or None."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Price history
# ---------------------------------------------------------------------------

# Every holding's history reaches back at least this far, so the past
# year's dividends are there for projected income.
_INCOME_LOOKBACK_DAYS = 370
BENCHMARK = "SPY"
BENCHMARK_NAME = "S&P 500"


def history(ticker, since):
    """`ticker`'s daily history (stock_price.fetch_daily_history: close,
    adj, div, split) reaching back to at least `since` (None = all of it),
    each Series on a plain date index, or None if Yahoo has no prices.
    Comes from stock_price's per-ticker daily store, not the shared
    price-history cache."""
    try:
        h = fetch_daily_history(ticker, since)
    except PriceDataError:
        return None
    if h["close"].empty:
        return None
    return {k: pd.Series(s.to_numpy(dtype="float64"), index=pd.Index(s.index.date)) for k, s in h.items()}


def histories(portfolio, extra_since=None):
    """{ticker: history or None} for each holding with transactions, back
    to its first one (and the day it was recorded, for splits since), and
    at least a year (dividends for projected income) -- and to
    `extra_since` too for a holding with an undated transaction, which
    counts from the start of whatever range is shown."""
    year_ago = date.today() - timedelta(days=_INCOME_LOOKBACK_DAYS)
    wants = {}
    for h in portfolio["holdings"]:
        if not h["tx"]:
            continue
        days = [d for tx in h["tx"] for d in (parse_day(tx["d"]), parse_day(tx["sd"])) if d] + [year_ago]
        since = min(days)
        if extra_since and any(not tx["d"] for tx in h["tx"]):
            since = min(since, extra_since)
        wants[h["t"]] = since
    return _fetch_all(wants, history)


def _fetch_all(wants, fetch):
    if not wants:
        return {}
    # stock_price caps concurrent Yahoo fetches server-wide at 3; more
    # workers here would only queue.
    with ThreadPoolExecutor(max_workers=min(3, len(wants))) as pool:
        return dict(zip(wants, pool.map(lambda kv: fetch(*kv), wants.items())))


def intraday(tickers, range_key):
    """{ticker: Series of intraday prices or None} for "1D" (today's -- or
    the latest -- regular session, 5-minute bars) or "1W" (five sessions,
    15-minute bars), on a tz-naive New York-time index."""
    key = "1D" if range_key == "1D" else "5D"

    def fetch(t, _):
        try:
            closes = fetch_price_history(t, key)["Close"].dropna()
        except PriceDataError:
            return None
        index = closes.index
        if getattr(index, "tz", None) is not None:
            index = index.tz_convert("America/New_York").tz_localize(None)
        return pd.Series(closes.to_numpy(dtype="float64"), index=index) if len(closes) else None

    return _fetch_all({t: None for t in tickers}, fetch)


def close_on(ticker, day):
    """`ticker`'s real close (split- but not dividend-adjusted) on `day` --
    the last trading day on or before it (a weekend buy gets Friday's
    close), or the first one after if `day` is before its history starts.
    None if Yahoo has no prices."""
    hist = history(ticker, day)
    if hist is None:
        return None
    closes = hist["close"]
    upto = closes[[d <= day for d in closes.index]]
    return float(upto.iloc[-1] if len(upto) else closes.iloc[0])


def splits_after(ticker, day):
    """[(date, ratio)] of `ticker`'s splits after `day`, oldest first."""
    hist = history(ticker, day)
    if hist is None:
        return []
    return [(d, float(r)) for d, r in hist["split"].items() if d > day]


def _split_factor(hist, since):
    """Today's shares per share held on `since`: the splits after it."""
    if hist is None or since is None:
        return 1.0
    f = 1.0
    for day, ratio in hist["split"].items():
        if day > since:
            f *= ratio
    return f


# ---------------------------------------------------------------------------
# Position math
# ---------------------------------------------------------------------------

def lots(holding, hist=None):
    """`holding`'s transactions in today's share terms, oldest first
    (undated ones first, then in the order entered): dicts of id, k
    ("b"/"s"), d (date or None), sh, px, amount (sh x px). `hist` (see
    history) supplies the splits; without it none are applied."""
    out = []
    for i, tx in enumerate(holding["tx"]):
        f = _split_factor(hist, parse_day(tx["sd"]))
        sh, px = tx["sh"] * f, tx["px"] / f
        out.append({"id": tx["id"], "k": tx["k"], "d": parse_day(tx["d"]), "sh": sh, "px": px,
                    "amount": sh * px, "i": i})
    out.sort(key=lambda x: (x["d"] or date.min, x["i"]))
    return out


def replay(lots_):
    """Walks `lots_` (see lots) at average cost. Returns {"shares", "cost"
    (of the shares still held), "realized", "bought" (all buys' cost),
    "proceeds" (all sells'), "oversold" (the first sell of more shares
    than were held then, or None)}, and sets each sell's "realized" and
    "avg" (the average cost it sold against). An oversold sell sells what
    was there."""
    shares = cost = realized = bought = proceeds = 0.0
    oversold = None
    for lot in lots_:
        if lot["k"] == "b":
            shares += lot["sh"]
            cost += lot["amount"]
            bought += lot["amount"]
            continue
        if lot["sh"] > shares + _DUST and oversold is None:
            oversold = lot
        sold = min(lot["sh"], shares)
        avg = cost / shares if shares else 0.0
        lot["avg"] = avg
        lot["realized"] = sold * (lot["px"] - avg)
        realized += lot["realized"]
        proceeds += sold * lot["px"]
        cost -= sold * avg
        shares -= sold
        if shares < _DUST:
            shares, cost = 0.0, 0.0
    return {"shares": shares, "cost": cost, "realized": realized, "bought": bought, "proceeds": proceeds,
            "oversold": oversold}


def _held_before(dated, day):
    held = sum(l["sh"] if l["k"] == "b" else -l["sh"] for l in dated if l["d"] < day)
    return held if held > _DUST else 0.0


def _dividends(lots_, hist, today):
    """Dividends on `lots_`: each ex-dividend day's dividend per share
    times the shares held going into it, as a list of {"d", "per_share",
    "shares", "amount"}, oldest first. Undated lots aren't counted -- when
    they were held is unknown."""
    if hist is None or hist["div"].empty:
        return []
    dated = [l for l in lots_ if l["d"]]
    out = []
    for day, per_share in hist["div"].items():
        if day > today:
            continue
        held = _held_before(dated, day)
        if held > 0:
            out.append({"d": day, "per_share": float(per_share), "shares": held, "amount": held * per_share})
    return out


def _trailing_dividend(hist, today):
    """Dividends per share with an ex-date in the past 12 months."""
    if hist is None or hist["div"].empty:
        return 0.0
    year_ago = today - timedelta(days=365)
    return float(sum(v for d, v in hist["div"].items() if year_ago < d <= today))


def position_rows(portfolio, quotes, hists=None):
    """(rows, totals) for `portfolio` priced with `quotes` (stock_price.
    fetch_quotes output). `hists` ({ticker: history}) adds dividends and
    later splits; without it neither is counted (fine for a day change).
    A holding with no quote is priced at its last close, else held at cost.
    Each row's "status" is "open", "closed" (sold down to nothing) or
    "empty" (no transactions yet)."""
    hists = hists or {}
    today = date.today()
    rows = []
    for h in portfolio["holdings"]:
        t, hist = h["t"], hists.get(h["t"])
        q = quotes.get(t) or {}
        ls = lots(h, hist)
        r = replay(ls)
        shares, cost = r["shares"], r["cost"]
        price = q.get("price") or (float(hist["close"].iloc[-1]) if hist is not None else None)
        value = shares * price if price else cost
        div_events = _dividends(ls, hist, today)
        year_ago = today - timedelta(days=365)
        div_all = sum(ev["amount"] for ev in div_events)
        div_12m = sum(ev["amount"] for ev in div_events if ev["d"] > year_ago)
        day_pct = q.get("day_pct")
        # Today's change: shares bought today count from what was paid,
        # not from yesterday's close (which they never had).
        today_buys = [l for l in ls if l["k"] == "b" and l["d"] and l["d"] >= today]
        bought_today = min(sum(l["sh"] for l in today_buys), shares)
        day_usd = 0.0
        if price and shares:
            if day_pct is not None:
                day_usd += (shares - bought_today) * (price - price / (1 + day_pct / 100))
            day_usd += sum(l["sh"] * (price - l["px"]) for l in today_buys) * (bought_today / sum(
                l["sh"] for l in today_buys) if today_buys else 0.0)
        status = "empty" if not ls else "open" if shares > _DUST else "closed"
        unrealized = value - cost if status == "open" else 0.0
        # Projected income: the past 12 months' dividends per share on
        # the shares held now.
        income = shares * _trailing_dividend(hist, today) if status == "open" else 0.0
        total_return = unrealized + r["realized"] + div_all
        dated = [l["d"] for l in ls if l["d"]]
        rows.append({
            "t": t, "status": status, "lots": ls, "target": h.get("target") or 0.0,
            "shares": shares, "cost": cost, "avg": cost / shares if shares > _DUST else None,
            "price": price, "value": value if status == "open" else 0.0,
            "day_pct": day_pct if status == "open" else None, "day_usd": day_usd,
            "unrealized": unrealized,
            "unrealized_pct": (value / cost - 1) * 100 if status == "open" and cost else None,
            "realized": r["realized"], "dividends": div_all, "div_12m": div_12m, "div_events": div_events,
            "income": income,
            "bought": r["bought"], "proceeds": r["proceeds"],
            "total_return": total_return,
            "return_pct": total_return / r["bought"] * 100 if r["bought"] else None,
            "first": min(dated) if dated else None, "last": max(dated) if dated else None,
            "undated": any(not l["d"] for l in ls),
        })
    cash = portfolio.get("cash") or 0.0
    holdings_value = sum(r["value"] for r in rows)
    total_value = holdings_value + cash
    for r in rows:
        r["weight"] = r["value"] / total_value * 100 if total_value else 0.0
        r["holdings_weight"] = r["value"] / holdings_value * 100 if holdings_value else 0.0
    day_usd = sum(r["day_usd"] for r in rows)
    prev_value = total_value - day_usd
    open_rows = [r for r in rows if r["status"] == "open"]
    totals = {
        "value": total_value,
        "holdings_value": holdings_value,
        "cash": cash,
        "cash_weight": cash / total_value * 100 if total_value else 0.0,
        "cost": sum(r["cost"] for r in open_rows),
        "unrealized": sum(r["unrealized"] for r in open_rows),
        "realized": sum(r["realized"] for r in rows),
        "dividends": sum(r["dividends"] for r in rows),
        "div_12m": sum(r["div_12m"] for r in rows),
        "income": sum(r["income"] for r in rows),
        "income_yield": sum(r["income"] for r in rows) / holdings_value * 100 if holdings_value else None,
        "total_return": sum(r["total_return"] for r in rows),
        "bought": sum(r["bought"] for r in rows),
        "day_usd": day_usd,
        "day_pct": day_usd / prev_value * 100 if prev_value and holdings_value else None,
        "open": len(open_rows),
    }
    totals["irr"] = annualized_return(rows, holdings_value, today)
    return rows, totals


def _xirr(flows):
    """The yearly rate r at which [(date, amount)] sums to zero when each
    amount is discounted to the first date: (1 + r) ** years. None when
    there's no sign change or no answer in (-99%, +1000%)."""
    first = min(d for d, _ in flows)
    years = [((d - first).days / 365.25, a) for d, a in flows]

    def npv(rate):
        return sum(a / (1 + rate) ** y for y, a in years)

    lo, hi = -0.99, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-7:
            break
        if f_lo * f_mid < 0:
            hi, f_hi = mid, f_mid
        else:
            lo, f_lo = mid, f_mid
    return (lo + hi) / 2


def annualized_return(rows, holdings_value, today=None):
    """Your money-weighted return per year since your first buy: the rate
    that turns every buy (money in), sale and dividend (money out) and
    what you hold today into a wash -- so it counts when you put money in,
    unlike the chart's time-weighted return. {"rate" (a fraction a year),
    "since", "years"}, or None without dated trades. An undated trade is
    taken as of the first dated one."""
    today = today or date.today()
    dated = [l["d"] for r in rows for l in r["lots"] if l["d"]]
    if not dated:
        return None
    first = min(dated)
    flows = []
    for r in rows:
        for l in r["lots"]:
            flows.append((l["d"] or first, -l["amount"] if l["k"] == "b" else l["amount"]))
        flows += [(ev["d"], ev["amount"]) for ev in r["div_events"]]
    if holdings_value:
        flows.append((today, holdings_value))
    if not any(a > 0 for _, a in flows) or not any(a < 0 for _, a in flows) or first >= today:
        return None
    rate = _xirr(flows)
    if rate is None:
        return None
    return {"rate": rate, "since": first, "years": (today - first).days / 365.25}


def oversold(holding, hist):
    """The first sell in `holding` of more shares than were held on its
    date (today's share terms: (sell lot, shares held then)), or None."""
    ls = lots(holding, hist)
    shares = 0.0
    for lot in ls:
        if lot["k"] == "b":
            shares += lot["sh"]
        elif lot["sh"] > shares + _DUST:
            return lot, shares
        else:
            shares -= lot["sh"]
    return None


def held_on(holding, hist, day):
    """Shares of `holding` held at the end of `day` (today's terms)."""
    return sum((l["sh"] if l["k"] == "b" else -l["sh"]) for l in lots(holding, hist)
               if not l["d"] or day is None or l["d"] <= day)


def fix_adjusted_entries(portfolio):
    """Holdings carried over from before transactions existed (accounts.
    _migrate_holding marks them "chk") may have an entry price that was
    filled in from their buy date back when that meant Yahoo's dividend-
    adjusted close. Where the price still looks like one -- between today's
    adjusted close for that day (adjustment only grows as dividends are
    paid) and a cent under the real close -- it becomes the real close,
    keeping the dollars invested. Clears the marks. True if anything
    changed."""
    changed = False
    for h in portfolio["holdings"]:
        for tx in h["tx"]:
            if not tx.pop("chk", None):
                continue
            changed = True
            day = parse_day(tx["d"])
            hist = history(h["t"], day) if day else None
            if hist is None:
                continue
            upto = [d for d in hist["close"].index if d <= day]
            if not upto:
                continue
            close, adj = float(hist["close"][upto[-1]]), float(hist["adj"][upto[-1]])
            f = _split_factor(hist, parse_day(tx["sd"]))
            px = tx["px"] / f  # today's terms, like close/adj
            if adj - 0.006 <= px <= close - 0.006:
                cost = tx["sh"] * tx["px"]
                tx["px"] = round(close * f, 4)
                tx["sh"] = cost / tx["px"]
    return changed


# ---------------------------------------------------------------------------
# Value over time
# ---------------------------------------------------------------------------

_RANGE_DAYS = {"1W": 7, "1M": 30, "3M": 91, "6M": 182, "1Y": 365, "3Y": 1095}
INTRADAY_RANGES = ("1D", "1W")


def range_start(range_key, today=None):
    """First day of a chart range; None for "ALL"."""
    today = today or date.today()
    if range_key == "1D":
        return today
    if range_key == "YTD":
        return date(today.year, 1, 1)
    days = _RANGE_DAYS.get(range_key)
    return today - timedelta(days=days) if days else None


def _intraday_prices(series, hist):
    """Intraday `series` led by the previous session's close, one bar
    before its first, so a day's chart starts where yesterday ended."""
    if series is None or not len(series) or hist is None:
        return series
    first_day = series.index[0].date()
    before = hist["close"][[d < first_day for d in hist["close"].index]]
    if not len(before):
        return series
    lead = pd.Series([float(before.iloc[-1])], index=[series.index[0] - pd.Timedelta(minutes=5)])
    return pd.concat([lead, series])


def performance(portfolio, range_key, hists, bench_hist=None, intraday_prices=None, bench_intraday=None):
    """How the holdings did over `range_key`, from daily closes (or, for
    1D / 1W, `intraday_prices` from intraday()). None when nothing was
    held in the range. Otherwise a dict:
      frame     -- DataFrame on the range's bars: value (the holdings at
                   each bar), invested (net money put in so far: buys minus
                   sales, at their prices), flow (money put in at that
                   bar), div (dividends received that bar), bench (the
                   same money put into the benchmark instead, price only),
                   growth (time-weighted: what $1 became)
      since     -- the first day anything was held, if inside the range
                   (the frame starts there), else None
      gain      -- what the holdings made: value change + dividends -
                   money put in
      dividends -- received over the range
      twr       -- time-weighted return (a fraction): each bar's return
                   chained, so money added or taken out doesn't count as
                   a gain or loss, however big or well-timed
      bench_twr -- the benchmark's total return over the same bars
                   (dividends included; price only intraday)
      ret       -- the simple return (a fraction): gain over the starting
                   value plus money added in the range (sales don't
                   reduce it); None if that's not positive
      bench_ret -- the same for the same money flows into the benchmark
                   (dividends included; price only intraday)
      drawdown  -- the largest drop from a peak of `growth`: {"pct",
                   "peak", "trough"} (bars), or None
      holdings  -- per ticker held in the range, biggest gain first:
                   {"t", "gain", "pct" (gain over its starting value plus
                   what was put in), "share" (of the total gain's size)}
    Days a held ticker has no price yet (before its IPO) are left out, as
    are tickers with no prices at all. Undated transactions count from
    the first bar."""
    intra = range_key in INTRADAY_RANGES
    start = range_start(range_key)
    per = []
    for h in portfolio["holdings"]:
        hist = hists.get(h["t"])
        if not h["tx"] or hist is None:
            continue
        prices = (_intraday_prices((intraday_prices or {}).get(h["t"]), hist) if intra else hist["close"])
        if prices is None or not len(prices):
            continue
        per.append((h["t"], lots(h, hist), prices, hist["div"]))
    if not per:
        return None
    bench_prices = None
    if intra and bench_intraday is not None:
        bench_prices = _intraday_prices(bench_intraday, bench_hist)
    elif bench_hist is not None:
        bench_prices = bench_hist["close"]
    columns = {i: p for i, (_t, _l, p, _d) in enumerate(per)}
    if bench_prices is not None and len(bench_prices):
        columns["bench"] = bench_prices
    prices = pd.concat(columns, axis=1).sort_index().ffill()
    bar_days = [b.date() if intra else b for b in prices.index]
    if intra:
        # The lead bar (the prior close) belongs to the day before.
        lead_days = {s.index[0] for _t, _l, s, _d in per if len(s)}
        bar_days = [d - timedelta(days=1) if b in lead_days else d for b, d in zip(prices.index, bar_days)]
    elif start:
        keep = [d >= start for d in bar_days]
        prices = prices[keep]
        bar_days = [d for d, k in zip(bar_days, keep) if k]
    if prices.empty:
        return None
    day_arr = np.array(bar_days, dtype="datetime64[D]")
    n = len(bar_days)
    first_active = min((l["d"] or bar_days[0]) for _t, ls, _p, _d in per for l in ls)
    value, invested, divs = np.zeros(n), np.zeros(n), np.zeros(n)
    unpriced = np.zeros(n, dtype=bool)
    per_ticker = []
    # The first bar of each day (where that day's dividends land).
    first_bar = {}
    for i, d in enumerate(bar_days):
        first_bar.setdefault(d, i)
    for i, (t, ls, _p, div) in enumerate(per):
        col = prices[i].to_numpy(dtype="float64")
        held, put_in = np.zeros(n), np.zeros(n)
        for l in ls:
            sign = 1.0 if l["k"] == "b" else -1.0
            mask = (day_arr >= np.datetime64(l["d"], "D")) if l["d"] else np.ones(n, dtype=bool)
            held += sign * l["sh"] * mask
            put_in += sign * l["amount"] * mask
        held = np.where(held > _DUST, held, 0.0)
        unpriced |= (held > 0) & np.isnan(col)
        v = np.nan_to_num(col) * held
        dv = np.zeros(n)
        dated = [l for l in ls if l["d"]]
        for day, per_share in div.items():
            if day in first_bar:
                dv[first_bar[day]] += per_share * _held_before(dated, day)
        value += v
        invested += put_in
        divs += dv
        per_ticker.append((t, v, put_in, dv))
    keep = ~unpriced & (day_arr >= np.datetime64(first_active, "D"))
    if keep.sum() < 1:
        return None
    since = first_active if first_active > bar_days[0] else None
    idx = prices.index[keep]
    value, invested, divs = value[keep], invested[keep], divs[keep]
    flow = np.diff(invested, prepend=invested[0] if since is None else 0.0)
    # Time-weighted: each bar's return on what was held going into it.
    # A bar with nothing held before it (the first buy) earns from the
    # money put in.
    growth = np.ones(len(value))
    g, prev = 1.0, (0.0 if since else value[0])
    for i in range(0 if since else 1, len(value)):
        if prev > 1e-9:
            r = (value[i] + divs[i] - flow[i]) / prev - 1
        elif flow[i] > 1e-9:
            r = (value[i] + divs[i]) / flow[i] - 1
        else:
            r = 0.0
        g *= 1 + max(r, -1.0)
        growth[i] = g
        prev = value[i]
    w0 = 0 if since else 1  # first bar whose flows / dividends count
    base_value = 0.0 if since else value[0]
    gain = value[-1] - base_value - (invested[-1] - (0.0 if since else invested[0])) + divs[w0:].sum()
    # The simple return: the gain over the starting value plus money
    # added (buys). Money taken out counts in the gain but doesn't shrink
    # the base, so a big sale can't blow the % up. Its sign is the gain's.
    added = flow[w0:]
    capital = base_value + float(added[added > 0].sum())
    ret = float(gain / capital) if capital > 1e-6 else None
    # The benchmark: the starting value, then the same money in and out,
    # at its price.
    bench = None
    bench_twr = bench_ret = None
    if "bench" in prices.columns:
        bp = prices["bench"].to_numpy(dtype="float64")[keep]
        if not np.isnan(bp).any() and (bp > 0).all():
            # (flow[0] is 0 unless the range starts at the first buy.)
            units = base_value / bp[0] + np.cumsum(flow / bp)
            bench = units * bp
            # Dividends in the simple-return comparison too, where there
            # are daily adjusted closes (price only intraday).
            total_px = bp
            if intra or bench_hist is None:
                bench_twr = float(bp[-1] / bp[0] - 1)
            else:
                days_kept = [d for d, k in zip(bar_days, keep) if k]
                adj = bench_hist["adj"]
                adj_start = adj[[d <= days_kept[0] for d in adj.index]]
                adj_end = adj[[d <= days_kept[-1] for d in adj.index]]
                if len(adj_start) and len(adj_end):
                    bench_twr = float(adj_end.iloc[-1]) / float(adj_start.iloc[-1]) - 1
                adj_kept = adj.sort_index().reindex(days_kept, method="ffill").to_numpy(dtype="float64")
                if not np.isnan(adj_kept).any() and (adj_kept > 0).all():
                    total_px = adj_kept
            if capital > 1e-6:
                bench_end = (base_value / total_px[0] + np.cumsum(flow / total_px))[-1] * total_px[-1]
                bench_ret = float((bench_end - base_value - flow[w0:].sum()) / capital)
    frame = pd.DataFrame({"value": value, "invested": invested, "flow": flow, "div": divs,
                          "bench": bench if bench is not None else np.full(len(value), np.nan),
                          "growth": growth}, index=idx)
    peak = np.maximum.accumulate(growth)
    dd = growth / peak - 1
    drawdown = None
    if len(dd) and dd.min() < -1e-4:
        trough = int(dd.argmin())
        drawdown = {"pct": float(dd[trough]), "peak": idx[int(growth[:trough + 1].argmax())], "trough": idx[trough]}
    holdings = []
    for t, v, put_in, dv in per_ticker:
        v, put_in, dv = v[keep], put_in[keep], dv[keep]
        if not v.any() and not put_in[w0:].any():
            continue
        start_v = 0.0 if since else v[0]
        inflow = np.diff(put_in, prepend=put_in[0] if since is None else 0.0)
        g_t = v[-1] - start_v - (put_in[-1] - (0.0 if since else put_in[0])) + dv[w0:].sum()
        base_t = start_v + inflow[w0:][inflow[w0:] > 0].sum()
        holdings.append({"t": t, "gain": float(g_t), "pct": float(g_t / base_t) if base_t > 0 else None})
    total_size = sum(abs(h["gain"]) for h in holdings) or 1.0
    for h in holdings:
        h["share"] = abs(h["gain"]) / total_size
    holdings.sort(key=lambda h: -h["gain"])
    return {"frame": frame, "since": since, "gain": float(gain), "dividends": float(divs[w0:].sum()),
            "twr": float(growth[-1] - 1), "bench_twr": bench_twr, "ret": ret, "bench_ret": bench_ret,
            "drawdown": drawdown, "holdings": holdings,
            "intraday": intra}


# ---------------------------------------------------------------------------
# Tracked 13F funds, by ticker
# ---------------------------------------------------------------------------

class HoldersIndex:
    """What the top-managers 13F snapshot says about each ticker, resolved
    from 13F issuer names (see _tickers_by_cusip)."""

    def __init__(self):
        self.manager_count = 0
        self.names = {}                 # cik -> manager name
        self.holder_counts = Counter()  # ticker -> how many tracked funds hold it
        self.weights = {}               # cik -> {ticker: % of fund}
        self.moves = defaultdict(list)  # ticker -> [notable move dicts]
        self.exits = defaultdict(list)  # ticker -> [funds that sold all of a meaningful position]
        self.largest = {}               # ticker -> [(value $M, cik, % of fund)], largest first
        self.period = None              # the latest quarter end in the snapshot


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


# Securities whose filed names never match a ticker (see
# resolve_ticker_for_security), by CUSIP: the biggest ones people look up.
_CUSIP_TICKERS = {"084670702": "BRK-B", "92532F100": "VRTX", "902973304": "USB", "031100100": "AME",
                  "78462F103": "SPY", "464287200": "IVV", "922908363": "VOO", "46090E103": "QQQ",
                  # Both classes' names match GOOG.
                  "02079K305": "GOOGL", "02079K107": "GOOG"}


def _tickers_by_cusip(spellings, companies):
    """{cusip: ticker} from {cusip: Counter of the names filers use}. Filers
    spell a security many ways and most spellings match no ticker, so each
    one that does votes for its ticker; a stray wrong match is outvoted."""
    resolved, tickers = {}, {}
    for cusip, names in spellings.items():
        votes = Counter()
        for name, n in names.items():
            if name not in resolved:
                resolved[name] = resolve_ticker_for_security(name, companies)
            if resolved[name]:
                votes[resolved[name]] += n
        ticker = _CUSIP_TICKERS.get(cusip) or (votes.most_common(1)[0][0] if votes else None)
        if ticker:
            tickers[cusip] = ticker
    return tickers


def _build_holders_index(companies):
    # Two passes over the snapshot, a line at a time: holding every fund's rows
    # between them cost ~40MB, and the server has 512MB in all.
    index = HoldersIndex()
    spellings = defaultdict(Counter)
    for _cik, comparison in iter_top_managers_snapshot():
        for r in comparison.get("all_positions") or []:
            spellings[r.get("cusip") or ""][sys.intern(" ".join((r.get("issuer") or "").split()))] += 1
    tickers = _tickers_by_cusip(spellings, companies)
    del spellings
    largest = defaultdict(list)
    for cik, comparison in iter_top_managers_snapshot():
        index.manager_count += 1
        index.names[cik] = (comparison.get("manager_name") or "").strip() or cik
        index.period = max(index.period or "", comparison.get("latest_period") or "") or None
        filed = comparison.get("latest_filing_date") or comparison.get("latest_period")
        weights, values = {}, defaultdict(float)
        for r in comparison.get("all_positions") or []:
            ticker = tickers.get(r.get("cusip"))
            if not ticker:
                continue
            weight, change = r.get("portfolio_pct") or 0.0, r.get("delta_shares_pct")
            if not r.get("shares_m"):
                prev_weight = r.get("prev_portfolio_pct") or 0.0
                if prev_weight >= _MOVE_MIN_WEIGHT_PCT:
                    index.exits[ticker].append({"cik": cik, "manager": index.names[cik],
                                                "prev_weight": prev_weight, "date": filed})
                continue
            if ticker not in weights:
                index.holder_counts[ticker] += 1
            weights[ticker] = weights.get(ticker, 0.0) + weight
            values[ticker] += r.get("value_m") or 0.0
            if weight >= _MOVE_MIN_WEIGHT_PCT and (change is None or abs(change) >= _MOVE_MIN_CHANGE_PCT):
                index.moves[ticker].append({
                    "cik": cik, "manager": index.names[cik],
                    "kind": "new" if change is None else "added" if change > 0 else "trimmed",
                    "change_pct": change, "weight": weight, "date": filed,
                })
        for ticker, value in values.items():
            top = largest[ticker]
            top.append((value, cik, weights[ticker]))
            if len(top) > _LARGEST_HOLDERS_N:
                top.remove(min(top))
        index.weights[cik] = {t: w for t, w in weights.items() if w >= _OVERLAP_MIN_WEIGHT_PCT}
    index.largest = {t: sorted(holders, reverse=True) for t, holders in largest.items()}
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


# ---------------------------------------------------------------------------
# Insights: allocation by sector / industry / type, what the ETFs hold, risk
# notes and upcoming earnings / ex-dividend dates. All from fetch_profile
# (cached for hours), so after a portfolio's first look they cost nothing.
# ---------------------------------------------------------------------------

BENCH_SECTORS_FROM = "SPY"  # its sector mix stands in for the S&P 500's
FUNDS = "ETFs & funds"
CASH = "Cash"
UNKNOWN = "Unclassified"
_NY = ZoneInfo("America/New_York")


def profiles(tickers):
    """{ticker: fetch_profile(ticker)} (None where Yahoo has nothing),
    fetched side by side."""
    tickers = list(dict.fromkeys(tickers))
    if not tickers:
        return {}
    with ThreadPoolExecutor(max_workers=min(3, len(tickers))) as pool:
        return dict(zip(tickers, pool.map(fetch_profile, tickers)))


def is_fund(profile):
    return bool(profile) and profile.get("quote_type") in FUND_QUOTE_TYPES


def _ranked(weights):
    # Under 0.05% is rounding dust (e.g. a fund's 0.01% "other").
    return sorted(((k, w) for k, w in weights.items() if w >= 0.05), key=lambda kv: -kv[1])


def allocation_views(rows, totals, profs):
    """The Allocation card's views, each a list of (label, % of portfolio
    value) largest first, cash included:
      sector   -- stocks by sector; ETFs and funds as one slice
      industry -- stocks by industry; ETFs and funds as one slice
      type     -- stocks / ETFs & funds / cash
      inside   -- sectors with each fund split by what it holds, plus bonds
                  and cash held inside funds (None when nothing is a fund)
    plus "companies": what_you_own()."""
    held = [r for r in rows if r["status"] == "open" and r["weight"] > 0]
    sector, industry, kind, inside = Counter(), Counter(), Counter(), Counter()
    any_fund = False
    for r in held:
        p, w = profs.get(r["t"]), r["weight"]
        if is_fund(p):
            any_fund = True
            sector[FUNDS] += w
            industry[FUNDS] += w
            kind[FUNDS] += w
            f = p.get("fund") or {}
            stocks = f.get("stocks") or 0.0
            if stocks and f.get("sectors"):
                for name, share in f["sectors"].items():
                    inside[name] += w * stocks * share
            elif stocks:
                inside[UNKNOWN] += w * stocks
            inside["Bonds"] += w * (f.get("bonds") or 0.0)
            inside[CASH] += w * (f.get("cash") or 0.0)
            rest = 1.0 - stocks - (f.get("bonds") or 0.0) - (f.get("cash") or 0.0)
            inside["Other"] += w * max(rest, 0.0) if f else w
        else:
            name = (p or {}).get("sector") or UNKNOWN
            sector[name] += w
            inside[name] += w
            industry[(p or {}).get("industry") or UNKNOWN] += w
            kind["Stocks"] += w
    cash = totals["cash_weight"]
    for view in (sector, industry, kind, inside):
        if cash > 0:
            view[CASH] += cash
    return {"sector": _ranked(sector), "industry": _ranked(industry), "type": _ranked(kind),
            "inside": _ranked(inside) if any_fund else None,
            "companies": what_you_own(held, profs) if any_fund else None}


def what_you_own(held, profs, limit=10):
    """The companies behind the holdings: each stock held directly plus its
    share of every fund's top holdings, as % of portfolio value. Returns
    {"top": [{"t", "name", "weight", "direct", "via": [(fund, %)]}],
    "coverage": share of the funds' value their listed top holdings cover}."""
    out = {}
    fund_value = covered = 0.0
    for r in held:
        p, w = profs.get(r["t"]), r["weight"]
        if is_fund(p):
            holdings = ((p.get("fund") or {}).get("holdings")) or []
            fund_value += w
            for sym, name, share in holdings:
                e = out.setdefault(sym, {"t": sym, "name": name, "weight": 0.0, "direct": 0.0, "via": []})
                e["weight"] += w * share
                e["via"].append((r["t"], w * share))
                covered += w * share
        else:
            e = out.setdefault(r["t"], {"t": r["t"], "name": (p or {}).get("name") or "", "weight": 0.0,
                                        "direct": 0.0, "via": []})
            e["weight"] += w
            e["direct"] += w
            if not e["name"]:
                e["name"] = (p or {}).get("name") or ""
    top = sorted(out.values(), key=lambda e: -e["weight"])[:limit]
    for e in top:
        e["via"].sort(key=lambda v: -v[1])
    return {"top": top, "coverage": covered / fund_value if fund_value else None}


def bench_sectors():
    """The S&P 500's sector mix ({sector: share of its stocks}), from SPY's
    profile, or {} if Yahoo has none."""
    p = fetch_profile(BENCH_SECTORS_FROM)
    return dict(((p or {}).get("fund") or {}).get("sectors") or {})


def _stock_sector_shares(views):
    """Sector shares of the portfolio's stocks alone (look-through when it
    holds funds) -- comparable with the S&P 500's, which has no cash or
    bonds."""
    src = views["inside"] if views["inside"] is not None else views["sector"]
    skip = {CASH, "Bonds", "Other", FUNDS, UNKNOWN}
    stock = {k: w for k, w in src if k not in skip}
    total = sum(stock.values())
    return {k: w / total * 100 for k, w in stock.items()} if total else {}


def risk_notes(rows, totals, views, profs, bench, limit=5):
    """Plain-language flags about concentration, largest first:
    [{"level": "high" | "watch" | "info", "text"}]. Empty when nothing
    stands out."""
    held = sorted((r for r in rows if r["status"] == "open" and r["weight"] > 0), key=lambda r: -r["weight"])
    notes = []
    for r in held:
        if r["weight"] >= 15 and not is_fund(profs.get(r["t"])):
            notes.append({"level": "high" if r["weight"] >= 25 else "watch", "score": r["weight"],
                          "text": f"{r['t']} is {r['weight']:.0f}% of your portfolio."})
    companies = (views.get("companies") or {}).get("top") or []
    for e in companies:
        hidden = e["weight"] - e["direct"]
        if e["weight"] >= 10 and hidden >= 3:
            funds = ", ".join(f for f, _w in e["via"][:2])
            notes.append({"level": "watch", "score": e["weight"],
                          "text": f"Counting what's inside {funds}, {e['t']} is {e['weight']:.0f}% of your portfolio"
                                  + (f" ({e['direct']:.0f}% held directly)." if e["direct"] else ".")})
    stocks = [r for r in held if not is_fund(profs.get(r["t"]))]
    if len(stocks) >= 4:
        top3 = sum(r["weight"] for r in stocks[:3])
        if top3 >= 60:
            notes.append({"level": "watch", "score": top3 - 30,
                          "text": f"Your 3 largest stocks ({', '.join(r['t'] for r in stocks[:3])}) are "
                                  f"{top3:.0f}% of the portfolio."})
    if bench:
        mine = _stock_sector_shares(views)
        for name, pct in sorted(mine.items(), key=lambda kv: -kv[1]):
            ref = bench.get(name, 0.0) * 100
            if pct >= 25 and pct >= ref + 15:
                notes.append({"level": "high" if pct >= ref + 30 else "watch", "score": pct - ref,
                              "text": f"{name} is {pct:.0f}% of your stocks vs {ref:.0f}% for the S&P 500."})
    if totals["cash_weight"] >= 20:
        notes.append({"level": "info", "score": totals["cash_weight"] / 4,
                      "text": f"{totals['cash_weight']:.0f}% of the portfolio is cash."})
    funds = [r for r in held if is_fund(profs.get(r["t"]))]
    for i, a in enumerate(funds):
        for b in funds[i + 1:]:
            overlap = _fund_overlap(profs[a["t"]], profs[b["t"]])
            if overlap >= 0.6:
                notes.append({"level": "info", "score": 5,
                              "text": f"{a['t']} and {b['t']} largely hold the same top companies "
                                      f"({overlap * 100:.0f}% overlap in their top 10)."})
    order = {"high": 0, "watch": 1, "info": 2}
    notes.sort(key=lambda n: (order[n["level"]], -n["score"]))
    return [{"level": n["level"], "text": n["text"]} for n in notes[:limit]]


def _fund_overlap(pa, pb):
    """Share of the smaller top-holdings list that the other fund holds too,
    weight for weight (1.0 = identical)."""
    ha = {s: w for s, _n, w in (pa.get("fund") or {}).get("holdings") or []}
    hb = {s: w for s, _n, w in (pb.get("fund") or {}).get("holdings") or []}
    base = min(sum(ha.values()), sum(hb.values()))
    if not base:
        return 0.0
    return sum(min(ha[s], hb[s]) for s in ha.keys() & hb.keys()) / base


def earnings_timing(when):
    """"before open" / "after close" / None for a UTC report time."""
    if when is None:
        return None
    ny = when.astimezone(_NY)
    minutes = ny.hour * 60 + ny.minute
    if minutes and minutes < 9 * 60 + 30:
        return "before open"
    if minutes >= 16 * 60:
        return "after close"
    return None


def next_ex_dividend(profile, hist, today):
    """(date, per share, estimated) of the next ex-dividend date, or None:
    Yahoo's announced date when it's still ahead, else the last one plus the
    usual gap between them (median of the last few), if that's ahead."""
    divs = hist["div"] if hist is not None else None
    last_amount = float(divs.iloc[-1]) if divs is not None and len(divs) else None
    announced = (profile or {}).get("ex_div")
    if announced and announced >= today:
        return announced, last_amount, False
    if divs is None or len(divs) < 2:
        return None
    days = [d if isinstance(d, date) and not isinstance(d, datetime) else d.date() for d in divs.index[-5:]]
    gaps = sorted((b - a).days for a, b in zip(days, days[1:]))
    gap = gaps[len(gaps) // 2]
    if gap < 20 or gap > 400:
        return None
    nxt = days[-1] + timedelta(days=gap)
    # Already past with none recorded (Yahoo can lag a few days): the
    # cycle after.
    while nxt < today:
        nxt += timedelta(days=gap)
    return nxt, last_amount, True


def calendar(rows, profs, hists, today=None, days=90):
    """Upcoming earnings and ex-dividend dates for open holdings within
    `days`, soonest first: [{"d", "t", "kind": "earnings" | "exdiv",
    "estimated", "timing" (earnings), "per_share", "amount" (ex-div)}]."""
    today = today or date.today()
    until = today + timedelta(days=days)
    out = []
    for r in rows:
        if r["status"] != "open":
            continue
        p = profs.get(r["t"])
        when = (p or {}).get("next_earnings")
        if when is not None:
            d = when.astimezone(_NY).date()
            if today <= d <= until:
                out.append({"d": d, "t": r["t"], "kind": "earnings", "estimated": p.get("earnings_estimated"),
                            "timing": earnings_timing(when)})
        ex = next_ex_dividend(p, hists.get(r["t"]), today)
        if ex and ex[0] <= until:
            d, per_share, est = ex
            out.append({"d": d, "t": r["t"], "kind": "exdiv", "estimated": est, "per_share": per_share,
                        "amount": per_share * r["shares"] if per_share else None})
    out.sort(key=lambda e: (e["d"], e["t"], e["kind"]))
    return out
