#!/usr/bin/env python3
"""
stock_price.py — fetch stock price history for the Dash app's price chart.

SEC EDGAR (used by company_growth_calc.py) has no price data, so this pulls
from Yahoo Finance via yfinance. Kept separate from company_growth_calc.py
since it's a different data source with its own failure modes (Yahoo
symbols can differ slightly from SEC tickers, e.g. share classes).
"""

import json
import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from curl_cffi import requests as curl_requests
from yfinance.data import YfData, new_session as yf_new_session

_log = logging.getLogger(__name__)


class PriceDataError(Exception):
    """Raised when price history can't be fetched or is empty."""


class HoldingsDataError(Exception):
    """Raised when a fund's top-holdings breakdown can't be fetched or is empty."""


# range key -> yfinance kwargs. Intraday ranges use fine intervals (Yahoo
# only retains 1m data for ~7 days and other intraday data for ~60 days,
# which is why 1D/5D/1M each need a different granularity). "3Y" isn't a
# valid yfinance `period` string, so it's built from explicit start/end;
# "YTD" isn't one either (yfinance has "ytd" for calendar-quarter-based
# tickers only), so it's built from Jan 1 of the current year instead.
_RANGE_CONFIG = {
    # Two days with pre/after-hours bars (same single request -- prepost is
    # just a flag on Yahoo's chart call): before the open, today has only
    # pre-market bars, so the second day keeps the last regular session in
    # reach for callers that want regular hours only. See _select_session.
    "1D": {"period": "2d", "interval": "5m", "prepost": True},
    "5D": {"period": "5d", "interval": "15m"},
    "1M": {"period": "1mo", "interval": "1d"},
    "3M": {"period": "3mo", "interval": "1d"},
    "6M": {"period": "6mo", "interval": "1d"},
    "YTD": {"ytd": True, "interval": "1d"},
    "1Y": {"period": "1y", "interval": "1d"},
    "3Y": {"years_back": 3, "interval": "1d"},
    "ALL": {"period": "max", "interval": "1d"},
}

RANGE_KEYS = ["1D", "5D", "1M", "3M", "6M", "YTD", "1Y", "3Y", "ALL"]
# Ranges whose data moves minute to minute -- the only ones the price chart
# re-polls (see dash_app.py's gate_price_chart_refresh).
LIVE_RANGE_KEYS = ("1D", "5D")

# Price history per (ticker, range), shared by every visitor: each open
# chart re-polls every 15s, so without this N people watching one ticker
# meant N identical Yahoo requests per tick, all from the server's one IP
# (a rate-limit risk for everything else that uses Yahoo). Intraday ranges
# stay as fresh as the chart's own refresh; daily-bar ranges barely change.
_PRICE_CACHE_TTL = {"1D": 15, "5D": 15}
_PRICE_CACHE_TTL_DEFAULT = 300
_PRICE_CACHE_MAX = 500
_price_cache = {}  # (TICKER, range_key) -> (fetched_at, DataFrame)
# (TICKER, range_key) -> {"as_of", "currency"} from the same Yahoo response
# as that key's cached DataFrame -- see fetch_price_as_of.
_price_meta = {}
_price_cache_lock = threading.Lock()
# One lock per key, so concurrent requests for the same ticker/range wait
# for a single in-flight Yahoo fetch instead of each making their own.
_price_fetch_locks = {}

# Daily history for the Portfolio view (see fetch_daily_history), one entry
# per ticker. Kept apart from _price_cache: a portfolio asks for every
# holding at once, often years back, and full DataFrames for all of those in
# the shared cache could push the 512MB instance out of memory. These are
# compact (float32 closes on a plain date index, events kept sparse).
#
# A ticker's history is downloaded in full once, reaching as far back as
# anyone has asked for; after that only the newest few days are fetched and
# spliced on (at most every _DAILY_TOPUP_SECONDS, so today's close-so-far
# stays current), unless they bring a split or dividend -- those rewrite
# Yahoo's adjusted history, so the whole thing is fetched again. Asking
# for an earlier start than what's held extends it with one full fetch.
_DAILY_TOPUP_SECONDS = 900
_DAILY_STORE_MAX = 200
_daily_store = OrderedDict()  # TICKER -> {"since", "at", "history"}
_daily_store_lock = threading.Lock()
_daily_fetch_locks = {}  # TICKER -> Lock: one fetch per ticker at a time
# At most this many of these Yahoo fetches at once, across all requests --
# the server has 4 threads, and a slow Yahoo must not tie up every one of
# them (Render's health check needs one free).
_closes_fetch_slots = threading.BoundedSemaphore(3)
# Days re-fetched on a top-up: covers a weekend + holiday before the last
# row held, and replaces that row (it may have been a mid-session price).
_TOPUP_OVERLAP_DAYS = 7


def fetch_daily_history(ticker, since=None):
    """`ticker`'s daily history from `since` (a date; None = all of it) on
    -- possibly from earlier -- as {"close", "adj", "div", "split"}, each a
    Series on a tz-naive, midnight-normalized DatetimeIndex:
      close -- the real closing price (adjusted for splits, not dividends:
               what the stock actually traded at, in today's share terms)
      adj   -- the close adjusted for dividends too (Yahoo's Adj Close)
      div   -- cash dividend per share (today's share terms) on each
               ex-dividend day; only days with one
      split -- split ratio (new shares per old, e.g. 10.0) on each split
               day; only days with one
    Raises PriceDataError like fetch_price_history. See _daily_store for how
    it's cached."""
    t = ticker.upper()
    want = pd.Timestamp(since) if since is not None else None

    def covers(entry):
        return entry is not None and (entry["since"] is None or (want is not None and entry["since"] <= want))

    with _daily_store_lock:
        entry = _daily_store.get(t)
        if covers(entry) and time.time() - entry["at"] < _DAILY_TOPUP_SECONDS:
            _daily_store.move_to_end(t)
            return entry["history"]
        fetch_lock = _daily_fetch_locks.setdefault(t, threading.Lock())
    with fetch_lock:
        with _daily_store_lock:
            entry = _daily_store.get(t)
            if covers(entry) and time.time() - entry["at"] < _DAILY_TOPUP_SECONDS:
                return entry["history"]
        history = None
        if covers(entry):
            history = _topped_up(t, entry["history"])
            start = entry["since"]
        if history is None:
            # Nothing held, not far back enough, or the top-up brought a
            # split/dividend: one full fetch from the earliest start needed.
            start = want
            if entry is not None:
                start = None if (want is None or entry["since"] is None) else min(want, entry["since"])
            with _closes_fetch_slots:
                df = _fetch_daily_df(t, start=start - pd.Timedelta(days=7) if start is not None else None)
            history = _compact_history(df)
        with _daily_store_lock:
            _daily_store[t] = {"since": start, "at": time.time(), "history": history}
            _daily_store.move_to_end(t)
            while len(_daily_store) > _DAILY_STORE_MAX:
                old, _ = _daily_store.popitem(last=False)
                _daily_fetch_locks.pop(old, None)
        return history


def _topped_up(ticker, history):
    """`history` with its last few days re-fetched, or None if they bring a
    split or dividend it didn't have (or the fetch fails), meaning
    re-fetch it all."""
    close = history["close"]
    if close.empty:
        return None
    start = close.index[-1] - pd.Timedelta(days=_TOPUP_OVERLAP_DAYS)
    try:
        with _closes_fetch_slots:
            fresh = _compact_history(_fetch_daily_df(ticker, start=start))
    except PriceDataError:
        return None
    for kind in ("div", "split"):
        new = fresh[kind]
        if any(day not in history[kind].index for day in new.index):
            return None
    cut = fresh["close"].index[0]
    return {
        "close": pd.concat([close[close.index < cut], fresh["close"]]),
        "adj": pd.concat([history["adj"][history["adj"].index < cut], fresh["adj"]]),
        "div": history["div"],
        "split": history["split"],
    }


def _compact_history(df):
    index = df.index
    if getattr(index, "tz", None) is not None:
        index = index.tz_localize(None)
    df = df.set_axis(index.normalize())
    df = df[~df.index.duplicated(keep="last")]

    def col(name, sparse=False):
        s = df[name] if name in df.columns else pd.Series(0.0, index=df.index)
        s = pd.to_numeric(s, errors="coerce").fillna(0.0)
        return s[s > 0].astype("float64") if sparse else s.astype("float32")

    return {"close": col("Close"), "adj": col("Adj Close") if "Adj Close" in df.columns else col("Close"),
            "div": col("Dividends", sparse=True), "split": col("Stock Splits", sparse=True)}


