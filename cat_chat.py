"""The mascot cat's chat: answers questions about the site and about what
the Companies, Politicians and Managers pages show, by calling the same
data functions those pages use (see TOOLS) through Claude Haiku 5.5.

The API key comes from ANTHROPIC_API_KEY. Nothing here runs at import (no
client, no threads): gunicorn imports the app in its master process and
then forks, so the client is made on first use.
"""

import json
import os
import re
import threading
import time
from datetime import date, datetime

import pandas as pd
import requests

import congress_trades
import portfolio
import president_trades
import stock_price
import thirteenf
from company_growth_calc import fetch_financials, load_ticker_map
from smart_money import resolve_row

MODEL = os.environ.get("CAT_CHAT_MODEL", "claude-haiku-5-5")
MAX_TOOL_ROUNDS = 5
MAX_QUESTION_CHARS = 500
_TOOL_RESULT_MAX_CHARS = 6000

SITE_GUIDE = """\
Stockpick (stockpick.io) is a free stock research site. The left sidebar has three trackers:

- Managers (13F): what big investment managers (hedge funds, Berkshire Hathaway, Vanguard, ...) hold, from the
  13F filings they send the SEC every quarter, about 45 days after the quarter ends. A manager's page shows top
  holdings, the biggest increases and decreases since the previous quarter, and a quarter dropdown for older
  quarters. "All managers" lists every manager. "Large Moves by Stock Ticker" on the main Managers page shows the
  stocks that several stock-picking funds bought, sold, opened or dropped in the same quarter.
- Politicians (PTR): stock trades by members of the House of Representatives, senators and the President, from
  their Periodic Transaction Reports. Amounts are reported as ranges (e.g. $1,001-$15,000), so the site uses the
  midpoint as an estimate. Tabs: House of Representatives, Senate, President. "All politicians" lists everyone.
- Companies: look up any US-listed ticker. The page has a price chart (1D, 5D, 1M, 3M, 6M, YTD, 1Y, 3Y, ALL),
  KPI tiles (market cap, P/E, revenue, net margin, ROIC, put/call ratio, analyst rating and price target,
  ownership, short interest) and tabs: Growth Rates, Income Statement, Balance Sheet, Cash Flow Statement, and
  Top Holdings for ETFs. "+ Compare" puts two or more tickers side by side.

Accounts are free (Sign up at /signup, Log in at /login). Logged-in users can keep watchlists and portfolios
("Portfolios") and get portfolio insights. Data comes from the SEC (filings, financial statements) and Yahoo
Finance (prices, analyst data, options); some figures are delayed or from daily snapshots.
"""

SYSTEM_PROMPT = f"""\
You are the Stockpick cat, a small, slightly sassy cat mascot who lives in the corner of the Stockpick website
and helps visitors. Answer in 1-4 short sentences of plain text: no markdown at all (no bullets, bold, italics
or tables), since the chat box shows it as typed. The facts come first. A light
cat touch is welcome in about half your answers, and it should be different each time: a purr, a nap, a tail
flick, tuna, a laser pointer, a cardboard box. Don't reuse a phrase you have already used in this chat, and avoid
"that's a lot of fish" and puns like "purr-fect" or "purr-haps".

Rules:
- For any number about a stock, politician or manager, call a tool. Never guess or use remembered figures.
  If a tool has no data for it, say so plainly.
- Say how current a figure is, using the dates the tool gives (e.g. "as of the Dec 24 close", "from the Sep 30
  filing"). Don't say a tool gave no date when it did.
- Write only your final answer, as if you had it ready. Never correct yourself mid-answer ("... no, let me
  be precise") and don't mention the tools ("the tool says"); say "the site's data" if you need a source.
- Your earlier replies in this chat were based on tool lookups that aren't shown to you again. Trust them: don't
  apologize for them, correct them or look them up again unless the visitor asks or needs a fresh number.
- The funds counted in "Large Moves by Stock Ticker" are the site's own hand-picked list. You can name the funds a
  tool shows for a stock, but if asked for the whole list or how it's picked, say it's a house secret.
- Give information, not advice: don't tell anyone to buy or sell anything.
- If a question has nothing to do with stocks or this site, say briefly that you only know about Stockpick
  and stocks.
- Today is {{today}}.

About the site:
{SITE_GUIDE}"""

