#!/usr/bin/env python3
"""Add today's entry to data/options_ratio_history.json: call and put open
interest, over the next 30 days of expirations, for every S&P 500 stock.
stock_price.load_options_movers compares the two latest entries for the
Companies tab's Call/Put Ratio view of Top Gainers/Losers. Run each weekday
before the US open by its own scheduled GitHub Action.

Yahoo keeps no open-interest history and has no screener for it, so each
stock costs one request for its expiration list plus one per expiration
(about 3,000-4,000 in all). The requests are throttled -- a few workers, a
short pause before each one -- and the misses get a second, one-at-a-time
pass, since most of them are Yahoo pushing back on the burst.

Open interest only changes once a session settles. If nearly every stock's
numbers match the latest entry's (the market was closed yesterday, or Yahoo
hasn't posted the new numbers yet), no entry is added, so the comparison
stays between two real sessions.

Outside the session, Yahoo's numbers are often half-refreshed: a stock's
calls or puts can read a fraction of the real figure. A run after Friday's
close recorded SYF's puts as 723 instead of ~8,300, and a 7 am run recorded
IVZ's as 150 instead of ~3,600, while the same stocks read correctly
mid-session. So entries are only recorded on weekdays between the 9:30 ET
open and 3:30 PM ET, well before the close; the open interest then is the
prior session's, posted overnight. The trigger fires at 9:30, 10:00, 10:30
and 11:00; the first run that records an entry wins, and the rest see
today's entry and stop.

As a second guard, a run is rejected when too many stocks' calls or puts
collapse against the latest entry -- real positioning doesn't drop 70%+
for dozens of stocks overnight. The one real exception is the monthly
expiration (third Friday) leaving the 30-day window, so the check is
skipped when one fell since the latest entry.

--force skips every check, replacing today's entry, for a deliberate
manual rerun.
"""
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from stock_price import OPTIONS_HISTORY_PATH, SP500_SNAPSHOT_PATH, fetch_open_interest

_YAHOO_WORKERS = 3
_REQUEST_PAUSE = 0.25
_DAYS_KEPT = 5
# Well under the index's ~500: a run that only reached a fraction of it is
# more likely Yahoo blocking it than real data, and isn't saved.
_MIN_STOCKS = 400
# Share of stocks whose numbers must match the latest entry's for this run
# to count as "nothing new" -- not 100%, since Yahoo can revise a few.
_UNCHANGED_SHARE = 0.9
# The recording window, ET, on weekdays.
_WINDOW = ((9, 30), (15, 30))
# A stock's calls or puts "collapsed" when a side with at least
# _COLLAPSE_MIN_OI contracts falls below _COLLAPSE_RATIO of its prior
# figure. Clean day-to-day runs show none; half-refreshed runs showed 31 and
# 149. More than _COLLAPSE_MAX_SHARE of the stocks rejects the run.
_COLLAPSE_MIN_OI = 2000
_COLLAPSE_RATIO = 0.3
_COLLAPSE_MAX_SHARE = 0.02


def _fetch(symbol):
    """[call_oi, put_oi], or None if Yahoo failed or there are no options."""
    try:
        call_oi, put_oi = fetch_open_interest(symbol, pause=_REQUEST_PAUSE)
    except Exception:
        return None
    if not call_oi and not put_oi:
        return None
    return [call_oi, put_oi]


def _load_days():
    try:
        return json.loads(OPTIONS_HISTORY_PATH.read_text(encoding="utf-8"))["days"]
    except FileNotFoundError:
        return []


def _in_window(now):
    """True on a weekday between _WINDOW's times (ET), when Yahoo's open
    interest reads cleanly."""
    return now.weekday() < 5 and _WINDOW[0] <= (now.hour, now.minute) < _WINDOW[1]


def _monthly_expiration_between(start, end):
    """True if a third Friday (the monthly options expiration) falls on or
    after `start` and before `end` (dates)."""
    d = start
    while d < end:
        if d.weekday() == 4 and 15 <= d.day <= 21:
            return True
        d += timedelta(days=1)
    return False


def _collapsed(oi, latest):
    """Symbols whose calls or puts fell below _COLLAPSE_RATIO of their
    figure in `latest`."""
    return sorted(
        s for s in oi if s in latest
        if any(latest[s][i] >= _COLLAPSE_MIN_OI and oi[s][i] < _COLLAPSE_RATIO * latest[s][i]
               for i in (0, 1))
    )


def main(force=False):
    now = datetime.now(ZoneInfo("America/New_York"))
    today = now.date().isoformat()
    if not force:
        if not _in_window(now):
            print(f"It's {now:%a %H:%M} ET -- outside the weekday 9:30-15:30 window, when "
                  "Yahoo's open interest can be half-refreshed. Not recording; "
                  "run with --force to override.")
            return
        if any(d["date"] == today for d in _load_days()):
            print(f"{today} is already recorded -- an earlier scheduled run got it.")
            return

    symbols = [c["symbol"] for c in json.loads(SP500_SNAPSHOT_PATH.read_text(encoding="utf-8"))]
    started = time.time()
    with ThreadPoolExecutor(max_workers=_YAHOO_WORKERS) as pool:
        fetched = dict(zip(symbols, pool.map(_fetch, symbols)))
    misses = [s for s, oi in fetched.items() if oi is None]
    for symbol in misses:
        time.sleep(1)
        fetched[symbol] = _fetch(symbol)
    oi = {s: v for s, v in fetched.items() if v is not None}
    print(f"Fetched open interest for {len(oi)} of {len(symbols)} stocks "
          f"in {time.time() - started:.0f}s ({len(misses)} needed a retry)")
    if len(oi) < _MIN_STOCKS:
        raise RuntimeError(f"Only got open interest for {len(oi)} of {len(symbols)} S&P 500 stocks")

    # A forced re-run on the same day replaces that day's entry rather than
    # comparing against it.
    days = [d for d in _load_days() if d["date"] != today]
    if days:
        latest = days[-1]["oi"]
        shared = [s for s in oi if s in latest]
        unchanged = sum(oi[s] == latest[s] for s in shared)
        if shared and unchanged / len(shared) >= _UNCHANGED_SHARE:
            print(f"{unchanged} of {len(shared)} stocks unchanged since {days[-1]['date']} -- "
                  "no new session to record, leaving the history as it was")
            return
        collapsed = _collapsed(oi, latest)
        if (not force and shared and len(collapsed) / len(shared) > _COLLAPSE_MAX_SHARE
                and not _monthly_expiration_between(date.fromisoformat(days[-1]["date"]), now.date())):
            print(f"{len(collapsed)} of {len(shared)} stocks' calls or puts collapsed since "
                  f"{days[-1]['date']} (e.g. {', '.join(collapsed[:8])}) -- Yahoo's numbers look "
                  "half-refreshed, not recording")
            return

    days.append({"date": today, "oi": oi})
    days = days[-_DAYS_KEPT:]
    OPTIONS_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    # One line per day keeps the daily commit's diff readable.
    lines = ",\n".join(json.dumps(d, separators=(",", ":")) for d in days)
    OPTIONS_HISTORY_PATH.write_text('{"days": [\n' + lines + "\n]}\n", encoding="utf-8")
    print(f"Wrote {today} to {OPTIONS_HISTORY_PATH} ({len(days)} days kept)")


if __name__ == "__main__":
    main(force="--force" in sys.argv[1:])