def _fetch_daily_df(ticker, start=None):
    """Yahoo's daily bars for `ticker` from `start` (a Timestamp; None =
    its whole history), with dividends and splits, not dividend-adjusted."""
    kwargs = {"interval": "1d", "auto_adjust": False, "actions": True}
    if start is None:
        kwargs["period"] = "max"
    else:
        kwargs["start"] = start.date().isoformat()
    try:
        df = yf.Ticker(ticker).history(**kwargs)
    except Exception as e:
        raise PriceDataError(f"Could not fetch price data for {ticker}: {e}") from e
    if df is None or df.empty or "Close" not in df.columns:
        raise PriceDataError(f"No price data available for {ticker}.")
    df = df[~df["Close"].isna()]
    if df.empty:
        raise PriceDataError(f"No price data available for {ticker}.")
    return df


def fetch_price_history(ticker, range_key, extended=False):
    """Return a DataFrame with a DatetimeIndex and 'Close'/'Volume' columns
    for `ticker` over `range_key` (one of RANGE_KEYS). Raises PriceDataError
    if Yahoo Finance has no data for this ticker/range. Briefly cached --
    see _price_cache.

    1D only: by default just the latest regular session's bars; with
    `extended=True`, every bar of the latest trading day -- pre-market and
    after-hours included -- plus a boolean 'Extended' column marking them."""
    return _select_session(_fetch_price_history_cached(ticker, range_key), range_key, extended)


def fetch_price_as_of(ticker, range_key):
    """{"as_of", "currency"} for the last fetch_price_history(ticker,
    range_key): the time of the regular session's latest trade (a tz-aware
    Timestamp in the exchange's zone -- the time of the header's main price)
    and the quote currency. No extra request: both come with the price
    data. Either can be None."""
    return _price_meta.get((ticker.upper(), range_key)) or {"as_of": None, "currency": None}


def _select_session(df, range_key, extended):
    if "Extended" not in df.columns:
        return df[["Close", "Volume"]]
    days = df.index.date
    if extended:
        return df[days == days[-1]]
    regular = df[~df["Extended"]]
    if regular.empty:
        raise PriceDataError(f"No regular-session price data available ({range_key}).")
    regular = regular[regular.index.date == regular.index[-1].date()]
    return regular[["Close", "Volume"]]


def _fetch_price_history_cached(ticker, range_key):
    key = (ticker.upper(), range_key)
    ttl = _PRICE_CACHE_TTL.get(range_key, _PRICE_CACHE_TTL_DEFAULT)
    with _price_cache_lock:
        cached = _price_cache.get(key)
        if cached and time.time() - cached[0] < ttl:
            return cached[1].copy()
        fetch_lock = _price_fetch_locks.setdefault(key, threading.Lock())
    with fetch_lock:
        # Another request may have filled it while this one waited.
        with _price_cache_lock:
            cached = _price_cache.get(key)
            if cached and time.time() - cached[0] < ttl:
                return cached[1].copy()
        df = _fetch_price_history_uncached(ticker, range_key)
        with _price_cache_lock:
            _price_cache[key] = (time.time(), df)
            if len(_price_cache) > _PRICE_CACHE_MAX:
                now = time.time()
                for k, (at, _) in list(_price_cache.items()):
                    if now - at >= _PRICE_CACHE_TTL.get(k[1], _PRICE_CACHE_TTL_DEFAULT):
                        del _price_cache[k]
                        _price_fetch_locks.pop(k, None)
        return df.copy()


def _fetch_price_history_uncached(ticker, range_key):
    config = _RANGE_CONFIG.get(range_key)
    if config is None:
        raise PriceDataError(f"Unknown range '{range_key}'.")

    kwargs = {"interval": config["interval"], "auto_adjust": True}
    if config.get("prepost"):
        kwargs["prepost"] = True
    if "years_back" in config:
        end = date.today()
        start = end - timedelta(days=365 * config["years_back"])
        kwargs["start"] = start.isoformat()
        kwargs["end"] = end.isoformat()
    elif config.get("ytd"):
        today = date.today()
        kwargs["start"] = date(today.year, 1, 1).isoformat()
        kwargs["end"] = today.isoformat()
    else:
        kwargs["period"] = config["period"]

    try:
        ticker_obj = yf.Ticker(ticker)
        df = ticker_obj.history(**kwargs)
    except Exception as e:
        raise PriceDataError(f"Could not fetch price data for {ticker}: {e}") from e
    try:
        meta = ticker_obj.history_metadata or {}
        _price_meta[(ticker.upper(), range_key)] = {"as_of": meta.get("regularMarketTime"),
                                                    "currency": meta.get("currency")}
    except Exception:
        pass

    if df is None or df.empty or "Close" not in df.columns:
        raise PriceDataError(f"No price data available for {ticker} ({range_key}).")

    df = df[~df["Close"].isna()]
    if df.empty:
        raise PriceDataError(f"No price data available for {ticker} ({range_key}).")

    if "Volume" not in df.columns:
        df = df.assign(Volume=None)

    if not config.get("prepost"):
        return df[["Close", "Volume"]]
    return df[["Close", "Volume"]].assign(Extended=_extended_mask(df.index, ticker_obj.history_metadata))


def _extended_mask(index, metadata):
    """True for bars outside each day's regular session, per Yahoo's own
    tradingPeriods (so non-US exchanges' hours are right too). All False
    when Yahoo doesn't say -- e.g. crypto, which has no pre/post sessions."""
    periods = (metadata or {}).get("tradingPeriods")
    mask = pd.Series(False, index=index)
    if not isinstance(periods, pd.DataFrame) or not {"start", "end"} <= set(periods.columns):
        return mask.values
    for _, row in periods.iterrows():
        start, end = row["start"], row["end"]
        same_day = index.date == start.date()
        mask[same_day & ((index < start) | (index >= end))] = True
    return mask.values


# fetch_ticker_overview results: the KPI tiles render once as soon as a
# ticker is picked and again when its SEC data (ROIC) arrives a moment later,
# and the earnings chart reads the fiscal year-end from the same overview --
# without this, each of those would be its own Yahoo round trip. A live fetch
# is kept half an hour (nothing in it moves minute to minute, and every one
# is a crumb-token request -- the kind Yahoo cuts the production server off
# from); one built from the snapshot only a couple of minutes, so its market
# cap and P/Es keep following the price.
_OVERVIEW_CACHE_TTL = 30 * 60
_OVERVIEW_SNAPSHOT_CACHE_TTL = 120
_overview_cache = {}  # TICKER -> (expires_at, overview)


# Written by build_overview_snapshot.py (a GitHub Action, weekdays): each
# S&P 500 stock's _fetch_ticker_overview_uncached dict plus "fetched" (its
# date), as {"as_of", "overviews": {SYMBOL: overview}}. Yahoo stopped handing
# the production server the crumb its quoteSummary and options endpoints need
# (see fetch_sp500_quotes), while GitHub's runners still get one -- so in
# production the KPI tiles' numbers come from here; a live fetch wins field by
# field wherever it works.
OVERVIEW_SNAPSHOT_PATH = Path(__file__).parent / "data" / "overview_snapshot.json"
# An entry older than this is left out rather than shown as current.
_SNAPSHOT_MAX_AGE_DAYS = 14
# An entry at most this old is used on its own, with no live Yahoo request:
# it's from the latest weekday run (allowing for a weekend and GitHub's late
# starts). An older one -- the snapshot job has stopped -- is only a fallback.
_SNAPSHOT_FIRST_MAX_AGE_DAYS = 4
_overview_snapshot_cache = None  # (mtime, parsed file)
# After this many live overview fetches in a row fail (any tickers), stop
# asking Yahoo for _OVERVIEW_BACKOFF seconds: each failed call is slow, and on
# the production server it fails every time.
_OVERVIEW_FAILS_BEFORE_BACKOFF = 3
_OVERVIEW_BACKOFF = 15 * 60
_overview_fail_streak = 0
_overview_retry_at = 0.0