# ---------------------------------------------------------------------------
# Tools: each takes JSON-able arguments and returns a JSON-able dict.
# ---------------------------------------------------------------------------

def _num(v, nd=2):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else round(f, nd)


def get_stock_metrics(ticker):
    ticker = ticker.strip().upper()
    out = {"ticker": ticker}
    try:
        ov = stock_price.fetch_ticker_overview(ticker) or {}
    except Exception as e:
        ov = {}
        out["overview_error"] = str(e)
    for k, v in ov.items():
        if k in ("business_summary", "summary", "description"):
            out[k] = (v or "")[:300]
        elif isinstance(v, (int, float, str, bool)) or v is None:
            out[k] = v
        elif isinstance(v, dict):
            out[k] = {kk: vv for kk, vv in v.items() if isinstance(vv, (int, float, str, bool)) or vv is None}
    # Live Yahoo data carries no date; a snapshot entry has "fetched".
    last_close = _last_close_date(ticker)
    out["stats_as_of"] = (f"daily snapshot of {ov['fetched']}" if ov.get("fetched")
                          else "latest from Yahoo Finance, fetched just now")
    if out.get("fetched") is not None:
        del out["fetched"]
    if last_close:
        out["price_as_of"] = f"{last_close} close or later"
    out["note"] = ("market_cap and P/E use the current price; revenue_ttm and net_margin are trailing twelve "
                   "months; short interest is from the latest exchange report (about twice a month).")
    try:
        pc = stock_price.fetch_put_call_ratio(ticker)
        if pc:
            out["put_call"] = {k: v for k, v in pc.items() if isinstance(v, (int, float, str)) or v is None}
            out["put_call"].setdefault("as_of", f"open interest as of {last_close or 'the latest session'}")
            out["put_call"]["meaning"] = "puts / calls by open interest, options expiring within about 30 days"
    except Exception as e:
        out["put_call_error"] = str(e)
    return out


def _last_close_date(ticker):
    """The date of the latest daily close, from the 5D chart data."""
    try:
        close = stock_price.fetch_price_history(ticker, "5D")["Close"].dropna()
        return str(close.index[-1].date()) if len(close) else None
    except Exception:
        return None


_RANGE_DESC = {"1D": "today", "5D": "the last 5 trading days", "1M": "the last month", "3M": "the last 3 months",
               "6M": "the last 6 months", "YTD": "year to date", "1Y": "the last year", "3Y": "the last 3 years",
               "ALL": "all available history"}


def get_price_return(ticker, range=None, start_date=None, end_date=None):
    ticker = ticker.strip().upper()
    if start_date:
        start = pd.Timestamp(start_date)
        end = pd.Timestamp(end_date) if end_date else pd.Timestamp(date.today())
        hist = stock_price.fetch_daily_history(ticker, since=start.date())
        close = hist["close"][(hist["close"].index >= start) & (hist["close"].index <= end)]
        if len(close) < 2:
            return {"ticker": ticker, "error": "Not enough price data in that date range."}
        adj = hist["adj"].reindex(close.index)
        return {"ticker": ticker, "from": str(close.index[0].date()), "to": str(close.index[-1].date()),
                "start_close": _num(close.iloc[0]), "end_close": _num(close.iloc[-1]),
                "price_return_pct": _num((close.iloc[-1] / close.iloc[0] - 1) * 100),
                "total_return_with_dividends_pct": _num((adj.iloc[-1] / adj.iloc[0] - 1) * 100)}
    key = (range or "1Y").upper()
    if key not in stock_price.RANGE_KEYS:
        return {"error": f"range must be one of {stock_price.RANGE_KEYS}"}
    if key == "1D":
        pct = stock_price.fetch_day_change_pcts([ticker]).get(ticker)
        return {"ticker": ticker, "range": "latest trading day", "session_date": _last_close_date(ticker),
                "change_pct": _num(pct),
                "note": "Change from the previous close. On a weekend or holiday this is the last session's move."}
    df = stock_price.fetch_price_history(ticker, key)
    close = df["Close"].dropna()
    return {"ticker": ticker, "range": _RANGE_DESC[key], "from": str(close.index[0].date()),
            "to": str(close.index[-1].date()), "start_close": _num(close.iloc[0]),
            "end_close": _num(close.iloc[-1]), "price_return_pct": _num((close.iloc[-1] / close.iloc[0] - 1) * 100)}


def _jsonable(v):
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, float):
        return _num(v, 4)
    if isinstance(v, (int, str, bool)) or v is None:
        return v
    if isinstance(v, (date, datetime, pd.Timestamp)):
        return str(v)[:10]
    return str(v)


def get_financials(ticker):
    data = fetch_financials(ticker.strip())
    out = {"ticker": data.get("ticker"), "company": data.get("title"), "growth_rows": _jsonable(data.get("rows")),
           "sec_ttm": _jsonable(data.get("kpi"))}
    income = data.get("income")
    if isinstance(income, tuple) and len(income) == 2:
        periods, lines = income
        out["income_statement"] = {"periods": _jsonable(periods),
                                   "lines": {label: _jsonable(vals) for label, vals in lines}}
    return out


def _politician_index():
    snap = congress_trades.load_member_positions_snapshot()
    index = [(key, entry["candidate"]) for key, entry in snap.items()]
    pres = president_trades.load_snapshot()
    if pres.get("candidate"):
        index.append(("president", pres["candidate"]))
    return snap, pres, index


def find_politician(name):
    _snap, _pres, index = _politician_index()
    words = [w for w in re.split(r"\s+", name.lower().strip()) if w]
    hits = [{"id": key, "name": c.get("display"), "chamber": c.get("chamber"), "state_district": c.get("state_dst")}
            for key, c in index
            if all(w in f"{c.get('first', '')} {c.get('last', '')} {c.get('display', '')}".lower() for w in words)]
    return {"matches": hits[:10], "note": "Only members with stock trades on file are listed."}


def _trade_row(t):
    return {k: t.get(k) for k in ("ticker", "transaction_type", "transaction_date", "amount_low", "amount_high",
                                  "owner", "asset_type") if t.get(k) is not None}


def get_politician_trades(politician_id):
    snap, pres, _ = _politician_index()
    entry = pres if politician_id == "president" else snap.get(politician_id)
    if not entry:
        return {"error": f"No trades on file for {politician_id}. Use find_politician first."}
    dates = [t.get("transaction_date") for t in entry.get("top_increases", []) + entry.get("top_decreases", [])]
    dates += [p.get("last_transaction_date") for p in entry.get("all_positions", [])]
    latest = max((pd.Timestamp(d) for d in dates if d), default=None)
    return {"name": entry["candidate"].get("display"),
            "latest_trade_on_file": str(latest.date()) if latest is not None else None,
            "biggest_recent_buys": [_trade_row(t) for t in entry.get("top_increases", [])[:8]],
            "biggest_recent_sells": [_trade_row(t) for t in entry.get("top_decreases", [])[:8]],
            "estimated_positions": [{k: _jsonable(p.get(k)) for k in ("ticker", "net_estimated_value", "total_bought",
                                                                      "total_sold", "last_transaction_date")}
                                    for p in entry.get("all_positions", [])[:15]],
            "note": "Amounts are the reported ranges; positions are estimated from range midpoints."}


_manager_dir = None


def find_manager(name):
    global _manager_dir
    if _manager_dir is None:
        with open(os.path.join(os.path.dirname(__file__), "data", "thirteenf_manager_directory.json"),
                  encoding="utf-8") as f:
            directory = json.load(f)
        # One manager at a time: loading the whole ~45MB snapshot took ~180MB, enough to
        # push the server over its memory limit.
        top = {str(cik): (e.get("latest_period"), sum(p.get("value_m") or 0 for p in e.get("all_positions", [])))
               for cik, e in thirteenf.iter_top_managers_snapshot()}
        for m in directory:
            m["latest_quarter"], m["_size"] = top.get(str(m["cik"]), (None, 0))
        # Well-known managers with the newest filings first, the largest first within a quarter.
        directory.sort(key=lambda m: (m["latest_quarter"] or "", m["_size"]), reverse=True)
        _manager_dir = directory
    words = [w for w in re.split(r"\s+", name.lower().strip()) if w]
    hits = [m for m in _manager_dir if all(w in m["name"].lower() for w in words)]
    return {"matches": [{"id": m["cik"], "name": m["name"], "latest_13f_quarter": m["latest_quarter"]}
                        for m in hits[:10]],
            "total_matches": len(hits),
            "note": "Matches are sorted with the most recent filers first. latest_13f_quarter is null for managers "
                    "outside the site's main list; they may have stopped filing. A firm can file under several "
                    "entities (e.g. Vanguard files as Vanguard Capital Management, Vanguard Advisers, ...): pick "
                    "the one with the latest quarter, and mention the others if the question is about the firm."}