def _load_json_snapshot(path, cache):
    """(mtime, parsed JSON) for `path`, reusing `cache` while the file is
    unchanged; (None, None) if it's missing or unreadable."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None, None
    if cache and cache[0] == mtime:
        return cache
    try:
        return mtime, json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return mtime, None


def _recent(iso_date, max_age_days=_SNAPSHOT_MAX_AGE_DAYS):
    try:
        return (date.today() - date.fromisoformat(iso_date[:10])).days <= max_age_days
    except (TypeError, ValueError):
        return False


def _snapshot_overview(key, max_age_days=_SNAPSHOT_MAX_AGE_DAYS):
    """`key`'s overview from OVERVIEW_SNAPSHOT_PATH, with its market cap and
    P/Es scaled from the snapshot's share price to today's (from the
    token-free chart endpoint, fetch_quotes) and current_price set to it.
    None if the snapshot has no entry for `key` within `max_age_days`."""
    global _overview_snapshot_cache
    _overview_snapshot_cache = _load_json_snapshot(OVERVIEW_SNAPSHOT_PATH, _overview_snapshot_cache)
    entry = ((_overview_snapshot_cache[1] or {}).get("overviews") or {}).get(key)
    if not entry or not _recent(entry.get("fetched"), max_age_days):
        return None
    overview = dict(entry)
    then = overview.get("current_price")
    now = (fetch_quotes([key]).get(key) or {}).get("price")
    if then and now:
        for field in ("market_cap", "trailing_pe", "forward_pe"):
            if overview.get(field) is not None:
                overview[field] *= now / then
        overview["current_price"] = now
    return overview


# yfinance fetches Yahoo's cookie and crumb token once per process and keeps
# reusing them (the cookie also on disk). Once Yahoo stops honoring them it can
# stay stuck: its one retry switches to a "csrf" cookie flow that fails from
# cloud servers too, and a 429 on the crumb request is itself saved as the
# crumb. Only a restart used to clear that. _reset_yahoo_session does what a
# restart does, after a failure -- at most every _YAHOO_RESET_INTERVAL, since
# the crumb request is itself the rate-limited one.
_YAHOO_RESET_INTERVAL = 15 * 60
_yahoo_reset_at = 0.0
_yahoo_reset_guard = threading.Lock()


def _reset_yahoo_session(reason):
    """Swap yfinance's session for a new one and forget its cookie (also the
    one saved on disk), crumb and cached responses, so the next request
    starts over the way a fresh process does. Returns False (doing nothing)
    if a reset happened within _YAHOO_RESET_INTERVAL. Relies on YfData's
    private attributes (yfinance 1.7); a version without them just skips it."""
    global _yahoo_reset_at
    if not _yahoo_reset_guard.acquire(blocking=False):
        return False  # another thread is resetting right now
    try:
        if time.time() - _yahoo_reset_at < _YAHOO_RESET_INTERVAL:
            return False
        _yahoo_reset_at = time.time()
        data = YfData()
        with data._cookie_lock:
            old = data._session
            data._session = yf_new_session()
            data._cookie = None
            data._crumb = None
            data._cookie_strategy = "basic"
        yf.cache.get_cookie_cache().store("curlCffi", None)
        _drop_yfinance_response_cache()
        try:
            old.close()
        except Exception:
            pass
        _log.warning("Reset the Yahoo session after: %s", str(reason)[:200])
        return True
    except Exception as e:
        _log.warning("Couldn't reset the Yahoo session: %s", e)
        return False
    finally:
        _yahoo_reset_guard.release()


def _fetch_with_reset(fetch, ticker, what):
    """fetch(ticker); if that raises, reset the Yahoo session (when allowed)
    and try once more, logging how the retry went. Raises the last error."""
    try:
        return fetch(ticker)
    except Exception as e:
        if not _reset_yahoo_session(f"{what} for {ticker} failed: {e}"):
            raise
    try:
        result = fetch(ticker)
    except Exception as e:
        _log.warning("Yahoo %s for %s still failing after the reset: %s", what, ticker, str(e)[:300])
        raise
    _log.warning("Yahoo %s for %s works again after the reset", what, ticker)
    return result


def _note_overview_failure(ticker, error):
    global _overview_fail_streak, _overview_retry_at
    _overview_fail_streak += 1
    backoff = _overview_fail_streak >= _OVERVIEW_FAILS_BEFORE_BACKOFF
    if backoff:
        _overview_retry_at = time.time() + _OVERVIEW_BACKOFF
        _overview_fail_streak = 0
    _log.warning("Yahoo overview for %s failed: %s%s", ticker, str(error)[:300],
                 f" -- skipping Yahoo overviews for {_OVERVIEW_BACKOFF // 60} min" if backoff else "")


def fetch_ticker_overview(ticker):
    """Return a dict of yfinance's own overview stats for `ticker` (market
    cap, trailing P/E, trailing-twelve-month revenue, net margin, exchange,
    sector, industry, business summary, analyst price target and buy/hold/sell split,
    last fiscal year-end as an ISO date) for the Company Tracker's KPI tiles
    and description. Individual
    fields come back None when yfinance doesn't have them for this ticker
    (e.g. ETFs have no P/E or analyst coverage). A stock in the overview
    snapshot with a current entry is served from it without asking Yahoo
    at all. Otherwise it's a live fetch (resetting the Yahoo session and
    retrying once if that fails), with any field it leaves empty -- or all
    of them, when it fails -- from an older snapshot entry if there is one.
    Only raises if neither has the ticker."""
    global _overview_fail_streak
    key = ticker.upper()
    cached = _overview_cache.get(key)
    if cached and time.time() < cached[0]:
        return cached[1]
    overview = _snapshot_overview(key, _SNAPSHOT_FIRST_MAX_AGE_DAYS)
    ttl = _OVERVIEW_SNAPSHOT_CACHE_TTL
    if overview is None:
        live = error = None
        if time.time() >= _overview_retry_at:
            try:
                live = _fetch_with_reset(_fetch_ticker_overview_uncached, ticker, "overview")
                _overview_fail_streak = 0
            except PriceDataError as e:
                error = e
                _note_overview_failure(ticker, e)
        else:
            error = PriceDataError(f"Skipping Yahoo's overview for {ticker} after repeated failures.")
        snapshot = None if live and all(v is not None for v in live.values()) else _snapshot_overview(key)
        if live is None and snapshot is None:
            raise error
        overview = {**(snapshot or {}), **{k: v for k, v in (live or {}).items() if v is not None or not snapshot}}
        ttl = _OVERVIEW_CACHE_TTL if live is not None else _OVERVIEW_SNAPSHOT_CACHE_TTL
    _overview_cache[key] = (time.time() + ttl, overview)
    if len(_overview_cache) > 200:
        for stale in [k for k, (expires, _) in _overview_cache.items() if time.time() >= expires]:
            del _overview_cache[stale]
    return overview


def _fetch_ticker_overview_uncached(ticker):
    try:
        ticker_obj = yf.Ticker(ticker)
        info = ticker_obj.info
    except Exception as e:
        raise PriceDataError(f"Could not fetch overview data for {ticker}: {e}") from e
    if not info:
        raise PriceDataError(f"No overview data available for {ticker}.")
    return {
        "market_cap": info.get("marketCap"),
        "trailing_pe": info.get("trailingPE"),
        "forward_pe": info.get("forwardPE"),
        "revenue_ttm": info.get("totalRevenue"),
        "net_margin": info.get("profitMargins"),
        "exchange": info.get("fullExchangeName") or info.get("exchange"),
        "sector": info.get("sector"),
        "business_summary": info.get("longBusinessSummary"),
        "industry": info.get("industry"),
        "current_price": info.get("currentPrice") or info.get("regularMarketPrice"),
        "target_mean_price": info.get("targetMeanPrice"),
        # Shares held, as a fraction of shares outstanding. Institutions'
        # is summed from 13F filings, so it can top 1.0 (lent-out shares
        # counted twice, stale filings); Yahoo has no retail figure.
        "pct_institutions": info.get("heldPercentInstitutions"),
        "pct_insiders": info.get("heldPercentInsiders"),
        # Short interest, reported twice a month (FINRA), so it lags by a
        # couple of weeks. short_ratio is days to cover: shares short over
        # average daily volume.
        "short_pct_float": info.get("shortPercentOfFloat"),
        "short_ratio": info.get("shortRatio"),
        "shares_short": info.get("sharesShort"),
        "shares_short_prior": info.get("sharesShortPriorMonth"),
        "fiscal_year_end": (date.fromtimestamp(info["lastFiscalYearEnd"]).isoformat()
                            if info.get("lastFiscalYearEnd") else None),
        **_fetch_analyst_split(ticker_obj),
    }


# Slow-changing facts per ticker for the Portfolio view's insights (sector,
# 52-week range, next earnings, ETF breakdown...), see fetch_profile. A
# portfolio asks for every holding at once, so these are kept for hours,
# not fetch_ticker_overview's 2 minutes: nothing here moves within a day
# except the 52-week range at its edges. A failed fetch is remembered for a
# few minutes so a Yahoo outage doesn't turn every re-render into N retries.
_PROFILE_TTL = 6 * 3600
_PROFILE_FAIL_TTL = 600
_PROFILE_MAX = 400
_profile_cache = OrderedDict()  # TICKER -> (fetched_at, profile dict or None)
_profile_lock = threading.Lock()
_profile_fetch_locks = {}  # TICKER -> Lock: one fetch per ticker at a time

# Yahoo's fund sector keys -> the sector names it gives stocks.
FUND_SECTOR_NAMES = {
    "technology": "Technology", "financial_services": "Financial Services", "healthcare": "Healthcare",
    "consumer_cyclical": "Consumer Cyclical", "consumer_defensive": "Consumer Defensive",
    "communication_services": "Communication Services", "industrials": "Industrials", "energy": "Energy",
    "utilities": "Utilities", "realestate": "Real Estate", "basic_materials": "Basic Materials",
}
FUND_QUOTE_TYPES = ("ETF", "MUTUALFUND")


def fetch_profile(ticker):
    """Facts about `ticker` that change slowly, for the Portfolio view, or
    None if Yahoo has nothing (never raises). Dates are dates; next_earnings
    is a UTC datetime. For funds (quote_type ETF / MUTUALFUND), "fund" holds
    its sector mix ({sector name: share of the fund's stocks}), asset mix
    (stocks / bonds / cash / other, shares of the fund) and top holdings
    ([(symbol, name, share of fund)], usually 10)."""
    t = ticker.upper()
    with _profile_lock:
        hit = _profile_cache.get(t)
        if hit and time.time() - hit[0] < (_PROFILE_TTL if hit[1] is not None else _PROFILE_FAIL_TTL):
            _profile_cache.move_to_end(t)
            return hit[1]
        fetch_lock = _profile_fetch_locks.setdefault(t, threading.Lock())
    with fetch_lock:
        with _profile_lock:
            hit = _profile_cache.get(t)
            if hit and time.time() - hit[0] < (_PROFILE_TTL if hit[1] is not None else _PROFILE_FAIL_TTL):
                return hit[1]
        try:
            with _closes_fetch_slots:
                profile = _fetch_profile_uncached(t)
        except Exception as e:  # noqa: BLE001 -- best-effort; logged, cached briefly
            _log.warning("profile for %s failed: %s", t, e)
            profile = None
        with _profile_lock:
            _profile_cache[t] = (time.time(), profile)
            _profile_cache.move_to_end(t)
            while len(_profile_cache) > _PROFILE_MAX:
                old, _ = _profile_cache.popitem(last=False)
                _profile_fetch_locks.pop(old, None)
        return profile


def _ts_date(v):
    return datetime.fromtimestamp(v, ZoneInfo("UTC")).date() if isinstance(v, (int, float)) and v > 0 else None


def _fetch_profile_uncached(t):
    obj = yf.Ticker(t)
    info = obj.info or {}
    if not info or not (info.get("quoteType") or info.get("shortName")):
        return None
    now = time.time()
    # earningsTimestamp is the last report (or the next, once it's set);
    # earningsTimestampStart the next one, often Yahoo's estimate.
    upcoming = [v for v in (info.get("earningsTimestamp"), info.get("earningsTimestampStart"))
                if isinstance(v, (int, float)) and v > now - 86400]
    nxt = min(upcoming) if upcoming else None
    quote_type = (info.get("quoteType") or "").upper()
    profile = {
        "name": info.get("longName") or info.get("shortName"),
        "quote_type": quote_type,
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        "category": info.get("category"),
        "fund_family": info.get("fundFamily"),
        "low52": info.get("fiftyTwoWeekLow"),
        "high52": info.get("fiftyTwoWeekHigh"),
        "market_cap": info.get("marketCap"),
        "total_assets": info.get("totalAssets"),
        "expense_ratio": info.get("netExpenseRatio"),
        "trailing_pe": info.get("trailingPE"),
        "forward_pe": info.get("forwardPE"),
        # Percent (2.98 = 2.98%) in this yfinance version.
        "div_yield": info.get("dividendYield"),
        "div_rate": info.get("dividendRate"),
        "ex_div": _ts_date(info.get("exDividendDate")),
        "next_earnings": datetime.fromtimestamp(nxt, ZoneInfo("UTC")) if nxt else None,
        "earnings_estimated": bool(info.get("isEarningsDateEstimate")) if nxt else False,
        "target_mean": info.get("targetMeanPrice"),
        "target_low": info.get("targetLowPrice"),
        "target_high": info.get("targetHighPrice"),
        "analysts": info.get("numberOfAnalystOpinions"),
        "short_pct_float": info.get("shortPercentOfFloat"),
        "short_ratio": info.get("shortRatio"),
        "short_date": _ts_date(info.get("dateShortInterest")),
        "fund": None,
    }
    if quote_type in FUND_QUOTE_TYPES:
        profile["fund"] = _fund_breakdown(obj)
    return profile


def _fund_breakdown(obj):
    """A fund's sector mix, asset mix and top holdings, or None."""
    try:
        fd = obj.funds_data
        sectors = {FUND_SECTOR_NAMES.get(k, k.replace("_", " ").title()): float(v)
                   for k, v in (fd.sector_weightings or {}).items() if v}
        assets = fd.asset_classes or {}
        top = fd.top_holdings
        holdings = []
        if top is not None and not top.empty:
            for sym, row in top.iterrows():
                holdings.append((str(sym).upper(), str(row.get("Name") or sym), float(row.get("Holding Percent") or 0)))
    except Exception as e:  # noqa: BLE001
        _log.warning("fund breakdown failed: %s", e)
        return None
    total = sum(sectors.values())
    return {
        "sectors": {k: v / total for k, v in sectors.items()} if total else {},
        "stocks": float(assets.get("stockPosition") or 0),
        "bonds": float(assets.get("bondPosition") or 0),
        "cash": float(assets.get("cashPosition") or 0),
        "other": float((assets.get("otherPosition") or 0) + (assets.get("preferredPosition") or 0)
                       + (assets.get("convertiblePosition") or 0)),
        "holdings": holdings,
    }


_ANALYST_TTL = 6 * 3600
_analyst_cache = OrderedDict()  # TICKER -> (fetched_at, split dict)
_analyst_lock = threading.Lock()


def fetch_analyst_split(ticker):
    """Buy / hold / sell shares of analyst ratings (see _fetch_analyst_split),
    cached for hours -- for the Portfolio view's row details."""
    t = ticker.upper()
    with _analyst_lock:
        hit = _analyst_cache.get(t)
        if hit and time.time() - hit[0] < _ANALYST_TTL:
            return hit[1]
    split = _fetch_analyst_split(yf.Ticker(t))
    split = {k: (float(v) if v is not None else None) for k, v in split.items()}
    with _analyst_lock:
        _analyst_cache[t] = (time.time(), split)
        while len(_analyst_cache) > _PROFILE_MAX:
            _analyst_cache.popitem(last=False)
    return split


# fetch_put_call_ratio results per ticker. Open interest is only updated
# once a day (after the previous session settles), so an hour is plenty --
# and it keeps this to a handful of Yahoo requests per ticker per hour.
_PUT_CALL_CACHE_TTL = 3600
_PUT_CALL_WINDOW_DAYS = 30
_put_call_cache = {}


def fetch_put_call_ratio(ticker):
    """{"ratio", "call_oi", "put_oi"}: put/call open interest summed over
    every option expiration in the next 30 days -- one Yahoo request for
    the expiration list plus one per expiration (typically 4-8). All None
    when the ticker has no listed options or Yahoo fails; never raises.
    An S&P 500 stock's figures come from the latest options snapshot
    (OPTIONS_HISTORY_PATH, the same 30-day sum taken that morning) with its
    date as "as_of" -- without a Yahoo request while it's current, and as the
    fallback when Yahoo has nothing."""
    key = ticker.upper()
    cached = _put_call_cache.get(key)
    if cached and time.time() - cached[0] < _PUT_CALL_CACHE_TTL:
        return cached[1]
    # Open interest only changes overnight, so this morning's snapshot is as
    # good as a live read for an S&P 500 stock -- and needs no crumb.
    result = _snapshot_put_call(key, max_age_days=_SNAPSHOT_FIRST_MAX_AGE_DAYS)
    if result is None:
        result = _fetch_put_call_ratio_uncached(ticker)
    if result["ratio"] is None:
        result = _snapshot_put_call(key) or result
    _put_call_cache[key] = (time.time(), result)
    if len(_put_call_cache) > 200:
        for stale in [k for k, (at, _) in _put_call_cache.items() if time.time() - at >= _PUT_CALL_CACHE_TTL]:
            del _put_call_cache[stale]
    return result


def fetch_open_interest(ticker, pause=0.0):
    """(call_oi, put_oi) summed over every option expiration in the next
    _PUT_CALL_WINDOW_DAYS days -- one Yahoo request for the expiration list
    plus one per expiration, sleeping `pause` seconds before each chain (the
    options snapshot build uses that to stay under Yahoo's rate limits).
    Raises whatever yfinance raises; (0, 0) when there are no options."""
    ticker_obj = yf.Ticker(ticker)
    horizon = date.today() + timedelta(days=_PUT_CALL_WINDOW_DAYS)
    expirations = [e for e in ticker_obj.options if date.fromisoformat(e) <= horizon]
    call_oi = put_oi = 0
    for expiration in expirations:
        if pause:
            time.sleep(pause)
        chain = ticker_obj.option_chain(expiration)
        call_oi += int(chain.calls["openInterest"].fillna(0).sum())
        put_oi += int(chain.puts["openInterest"].fillna(0).sum())
    return call_oi, put_oi


_options_history_cache = None  # (mtime, parsed OPTIONS_HISTORY_PATH)


def _snapshot_put_call(key, max_age_days=7):
    """fetch_put_call_ratio's dict for `key` from the options snapshot's
    latest day, or None if that's older than `max_age_days` or lacks `key`."""
    global _options_history_cache
    _options_history_cache = _load_json_snapshot(OPTIONS_HISTORY_PATH, _options_history_cache)
    days = (_options_history_cache[1] or {}).get("days") or []
    if not days or not _recent(days[-1].get("date"), max_age_days):
        return None
    oi = days[-1]["oi"].get(key)
    if not oi or not oi[0]:
        return None
    call_oi, put_oi = oi
    return {"ratio": put_oi / call_oi, "call_oi": call_oi, "put_oi": put_oi, "as_of": days[-1]["date"]}


def _fetch_put_call_ratio_uncached(ticker):
    empty = {"ratio": None, "call_oi": None, "put_oi": None}
    try:
        call_oi, put_oi = _fetch_with_reset(fetch_open_interest, ticker, "options")
    except Exception as e:
        _log.warning("Yahoo options for %s failed: %s", ticker, str(e)[:300])
        return empty
    if not call_oi:
        return empty
    return {"ratio": put_oi / call_oi, "call_oi": call_oi, "put_oi": put_oi}


# fetch_option_chain results per ticker, for the company page's Options
# section. Open interest only changes overnight, but implied volatility moves
# with the market, so half an hour.
_OPTION_CHAIN_CACHE_TTL = 1800
_OPTION_CHAIN_CACHE_MAX = 200
_option_chain_cache = {}
_option_chain_cache_lock = threading.Lock()
# Which expirations to fetch: the next few (whatever their kind) plus the
# monthly ones out to about nine months -- enough for a term structure
# without a request for each of a mega-cap's 25+ daily and weekly dates.
_OPTION_CHAIN_NEAR = 3
_OPTION_CHAIN_HORIZON_DAYS = 270
_OPTION_CHAIN_MAX_EXPIRATIONS = 10
_NO_OPTIONS = "No listed options"


def _is_monthly_expiration(iso, listed):
    """True for the standard monthly expiration: the third Friday, or the
    Thursday before it when that Friday is a market holiday."""
    d = date.fromisoformat(iso)
    if d.weekday() == 4:
        return 15 <= d.day <= 21
    return (d.weekday() == 3 and 14 <= d.day <= 20
            and (d + timedelta(days=1)).isoformat() not in listed)


def _atm_iv(calls, puts, spot):
    """The mean implied volatility of the call and the put nearest `spot`
    that have a real two-sided quote -- Yahoo's IV for a contract with no
    bid reads as ~0 (or a wild number), mostly at far-out strikes. None if
    neither side has one."""
    ivs = []
    for side in (calls, puts):
        quoted = side[(side["bid"] > 0) & (side["ask"] > 0)
                      & (side["impliedVolatility"] > 0.01) & (side["impliedVolatility"] < 5)]
        if not quoted.empty:
            ivs.append(float(quoted.loc[(quoted["strike"] - spot).abs().idxmin(), "impliedVolatility"]))
    return sum(ivs) / len(ivs) if ivs else None


def _max_pain(strikes, call_oi, put_oi):
    """The strike where, if the stock settled there at expiration, the
    options' holders would collect the least in all -- each candidate's
    payout summed over every call below it and every put above it."""
    best, best_pain = None, None
    for s in strikes:
        pain = sum(oi * (s - k) for k, oi in zip(strikes, call_oi) if k < s)
        pain += sum(oi * (k - s) for k, oi in zip(strikes, put_oi) if k > s)
        if best_pain is None or pain < best_pain:
            best, best_pain = s, pain
    return best


def _chain_expiration(chain, iso, spot, today):
    calls, puts = chain.calls, chain.puts
    strikes = sorted(set(calls["strike"]) | set(puts["strike"]))

    def by_strike(side, column):
        values = side.set_index("strike")[column].fillna(0)
        values = values[~values.index.duplicated()]
        return [int(values.get(k, 0)) for k in strikes]

    call_oi, put_oi = by_strike(calls, "openInterest"), by_strike(puts, "openInterest")
    days = (date.fromisoformat(iso) - today).days
    iv = _atm_iv(calls, puts, spot)
    return {
        "date": iso,
        "days": days,
        "strikes": [float(k) for k in strikes],
        "call_oi": call_oi,
        "put_oi": put_oi,
        "call_volume": by_strike(calls, "volume"),
        "put_volume": by_strike(puts, "volume"),
        "atm_iv": iv,
        # One standard deviation of the price at expiration, as the
        # options price it: spot x IV x sqrt(years). Nothing for a
        # same-day expiration, whose IV is mostly noise.
        "expected_move": spot * iv * (days / 365) ** 0.5 if iv and days > 0 else None,
        "max_pain": _max_pain(strikes, call_oi, put_oi) if any(call_oi) or any(put_oi) else None,
    }


def _fetch_option_chain_uncached(ticker):
    """fetch_option_chain's dict, or None when the ticker has no listed
    options (or none with open interest). Raises whatever yfinance raises --
    a ticker with no options isn't an error, so it doesn't make
    _fetch_with_reset reset the Yahoo session."""
    ticker_obj = yf.Ticker(ticker)
    listed = list(ticker_obj.options)
    if not listed:
        return None
    today = datetime.now(ZoneInfo("America/New_York")).date()
    horizon = today + timedelta(days=_OPTION_CHAIN_HORIZON_DAYS)
    listed_set = set(listed)
    upcoming = [e for e in listed if date.fromisoformat(e) >= today]
    wanted = upcoming[:_OPTION_CHAIN_NEAR] + [
        e for e in upcoming[_OPTION_CHAIN_NEAR:]
        if date.fromisoformat(e) <= horizon and _is_monthly_expiration(e, listed_set)]
    wanted = wanted[:_OPTION_CHAIN_MAX_EXPIRATIONS]
    if not wanted:
        return None

    spot = as_of = None
    expirations = []
    for iso in wanted:
        chain = ticker_obj.option_chain(iso)
        if spot is None:
            underlying = chain.underlying or {}
            spot = underlying.get("regularMarketPrice")
            as_of = underlying.get("regularMarketTime")
            if not spot:
                raise ValueError(f"no underlying price in {ticker}'s option chain")
        expiration = _chain_expiration(chain, iso, spot, today)
        expiration["monthly"] = _is_monthly_expiration(iso, listed_set)
        expirations.append(expiration)
    if not any(any(e["call_oi"]) or any(e["put_oi"]) for e in expirations):
        return None
    return {
        "spot": float(spot),
        "as_of": (datetime.fromtimestamp(as_of, ZoneInfo("America/New_York")).isoformat()
                  if as_of else None),
        "expirations": expirations,
    }


def fetch_option_chain(ticker):
    """{"spot", "as_of", "expirations"} for the company page's Options
    section, from Yahoo's option chains (the data behind its Options page).
    "expirations" lists the next few expirations plus the monthly ones out
    to about nine months, oldest first, each as {"date", "days", "monthly",
    "strikes", "call_oi", "put_oi", "call_volume", "put_volume" (lists
    aligned with "strikes"), "atm_iv", "expected_move", "max_pain"}.
    "as_of" is the underlying's last regular-session trade (ISO, ET).

    That's one Yahoo request for the expiration list plus one per
    expiration (up to _OPTION_CHAIN_MAX_EXPIRATIONS), cached per ticker for
    _OPTION_CHAIN_CACHE_TTL. Raises PriceDataError when the ticker has no
    listed options (remembered, like the earnings history's "none") or
    Yahoo fails (not remembered)."""
    key = ticker.upper()
    cached = _option_chain_cache.get(key)
    if cached and time.time() - cached[0] < _OPTION_CHAIN_CACHE_TTL:
        if isinstance(cached[1], str):
            raise PriceDataError(cached[1])
        return cached[1]
    try:
        result = _fetch_with_reset(_fetch_option_chain_uncached, key, "option chain")
    except Exception as e:
        _log.warning("Yahoo option chain for %s failed: %s", key, str(e)[:300])
        raise PriceDataError(f"Couldn't load {key}'s option chain") from e
    if result is None:
        _store_option_chain(key, _NO_OPTIONS)
        raise PriceDataError(_NO_OPTIONS)
    _store_option_chain(key, result)
    return result


def _store_option_chain(key, value):
    with _option_chain_cache_lock:
        _option_chain_cache[key] = (time.time(), value)
        if len(_option_chain_cache) > _OPTION_CHAIN_CACHE_MAX:
            oldest = min(_option_chain_cache, key=lambda k: _option_chain_cache[k][0])
            del _option_chain_cache[oldest]


# Written by build_options_snapshot.py before each US session: the last few
# trading days' call/put open interest for every S&P 500 stock, as
# {"days": [{"date": "YYYY-MM-DD", "oi": {symbol: [call_oi, put_oi]}}, ...]},
# oldest first. Yahoo keeps no open-interest history, so this file is the
# only way to compare one session's positioning with the one before.
OPTIONS_HISTORY_PATH = Path(__file__).parent / "data" / "options_ratio_history.json"
# Both sessions need at least this many contracts open (calls + puts) for a
# stock to be ranked -- below it, a handful of contracts swings the ratio
# wildly and crowds out the stocks where positioning really moved.
OPTIONS_MOVERS_MIN_OI = 5000
_options_movers_cache = None


def load_options_movers():
    """{"gainers", "losers", "as_of", "prev_date"} from OPTIONS_HISTORY_PATH:
    each list holds one {symbol, ratio, prev_ratio, change_pct, call_oi,
    put_oi} per stock (ratio = call OI / put OI), ranked by the ratio's %
    change between the two latest snapshots -- biggest rise first in
    gainers, biggest fall first in losers. None until the file has two days
    to compare. Re-read only when the file changes."""
    global _options_movers_cache
    try:
        mtime = OPTIONS_HISTORY_PATH.stat().st_mtime
    except FileNotFoundError:
        return None
    if _options_movers_cache and _options_movers_cache[0] == mtime:
        return _options_movers_cache[1]
    try:
        days = json.loads(OPTIONS_HISTORY_PATH.read_text(encoding="utf-8"))["days"]
    except (OSError, ValueError, KeyError):
        return None
    result = None
    if len(days) >= 2:
        prev, latest = days[-2], days[-1]
        rows = []
        for symbol, (call_oi, put_oi) in latest["oi"].items():
            prev_oi = prev["oi"].get(symbol)
            if not prev_oi:
                continue
            prev_call, prev_put = prev_oi
            if not (put_oi and prev_put and call_oi and prev_call):
                continue
            if min(call_oi + put_oi, prev_call + prev_put) < OPTIONS_MOVERS_MIN_OI:
                continue
            ratio, prev_ratio = call_oi / put_oi, prev_call / prev_put
            rows.append({"symbol": symbol, "ratio": ratio, "prev_ratio": prev_ratio,
                         "change_pct": (ratio / prev_ratio - 1) * 100,
                         "call_oi": call_oi, "put_oi": put_oi})
        rows.sort(key=lambda r: r["change_pct"], reverse=True)
        result = {
            "gainers": [r for r in rows if r["change_pct"] > 0],
            "losers": [r for r in reversed(rows) if r["change_pct"] < 0],
            "as_of": latest["date"],
            "prev_date": prev["date"],
        }
    _options_movers_cache = (mtime, result)
    return result


def _fetch_analyst_split(ticker_obj):
    """{"pct_buy", "pct_hold", "pct_sell"} (0-1 fractions) plus
    "rating_count" from Yahoo's current-month recommendation counts, with
    strong buy/sell folded into buy/sell. A separate Yahoo request from
    .info, so it's best-effort on its own -- everything comes back None
    rather than failing the overview."""
    empty = {"pct_buy": None, "pct_hold": None, "pct_sell": None, "rating_count": None}
    try:
        recs = ticker_obj.recommendations
    except Exception:
        return empty
    if recs is None or recs.empty:
        return empty
    # Row "0m" is the current month; fall back to the first row if Yahoo
    # ever stops labeling periods.
    current = recs[recs["period"] == "0m"] if "period" in recs.columns else recs
    row = (current if not current.empty else recs).iloc[0]
    buy = row.get("strongBuy", 0) + row.get("buy", 0)
    hold = row.get("hold", 0)
    sell = row.get("sell", 0) + row.get("strongSell", 0)
    total = buy + hold + sell
    if not total:
        return empty
    return {"pct_buy": buy / total, "pct_hold": hold / total, "pct_sell": sell / total,
            "rating_count": int(total)}


# Parsed earnings results per ticker -- a few small dicts each, instead of
# the ~1MB Yahoo calendar page they're scraped from. Short-lived enough to
# pick up a fresh report the same day; capped so it can't grow unbounded.
_EARNINGS_CACHE_TTL = 6 * 3600
_EARNINGS_CACHE_MAX = 500
_earnings_cache = {}  # (ticker, quarters) -> (fetched_at, result list or error message)
_earnings_cache_lock = threading.Lock()


def _drop_yfinance_response_cache():
    """get_earnings_dates scrapes Yahoo's earnings-calendar HTML page
    (~1MB) through yfinance's process-wide response cache (an lru_cache of
    up to 64 whole HTTP responses, never expired) -- so every new ticker
    viewed left another page in memory for good, a staircase on the
    server's memory graph, and a cached page also never picked up a newly
    reported quarter. Only the parsed result is kept (_earnings_cache)."""
    clear = getattr(getattr(YfData, "cache_get", None), "cache_clear", None)
    if clear:
        clear()


def fetch_earnings_history(ticker, quarters=8):
    """Return a list of {"date", "estimate", "actual"} dicts, oldest first,
    for `ticker`'s last `quarters` reported quarters plus the next upcoming
    report (actual None) when Yahoo has one scheduled. "date" is the
    report's calendar date; EPS figures are Yahoo's adjusted (non-GAAP)
    numbers, the same basis analysts' consensus estimates use. Raises
    PriceDataError if Yahoo has no earnings history (funds, recent IPOs)."""
    key = (ticker.upper(), quarters)
    cached = _earnings_cache.get(key)
    if cached and time.time() - cached[0] < _EARNINGS_CACHE_TTL:
        if isinstance(cached[1], str):
            raise PriceDataError(cached[1])
        return cached[1]
    try:
        result = _fetch_earnings_history_uncached(ticker, quarters)
    except PriceDataError as e:
        # Remember "no history" (funds, recent IPOs) so those don't refetch
        # the page on every view -- but not a failed fetch, which may just
        # be a transient Yahoo/network error worth retrying next time.
        if str(e).startswith("No earnings history"):
            _store_earnings(key, str(e))
        raise
    _store_earnings(key, result)
    return result


def _store_earnings(key, value):
    with _earnings_cache_lock:
        _earnings_cache[key] = (time.time(), value)
        if len(_earnings_cache) > _EARNINGS_CACHE_MAX:
            oldest = min(_earnings_cache, key=lambda k: _earnings_cache[k][0])
            del _earnings_cache[oldest]


def _fetch_earnings_history_uncached(ticker, quarters):
    try:
        # limit counts upcoming rows too, so ask for a few spare.
        df = yf.Ticker(ticker).get_earnings_dates(limit=quarters + 4)
    except Exception as e:
        raise PriceDataError(f"Could not fetch earnings history for {ticker}: {e}") from e
    finally:
        _drop_yfinance_response_cache()
    if df is None or df.empty or "EPS Estimate" not in df.columns:
        raise PriceDataError(f"No earnings history available for {ticker}.")

    def num(v):
        return None if v is None or v != v else float(v)  # v != v: NaN

    events = [
        {"date": ts.date(), "estimate": num(row.get("EPS Estimate")), "actual": num(row.get("Reported EPS"))}
        for ts, row in df.sort_index().iterrows()
    ]
    today = date.today()
    reported = [e for e in events if e["actual"] is not None]
    upcoming = [e for e in events if e["actual"] is None and e["date"] >= today and e["estimate"] is not None]
    result = reported[-quarters:] + upcoming[:1]
    if not reported:
        raise PriceDataError(f"No earnings history available for {ticker}.")
    return result


def fetch_fund_name(ticker):
    """Best-effort real name for an ETF/mutual fund ticker. SEC's own fund
    ticker map (see load_ticker_map in company_growth_calc.py) only carries
    cik/series/class/symbol, no name at all, so the search/suggestion UI
    falls back to this for a real label instead of just repeating the
    ticker. Returns None (never raises) if yfinance has nothing for it --
    callers fall back to a generic label."""
    try:
        info = yf.Ticker(ticker).info
    except Exception:
        return None
    return info.get("longName") or info.get("shortName") or None


def fetch_top_holdings(ticker, limit=10):
    """Return a DataFrame of `ticker`'s top holdings (columns: symbol, name,
    holding_pct) for an ETF/mutual fund, via yfinance's fund data. Raises
    HoldingsDataError if `ticker` isn't a fund or Yahoo has no breakdown for
    it."""
    try:
        ticker_obj = yf.Ticker(ticker)
        # yfinance has exposed this as either a property or a get_*() method
        # across versions -- try both rather than pinning to one.
        funds_data = getattr(ticker_obj, "funds_data", None)
        if funds_data is None and hasattr(ticker_obj, "get_funds_data"):
            funds_data = ticker_obj.get_funds_data()
        holdings = getattr(funds_data, "top_holdings", None) if funds_data else None
    except Exception as e:
        raise HoldingsDataError(f"Could not fetch holdings for {ticker}: {e}") from e

    if holdings is None or holdings.empty:
        raise HoldingsDataError(f"No holdings data available for {ticker}.")

    df = holdings.reset_index()
    # yfinance names these "Symbol" (from the index)/"Name"/"Holding Percent"
    # as of this writing, but rename positionally too as a defensive fallback
    # in case a future version changes the exact labels.
    rename = {}
    if "Symbol" in df.columns:
        rename["Symbol"] = "symbol"
    elif len(df.columns) >= 1:
        rename[df.columns[0]] = "symbol"
    if "Name" in df.columns:
        rename["Name"] = "name"
    elif len(df.columns) >= 2:
        rename[df.columns[1]] = "name"
    if "Holding Percent" in df.columns:
        rename["Holding Percent"] = "holding_pct"
    elif len(df.columns) >= 3:
        rename[df.columns[2]] = "holding_pct"
    df = df.rename(columns=rename)

    if not {"symbol", "name", "holding_pct"}.issubset(df.columns):
        raise HoldingsDataError(f"Unexpected holdings data format for {ticker}.")

    df["holding_pct"] = df["holding_pct"].astype(float) * 100
    return df[["symbol", "name", "holding_pct"]].head(limit)


# fetch_previous_close results per (ticker, session date) -- the 1D price
# chart re-renders every 15s (price-chart-refresh), but the prior session's
# close doesn't change during the day.
_PREV_CLOSE_CACHE_TTL = 3600
_prev_close_cache = {}


def fetch_previous_close(ticker, session_date):
    """Official close of the last trading session before `session_date` (a
    datetime.date) -- the baseline for a "day's change", matching how Yahoo's
    movers screens and every quote page measure it. The 1D chart's own first
    5-minute bar is the wrong baseline: on a gap-up/down day it misses the
    whole overnight move. Returns None if Yahoo has no such session."""
    key = (ticker.upper(), session_date)
    cached = _prev_close_cache.get(key)
    if cached and time.time() - cached[0] < _PREV_CLOSE_CACHE_TTL:
        return cached[1]
    try:
        df = yf.Ticker(ticker).history(period="10d", interval="1d", auto_adjust=True)
    except Exception:
        return None
    prev = None
    if df is not None and "Close" in df:
        earlier = df[[d.date() < session_date for d in df.index]]["Close"].dropna()
        if len(earlier):
            prev = float(earlier.iloc[-1])
    _prev_close_cache[key] = (time.time(), prev)
    return prev


# fetch_day_change_pcts results per ticker -- the sidebar watchlist asks
# again on every re-render and on its own 5-minute refresh, and a few
# minutes' staleness is fine for a glanceable "day's return".
_DAY_CHANGE_CACHE_TTL = 120
_quote_cache = {}  # TICKER -> (fetched_at, quote dict or None)


def _fetch_quote_uncached(ticker):
    # Last two daily closes: during market hours Yahoo's last daily bar is
    # today's so-far price, so this is today's move vs. yesterday's close;
    # outside market hours it's the most recent session's move.
    df = yf.Ticker(ticker).history(period="5d", interval="1d", auto_adjust=True)
    closes = df["Close"].dropna() if df is not None and "Close" in df else []
    if len(closes) < 1 or not closes.iloc[-1]:
        return None
    price = float(closes.iloc[-1])
    prev = float(closes.iloc[-2]) if len(closes) >= 2 and closes.iloc[-2] else None
    return {"price": price, "prev_close": prev,
            "day_pct": (price / prev - 1) * 100 if prev else None}


def fetch_quotes(tickers, max_workers=6):
    """{ticker: {"price", "prev_close", "day_pct"} or None if Yahoo has no
    data} for each of `tickers`, fetched in parallel and cached for
    _DAY_CHANGE_CACHE_TTL. price is the latest daily close (today's so-far
    price during market hours); prev_close/day_pct are None when Yahoo has
    only one recent bar. Never raises -- a ticker that fails maps to None."""
    now = time.time()
    result, missing = {}, []
    for t in dict.fromkeys(t.upper() for t in tickers):
        cached = _quote_cache.get(t)
        if cached and now - cached[0] < _DAY_CHANGE_CACHE_TTL:
            result[t] = cached[1]
        else:
            missing.append(t)

    def fetch(t):
        try:
            return t, _fetch_quote_uncached(t)
        except Exception:
            return t, None

    if missing:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(missing))) as pool:
            for t, quote in pool.map(fetch, missing):
                result[t] = quote
                _quote_cache[t] = (now, quote)
    return result