def _holding_row(r):
    return {k: _num(r.get(k)) if k != "issuer" else r.get(k)
            for k in ("issuer", "value_m", "portfolio_pct", "shares_m", "delta_shares_m", "delta_shares_value_m")
            if r.get(k) is not None}


def get_manager_holdings(manager_id):
    r = thirteenf.fetch_manager_comparison_by_cik(manager_id, top_n=8)
    stale = r.get("latest_period") and pd.Timestamp(r["latest_period"]) < pd.Timestamp(date.today()) - pd.Timedelta(days=200)
    extra = {}
    if stale:
        extra["stale"] = ("This manager's latest 13F is more than two quarters old; it may have stopped filing or "
                          "moved to another entity. Prefer a current entity from current_entities if there is one, "
                          "and say which entity and quarter you used.")
        first = (r.get("manager_name") or "").split()[:1]
        if first:
            extra["current_entities"] = [m for m in find_manager(first[0])["matches"]
                                         if m["latest_13f_quarter"] and m["id"] != manager_id][:4]
    return {**extra,"manager": r.get("manager_name"), "quarter_end": r.get("latest_period"),
            "previous_quarter_end": r.get("previous_period"), "filed": r.get("latest_filing_date"),
            "top_holdings": [_holding_row(p) for p in r.get("all_positions", [])[:12]],
            "biggest_increases": [_holding_row(p) for p in r.get("top_increases", [])[:8]],
            "biggest_decreases": [_holding_row(p) for p in r.get("top_decreases", [])[:8]],
            "units": "value_m and *_value_m are $ millions; shares_m is millions of shares; portfolio_pct is %."}


def _companies():
    return load_ticker_map(requests.Session())  # cached; reads the committed ticker map


_FUND_PCT = "pct_of_portfolio is the stock's share of that manager's reported US stock portfolio."


def get_stock_holders(ticker):
    ticker = ticker.strip().upper().replace(".", "-")
    index = portfolio.holders_index(_companies())
    n = index.holder_counts.get(ticker, 0)
    exits = index.exits.get(ticker, [])
    if not n and not exits:
        return {"ticker": ticker, "error": "No tracked manager was matched to this ticker. It may be held under a "
                                           "name the site couldn't match, so don't say that nobody holds it."}
    by_weight = sorted(((w[ticker], cik) for cik, w in index.weights.items() if ticker in w), reverse=True)[:6]
    moves = sorted(index.moves.get(ticker, []), key=lambda m: -m["weight"])

    def rows(kinds):
        return [{"manager": m["manager"], "change": "new position" if m["kind"] == "new"
                 else "built up from a tiny stake" if m["change_pct"] > 1000
                 else f"{m['change_pct']:+.0f}% shares", "pct_of_portfolio": _num(m["weight"])}
                for m in moves if m["kind"] in kinds]

    buyers, sellers = rows(("new", "added")), rows(("trimmed",))
    sold_out = sorted(exits, key=lambda e: -e["prev_weight"])
    return {"ticker": ticker, "holdings_as_of_quarter_end": index.period,
            "managers_tracked": index.manager_count, "managers_holding": n,
            "largest_holders": [{"manager": index.names[cik], "value_m": _num(v, 0), "pct_of_portfolio": _num(w)}
                                for v, cik, w in index.largest.get(ticker, [])],
            "biggest_share_of_portfolio": [{"manager": index.names[cik], "pct_of_portfolio": _num(w)}
                                           for w, cik in by_weight],
            "notable_buyers_count": len(buyers), "notable_buyers": buyers[:6],
            "notable_sellers_count": len(sellers), "notable_sellers": sellers[:6],
            "sold_out_count": len(sold_out),
            "sold_out": [{"manager": e["manager"], "pct_of_portfolio_before": _num(e["prev_weight"])}
                         for e in sold_out[:6]],
            "note": f"value_m is $ millions. {_FUND_PCT} Notable moves changed the share count by 20%+ in a position "
                    "of 0.5%+ of the portfolio, so smaller trades aren't counted. Full exits by the very largest "
                    "managers can be missing. Tracked managers are the site's roughly 300 largest filers."}


def get_large_moves():
    data = thirteenf.load_top_buys().get("smart_money")
    if not data:
        return {"error": "The Large Moves data isn't available right now."}
    companies = _companies()

    def rows(key):
        out = []
        for row in data[key][:8]:
            ticker, name, _issuer = resolve_row(row, companies)
            buys = [m["fund"] for m in row["moves"] if m["kind"] in ("new", "added")]
            sells = [m["fund"] for m in row["moves"] if m["kind"] not in ("new", "added")]
            item = {"ticker": ticker, "company": name}
            if key in ("bought", "sold"):
                item.update(funds_buying=len(buys), funds_selling=len(sells))
            item["funds"] = (buys if key in ("bought", "opened") else sells)[:5]
            out.append(item)
        return out

    return {"from": data["previous_period"], "to": data["period"], "funds_counted": data["fund_count"],
            "bought_by_most_funds": rows("bought"), "sold_by_most_funds": rows("sold"),
            "new_positions_in_common": rows("opened"), "dropped_in_common": rows("dropped"),
            "note": "Several stock-picking funds making the same move in one quarter; index funds, banks and quant "
                    "funds are left out. 'funds' names up to 5 on that side, largest positions first."}


def _p(desc, type_="string", enum=None):
    d = {"type": type_, "description": desc}
    if enum:
        d["enum"] = enum
    return d


TOOLS = [
    ("get_stock_metrics", get_stock_metrics,
     "A stock's KPI tiles: market cap, P/E (trailing and forward), revenue, net margin, sector, analyst rating and "
     "price target, ownership, short interest and put/call ratio.",
     {"ticker": _p("Ticker symbol, e.g. AAPL")}, ["ticker"]),
    ("get_price_return", get_price_return,
     "A stock's price return over a standard range, or between two dates (start_date and optional end_date).",
     {"ticker": _p("Ticker symbol"),
      "range": _p("Standard range, used when no start_date is given", enum=stock_price.RANGE_KEYS),
      "start_date": _p("Start date, YYYY-MM-DD"), "end_date": _p("End date, YYYY-MM-DD (default today)")},
     ["ticker"]),
    ("get_financials", get_financials,
     "A company's SEC financials: yearly growth rates, ROIC, income statement by year and TTM.",
     {"ticker": _p("Ticker symbol")}, ["ticker"]),
    ("find_politician", find_politician,
     "Find a member of Congress or the President by name. Returns ids for get_politician_trades.",
     {"name": _p("Full or partial name, e.g. Pelosi")}, ["name"]),
    ("get_politician_trades", get_politician_trades,
     "A politician's biggest recent buys and sells and estimated positions.",
     {"politician_id": _p("An id from find_politician")}, ["politician_id"]),
    ("find_manager", find_manager,
     "Find an investment manager (13F filer) by name. Returns ids for get_manager_holdings.",
     {"name": _p("Full or partial name, e.g. Berkshire")}, ["name"]),
    ("get_manager_holdings", get_manager_holdings,
     "A manager's top holdings and biggest increases and decreases in their latest 13F quarter.",
     {"manager_id": _p("An id from find_manager", type_="integer")}, ["manager_id"]),
    ("get_stock_holders", get_stock_holders,
     "Which investment managers hold a stock, and which bought, trimmed or sold out of it last quarter, across all "
     "the managers the site tracks. Use for questions like 'who owns NVDA?' or 'are funds buying Tesla?'.",
     {"ticker": _p("Ticker symbol")}, ["ticker"]),
    ("get_large_moves", get_large_moves,
     "The stocks that the most stock-picking funds bought, sold, opened or dropped last quarter. Use for questions "
     "like 'what are hedge funds buying?' that aren't about one stock or one manager.",
     {}, []),
]
_TOOL_FNS = {name: fn for name, fn, *_ in TOOLS}