def fetch_day_change_pcts(tickers, max_workers=6):
    """{ticker: today's % change (or the last session's), or None if Yahoo
    has no data} for each of `tickers`, fetched in parallel. Never raises --
    a ticker that fails just maps to None."""
    return {t: (q or {}).get("day_pct") for t, q in fetch_quotes(tickers, max_workers).items()}


# Yahoo's predefined "day_gainers"/"day_losers" screens -- already filtered
# to US-listed stocks with real size/liquidity (roughly $2B+ market cap,
# $5+ price), so a penny stock's 300% pop doesn't crowd out everything
# else. Cached briefly since every visit to the Companies tab would
# otherwise re-hit Yahoo for what's effectively the same list.
_MOVERS_SCREENS = {"gainers": "day_gainers", "losers": "day_losers"}
_MOVERS_CACHE_TTL = 300
_movers_cache = {}


def fetch_day_movers(kind, count=100):
    """Return today's top `count` gainers or losers (`kind` is "gainers"
    or "losers") as a list of dicts (symbol, name, price, change,
    change_pct, market_cap, volume), biggest move first. Raises
    PriceDataError if Yahoo's screener can't be reached."""
    screen = _MOVERS_SCREENS[kind]
    cached = _movers_cache.get(kind)
    if cached and time.time() - cached[0] < _MOVERS_CACHE_TTL:
        return cached[1]
    try:
        quotes = (yf.screen(screen, count=count) or {}).get("quotes") or []
    except Exception as e:
        raise PriceDataError(f"Could not fetch day {kind}: {e}") from e
    movers = [
        {
            "symbol": q["symbol"],
            "name": q.get("shortName") or q.get("longName") or q["symbol"],
            "price": q.get("regularMarketPrice"),
            "change": q.get("regularMarketChange"),
            "change_pct": q.get("regularMarketChangePercent"),
            "market_cap": q.get("marketCap"),
            "volume": q.get("regularMarketVolume"),
        }
        for q in quotes
        if q.get("symbol") and q.get("regularMarketChangePercent") is not None
    ]
    movers.sort(key=lambda m: m["change_pct"], reverse=(kind == "gainers"))
    _movers_cache[kind] = (time.time(), movers)
    return movers