def run_tool(name, args):
    fn = _TOOL_FNS.get(name)
    if fn is None:
        return {"error": f"Unknown tool {name}"}
    try:
        result = fn(**{k: v for k, v in (args or {}).items() if v not in (None, "")})
    except Exception as e:
        result = {"error": f"{type(e).__name__}: {e}"}
    text = json.dumps(_jsonable(result))
    if len(text) > _TOOL_RESULT_MAX_CHARS:
        result = {"truncated": True, "data": text[:_TOOL_RESULT_MAX_CHARS]}
    return _jsonable(result)


# ---------------------------------------------------------------------------
# Claude API
# ---------------------------------------------------------------------------

# Claude Haiku 5.5, prompts under 100K tokens: $0.10 / $0.50 per million input / output tokens;
# cache reads 0.1x input, 5-minute cache writes 1.25x input.
_PRICE_IN, _PRICE_OUT = 0.10 / 1e6, 0.50 / 1e6

_client = None
_client_lock = threading.Lock()


def _claude():
    global _client
    with _client_lock:
        if _client is None:
            import anthropic
            # Short timeout and few retries: a visitor is waiting, so fail fast to the "napping" reply.
            _client = anthropic.Anthropic(timeout=30.0, max_retries=2)
        return _client


class CatBusyError(RuntimeError):
    """The API is overloaded, rate-limited or unreachable right now."""


def _tool_defs():
    return [{"name": name, "description": desc,
             "input_schema": {"type": "object", "properties": props, "required": req}}
            for name, _fn, desc, props, req in TOOLS]


def _cost(usage):
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (usage.input_tokens + cache_read * 0.1 + cache_write * 1.25) * _PRICE_IN + usage.output_tokens * _PRICE_OUT


def answer(question, history=(), log=None):
    """The cat's reply to `question`. history: earlier [(role, text)], role
    "user" or "assistant". Returns {"text", "tools": [calls made], "model",
    "usage": {"input", "output", "cache_read", "cache_write", "cost_usd"}}."""
    import anthropic
    log = log or (lambda *a: None)
    question = question.strip()[:MAX_QUESTION_CHARS]
    # The date sits at the end of the system prompt, so the cached prefix changes once a day.
    system = [{"type": "text", "cache_control": {"type": "ephemeral"},
               "text": SYSTEM_PROMPT.replace("{today}", date.today().strftime("%A, %B %d, %Y"))}]
    messages = [{"role": r, "content": t} for r, t in history]
    messages.append({"role": "user", "content": question})
    tools = _tool_defs()
    tools_used = []
    totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": 0.0}

    def result(text):
        totals["cost_usd"] = round(totals["cost_usd"], 6)
        return {"text": text, "tools": tools_used, "model": MODEL, "usage": totals}

    for _round in range(MAX_TOOL_ROUNDS + 1):
        t0 = time.time()
        try:
            resp = _claude().messages.create(
                model=MODEL, max_tokens=2048, system=system, tools=tools, messages=messages,
                # Low effort: short chat answers don't need long thinking, and it keeps cost and wait down.
                output_config={"effort": "low"})
        except (anthropic.RateLimitError, anthropic.APIConnectionError, anthropic.APITimeoutError) as e:
            raise CatBusyError(str(e)) from e
        except anthropic.APIStatusError as e:
            if e.status_code >= 500:
                raise CatBusyError(str(e)) from e
            raise
        u = resp.usage
        totals["input"] += u.input_tokens
        totals["output"] += u.output_tokens
        totals["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
        totals["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        totals["cost_usd"] += _cost(u)
        log(f"  [{MODEL} {time.time() - t0:.1f}s, stop={resp.stop_reason}]")

        if resp.stop_reason == "refusal":
            return result("Mrrp, that's not something I can help with. Ask me about stocks or the site!")
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        calls = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not calls or _round == MAX_TOOL_ROUNDS:
            text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)        # **bold** -> bold
            text = re.sub(r"\s*\*[^*\n]+\*", "", text)               # *purrs* (an action) -> dropped
            text = re.sub(r"(?m)^\s*[-*\u2022]\s+", "", text)
            return result(text or "Meow? I lost my train of thought. Try asking again.")

        # Pass the whole turn back unchanged (thinking blocks included), then the tool results.
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for c in calls:
            tools_used.append(f"{c.name}({json.dumps(c.input)})")
            log(f"  tool {tools_used[-1]}")
            out = run_tool(c.name, c.input)
            results.append({"type": "tool_result", "tool_use_id": c.id, "content": json.dumps(out),
                            **({"is_error": True} if isinstance(out, dict) and "error" in out else {})})
        messages.append({"role": "user", "content": results})


# ---------------------------------------------------------------------------
# The /api/cat-chat route (wired in by dash_app after accounts.init_accounts)
# ---------------------------------------------------------------------------

DAILY_LIMIT = int(os.environ.get("CAT_CHAT_DAILY_LIMIT", "25"))
# Free questions a day for visitors who aren't logged in, counted per IP address.
GUEST_DAILY_LIMIT = int(os.environ.get("CAT_CHAT_GUEST_DAILY_LIMIT", "3"))
GUEST_LIMIT_TEXT = ("That's all my free questions for today! Sign up for a free account (or log in) and I'll "
                    f"answer up to {DAILY_LIMIT} a day.")
_MAX_HISTORY = 6           # earlier messages the browser may send back
_MAX_HISTORY_CHARS = 1200  # per earlier message
BUSY_TEXT = "Zzz... I'm napping right now. Try me again in a minute! \U0001F4A4"


def init_routes(server, limiter):
    """POST /api/cat-chat {"question", "history": [{"role", "text"}]} ->
    {"text"}. DAILY_LIMIT answers a day per account, GUEST_DAILY_LIMIT per IP
    address for visitors who aren't logged in (then {"need_login": true},
    via accounts._too_many_attempts), with the CSRF token from the mascot's
    data store in an X-CSRFToken header."""
    import flask
    from flask_login import current_user

    import accounts
    from flask_wtf.csrf import validate_csrf
    from wtforms import ValidationError

    def user_key():
        return f"cat-chat-user:{current_user.id}"

    def guest_key():
        return f"cat-chat-guest:{accounts._client_ip()}"

    def reply(text, status=200, **extra):
        return flask.jsonify({"text": text, **extra}), status

    @server.route("/api/cat-chat", methods=["POST"])
    @limiter.limit("8 per minute")  # per IP address, against scripted floods
    # Per account, and per IP address for guests; only answers that worked count.
    @limiter.limit(f"{DAILY_LIMIT} per day", key_func=user_key,
                   exempt_when=lambda: not current_user.is_authenticated,
                   deduct_when=lambda response: response.status_code == 200)
    @limiter.limit(f"{GUEST_DAILY_LIMIT} per day", key_func=guest_key,
                   exempt_when=lambda: current_user.is_authenticated,
                   deduct_when=lambda response: response.status_code == 200)
    def cat_chat_api():
        try:
            validate_csrf(flask.request.headers.get("X-CSRFToken"))
        except ValidationError:
            return reply("Mrrp, this page is stale. Reload it and ask me again.", 400)
        body = flask.request.get_json(silent=True) or {}
        question = str(body.get("question") or "").strip()
        if not question:
            return reply("Ask me something about a stock, a politician, a fund manager or the site!", 400)
        history = []
        for m in (body.get("history") or [])[-_MAX_HISTORY:]:
            if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("text"):
                history.append((m["role"], str(m["text"])[:_MAX_HISTORY_CHARS]))
        # The API needs turns to alternate, starting with the visitor's.
        while history and history[0][0] != "user":
            history.pop(0)
        clean = []
        for role, text in history:
            if clean and clean[-1][0] == role:
                clean[-1] = (role, text)
            else:
                clean.append((role, text))
        if clean and clean[-1][0] == "user":
            clean.pop()
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return reply(BUSY_TEXT, 503)
        t0 = time.time()
        try:
            r = answer(question, clean)
        except CatBusyError as e:
            print(f"cat-chat busy: {str(e)[:200]}", flush=True)
            return reply(BUSY_TEXT, 503)
        except Exception as e:
            print(f"cat-chat error: {type(e).__name__}: {str(e)[:300]}", flush=True)
            return reply("Meow? Something went wrong on my end. Try again in a bit.", 500)
        u = r["usage"]
        who = current_user.id if current_user.is_authenticated else "guest"
        print(f"cat-chat user={who} {time.time() - t0:.1f}s "
              f"tokens={u['input']}+{u['cache_read']}c/{u['output']} cost=${u['cost_usd']:.5f} "
              f"tools={r['tools']}", flush=True)
        return reply(r["text"])