# Written by build_sp500_snapshot.py: one {symbol, sector, industry} per
# company in the index.
SP500_SNAPSHOT_PATH = Path(__file__).parent / "data" / "sp500_constituents.json"
_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
_QUOTE_BATCH_SIZE = 200
_SP500_QUOTE_FIELDS = "marketCap,regularMarketChangePercent,regularMarketPrice,floatShares,shortName,sharesOutstanding"
_SP500_CACHE_TTL = 600
_sp500_cache = None
# Yahoo's quote endpoint needs a crumb token, and Yahoo sometimes refuses to
# hand one out -- notably to shared cloud IPs like the production server's,
# while the predefined screens (fetch_day_movers) keep working without one.
# After a failure it's skipped for this long and quotes come from the
# token-free spark endpoint instead (_fetch_spark_quotes).
_QUOTE_ENDPOINT_BACKOFF = 3600
_quote_endpoint_retry_at = 0.0
_SPARK_URL = "https://query1.finance.yahoo.com/v7/finance/spark"
_SPARK_BATCH_SIZE = 20  # Yahoo's limit per spark request
_SPARK_WORKERS = 4
# Not in the index, but quoted in the same requests for the Companies tab's
# ticker bar (oil, natural gas, gold, silver and copper ETFs), which costs no
# extra calls while the total stays within the same batches.
SP500_EXTRA_SYMBOLS = ("USO", "UNG", "GLD", "SLV", "CPER")
_MARKET_TZ = ZoneInfo("America/New_York")


def _sp500_index_weight(quote):
    """A stock's float-adjusted market cap as of the previous close, the same
    basis the index weights by: a cap that already includes today's move would
    overweight the day's winners. Uses the full market cap if Yahoo has no float."""
    cap = quote["marketCap"]
    if quote.get("floatShares") and quote.get("regularMarketPrice"):
        cap = min(cap, quote["floatShares"] * quote["regularMarketPrice"])
    return cap / (1 + quote["regularMarketChangePercent"] / 100)


def _session_over_before(fetched_at, now):
    """Whether no US session has run since `fetched_at` (a timestamp), so
    quotes fetched then are still the latest. `now` is an aware datetime in
    _MARKET_TZ. Holidays and early closes count as normal sessions, which only
    costs a few needless refreshes. The session runs to 16:15 here, not 16:00,
    so the last fetch of the day picks up the closing auction's final prices."""
    market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
    close = now.replace(hour=16, minute=15, second=0, microsecond=0)
    if now.weekday() < 5 and market_open <= now < close:
        return False
    while close.weekday() >= 5 or close > now:
        close -= timedelta(days=1)
    return fetched_at >= close.timestamp()


def us_market_session_active(grace_minutes=0):
    """Whether a regular US session is running now -- to 16:15, as
    _session_over_before has it -- or ended within the last `grace_minutes`.
    Holidays count as normal weekdays."""
    now = datetime.now(_MARKET_TZ)
    start = now.replace(hour=9, minute=30, second=0, microsecond=0)
    end = now.replace(hour=16, minute=15, second=0, microsecond=0) + timedelta(minutes=grace_minutes)
    return now.weekday() < 5 and start <= now < end


def fetch_sp500_quotes():
    """Return (companies, quotes): the constituents snapshot's
    {symbol, sector, industry} rows, and Yahoo's quote dict per symbol for
    those plus SP500_EXTRA_SYMBOLS. Cached, and not refetched once a session
    has closed (_session_over_before). Raises PriceDataError if the snapshot or
    Yahoo's quotes can't be read."""
    global _sp500_cache, _quote_endpoint_retry_at
    if _sp500_cache and (time.time() - _sp500_cache[0] < _SP500_CACHE_TTL
                         or _session_over_before(_sp500_cache[0], datetime.now(_MARKET_TZ))):
        return _sp500_cache[1]
    try:
        companies = json.loads(SP500_SNAPSHOT_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PriceDataError(f"Could not read the S&P 500 snapshot: {e}") from e
    symbols = [c["symbol"] for c in companies] + list(SP500_EXTRA_SYMBOLS)
    quotes = None
    if time.time() >= _quote_endpoint_retry_at:
        try:
            quotes = _fetch_quote_endpoint(symbols)
        except Exception as e:
            _quote_endpoint_retry_at = time.time() + _QUOTE_ENDPOINT_BACKOFF
            _log.warning("Yahoo quote endpoint failed (%s); using spark quotes for the next %d min",
                         e, _QUOTE_ENDPOINT_BACKOFF // 60)
    if not quotes:
        try:
            quotes = _fetch_spark_quotes(symbols, companies)
        except Exception as e:
            _log.warning("Yahoo spark quotes failed too: %s", e)
            raise PriceDataError(f"Could not fetch S&P 500 quotes: {e}") from e
    if not quotes:
        raise PriceDataError("Yahoo returned no S&P 500 quotes")
    _sp500_cache = (time.time(), (companies, quotes))
    return companies, quotes


def _fetch_quote_endpoint(symbols):
    """Yahoo's quote dict per symbol from its quote endpoint -- the one call
    that returns these fields for hundreds of symbols at once. yfinance has
    no public wrapper for it, so it goes through the same authenticated
    YfData session yfinance uses. Raises on any failure, including Yahoo
    refusing the request for lack of a crumb token."""
    quotes = {}
    for i in range(0, len(symbols), _QUOTE_BATCH_SIZE):
        response = YfData().get(_QUOTE_URL, params={"symbols": ",".join(symbols[i:i + _QUOTE_BATCH_SIZE]),
                                                    "fields": _SP500_QUOTE_FIELDS})
        body = response.json()
        result = (body.get("quoteResponse") or {}).get("result")
        if result is None:
            error = (body.get("finance") or {}).get("error") or body
            raise PriceDataError(f"HTTP {response.status_code}: {str(error)[:200]}")
        for q in result:
            quotes[q["symbol"]] = q
    return quotes


def _fetch_spark_batch(batch):
    response = curl_requests.get(_SPARK_URL, params={"symbols": ",".join(batch), "range": "1d", "interval": "1d"},
                                 impersonate="chrome", timeout=20)
    body = response.json()
    result = (body.get("spark") or {}).get("result")
    if result is None:
        raise PriceDataError(f"HTTP {response.status_code}: {str(body.get('spark') or body)[:200]}")
    return [r["response"][0]["meta"] for r in result if r.get("response")]


def _fetch_spark_quotes(symbols, companies):
    """The same quote dicts as _fetch_quote_endpoint, from Yahoo's spark
    endpoint, which needs no crumb token but only gives price, % change and
    name (20 symbols a request, so ~26 requests, run a few at a time).
    marketCap is the snapshot's (build_sp500_snapshot.py) scaled to today's
    price, and the share counts are the snapshot's as they are."""
    batches = [symbols[i:i + _SPARK_BATCH_SIZE] for i in range(0, len(symbols), _SPARK_BATCH_SIZE)]
    with ThreadPoolExecutor(max_workers=_SPARK_WORKERS) as pool:
        metas = [m for batch in pool.map(_fetch_spark_batch, batches) for m in batch]
    snapshot = {c["symbol"]: c for c in companies}
    quotes = {}
    for m in metas:
        price = m.get("regularMarketPrice")
        pct = m.get("regularMarketChangePercent")
        if pct is None and price is not None and m.get("chartPreviousClose"):
            pct = (price / m["chartPreviousClose"] - 1) * 100
        if price is None or pct is None:
            continue
        q = {"symbol": m["symbol"], "regularMarketPrice": price, "regularMarketChangePercent": pct,
             "shortName": m.get("shortName") or m.get("longName")}
        c = snapshot.get(m["symbol"]) or {}
        if c.get("market_cap") and c.get("price"):
            q["marketCap"] = c["market_cap"] * price / c["price"]
        if c.get("shares_outstanding"):
            q["sharesOutstanding"] = c["shares_outstanding"]
        if c.get("float_shares"):
            q["floatShares"] = c["float_shares"]
        quotes[m["symbol"]] = q
    return quotes


def fetch_sp500_stocks(industry=None):
    """S&P 500 stocks -- every one, or just `industry`'s -- largest market
    cap first: one {symbol, name, sector, industry, market_cap,
    shares_outstanding, change_pct} per stock Yahoo quoted. From the same
    cached quotes as the heatmap (fetch_sp500_quotes), so no extra requests.
    Raises PriceDataError if the quotes can't be read."""
    companies, quotes = fetch_sp500_quotes()
    stocks = []
    for c in companies:
        if industry is not None and c["industry"] != industry:
            continue
        q = quotes.get(c["symbol"]) or {}
        if not q.get("marketCap"):
            continue
        stocks.append({
            "symbol": c["symbol"],
            "name": q.get("shortName") or q.get("longName") or c["symbol"],
            "sector": c["sector"],
            "industry": c["industry"],
            "market_cap": q["marketCap"],
            "shares_outstanding": q.get("sharesOutstanding"),
            "change_pct": q.get("regularMarketChangePercent"),
        })
    stocks.sort(key=lambda s: s["market_cap"], reverse=True)
    return stocks


def fetch_sp500_industry_returns():
    """Return one dict per Yahoo industry in the S&P 500 (sector, industry,
    avg_change_pct, weight_pct, count), largest first. avg_change_pct is the
    average of today's % change (or the last session's) across its stocks,
    weighted by _sp500_index_weight; weight_pct is its share of the index's
    total weight. Raises PriceDataError if the quotes can't be read."""
    companies, quotes = fetch_sp500_quotes()
    groups = {}
    for c in companies:
        q = quotes.get(c["symbol"]) or {}
        if q.get("marketCap") and q.get("regularMarketChangePercent") is not None:
            groups.setdefault((c["sector"], c["industry"]), []).append(
                (_sp500_index_weight(q), q["regularMarketChangePercent"]))
    if not groups:
        raise PriceDataError("Yahoo returned no usable S&P 500 quotes")

    total_cap = sum(cap for stocks in groups.values() for cap, _ in stocks)
    industries = [
        {
            "sector": sector,
            "industry": industry,
            "avg_change_pct": sum(cap * pct for cap, pct in stocks) / sum(cap for cap, _ in stocks),
            "weight_pct": sum(cap for cap, _ in stocks) / total_cap * 100,
            "count": len(stocks),
        }
        for (sector, industry), stocks in groups.items()
    ]
    industries.sort(key=lambda row: row["weight_pct"], reverse=True)
    return industries
